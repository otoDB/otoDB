import re
from enum import Enum
from functools import reduce, wraps
from itertools import groupby
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

import lark
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import (
	Case,
	Count,
	Exists,
	F,
	OuterRef,
	Prefetch,
	Q,
	Subquery,
	Value,
	When,
	Window,
)
from django.db.models.functions import Coalesce, RowNumber
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Field, ModelSchema, Query, Schema
from ninja.pagination import LimitOffsetPagination, paginate
from ninja.security import django_auth
from ninja.utils import contribute_operation_args
from pydantic import field_validator

from otodb.common import NFKC, canonicalize_tag, slugify_tag
from otodb.models import (
	MediaSong,
	MediaSongConnection,
	MediaWork,
	SongRelation,
	TagSong,
	TagSongInstance,
	TagSongLangPreference,
	TagWork,
	TagWorkConnection,
	TagWorkCreatorConnection,
	TagWorkInstance,
	TagWorkLangPreference,
	TagWorkMediaConnection,
	TagWorkParenthood,
	WikiPage,
)
from otodb.models.enums import (
	ErrorCode,
	LanguageTypes,
	MediaConnectionTypes,
	MediaType,
	ProfileConnectionTypes,
	Route,
	SongConnectionTypes,
	SongTagCategory,
	TagWorkConnectionTypes,
	WorkTagCategory,
)

from .common import (
	AbstractTagTransformer,
	ApiError,
	AuthedHttpRequest,
	ConnectionLookupResponse,
	ConnectionSchema,
	Error,
	MetatagSpec,
	OtodbID,
	RouterWithRevision,
	SongRelationSchema,
	TagLangPreferenceSchema,
	TagWorkSchema,
	ThinWorkSchema,
	get_search_grammar,
	make_alt_value_parser,
	make_range_metatag,
	post_relations,
	profile_connection_parsers,
	re_to_parser,
	user_is_trusted,
	with_revision_route,
)

tag_router = RouterWithRevision()


class WikiPageSchema(ModelSchema):
	class Meta:
		model = WikiPage
		fields = ['page', 'lang']


class TagWorkDetailsSchema(Schema):
	paths: tuple[list[TagWorkSchema], dict[str, list[str]]]
	wiki_page: list[WikiPageSchema]
	aliases: list[TagWorkSchema]
	primary_parent: str | None = None


class TagSongSchema(Schema):
	id: OtodbID
	name: str
	slug: str
	category: SongTagCategory
	aliased_to: TagSongSchema | None
	lang_prefs: list[TagLangPreferenceSchema]


class FatTagSongSchema(TagSongSchema):
	children: list[TagSongSchema]

	@staticmethod
	def resolve_children(obj):
		return TagSong.objects.filter(
			Q(parent_id=obj.pk) | Q(parent__aliased_to=obj.pk),
			aliased_to__isnull=True,
		)


class TagSongDetailsSchema(Schema):
	tree: list[TagSongSchema]
	aliases: list[TagSongSchema]


class SongSchema(ModelSchema):
	id: OtodbID
	work_tag: str = Field(..., alias='work_tag.slug')
	tags: list[TagSongSchema]

	class Meta:
		model = MediaSong
		fields = ['title', 'bpm', 'variable_bpm', 'author']


class SlimSongSchema(ModelSchema):
	id: OtodbID
	work_tag: str = Field(..., alias='work_tag.slug')

	class Meta:
		model = MediaSong
		fields = ['title', 'bpm', 'variable_bpm', 'author']


class FatTagWorkSchema(ModelSchema):
	id: OtodbID
	children: list[TagWorkSchema]
	song: SongSchema | None = Field(None, alias='get_song')
	media_type: list[int] | None = None
	lang_prefs: list[TagLangPreferenceSchema]
	aliased_to: TagWorkSchema | None
	category: WorkTagCategory

	class Meta:
		model = TagWork
		fields = ['name', 'slug', 'deprecated']

	@field_validator('media_type', mode='before', check_fields=False)
	@classmethod
	def types(cls, value: int | None) -> list[int] | None:
		return [r for r in MediaType if r & value] if value else None


def filter_tags_by_media_type(qs, media_type: list[int]):
	return qs.annotate(
		mt=F('media_type').bitand(reduce(lambda a, b: a | b, media_type))
	).filter(Q(mt__gt=0))


class TagWorkSearchResultSchema(TagWorkSchema):
	n_instance: int


def _tag_exact_match(qs, cleaned_slug: str):
	return qs.annotate(
		exact_match=Case(
			When(slug=cleaned_slug, then=Value(0)),
			When(
				Exists(
					qs.model.objects.filter(
						id=OuterRef('id'), aliases__slug=cleaned_slug
					)
				),
				then=Value(1),
			),
			default=Value(99),
			output_field=models.IntegerField(),
		)
	)


class AutocompletePagination(LimitOffsetPagination):
	"""Autocomplete only ever shows the first page of suggestions, so skip counting the rest."""

	def paginate_queryset(self, queryset, pagination, request, **params):
		if not params.get('autocomplete'):
			return super().paginate_queryset(queryset, pagination, request, **params)
		limit = min(pagination.limit, self.max_limit)
		items = list(queryset[pagination.offset : pagination.offset + limit])
		return {self.items_attribute: items, 'count': len(items)}


def _collapse_aliases_into_single_suggestion(qs, cleaned_slug: str | None):
	rank_order = []
	if cleaned_slug:
		rank_order.append(F('exact_match').asc())
	rank_order += [
		F('aliased_to_id').asc(nulls_first=True),
		F('n_instance').desc(),
		F('id').asc(),
	]
	preferred_ids = (
		qs.annotate(
			_rank=Window(
				expression=RowNumber(),
				partition_by=[Coalesce('aliased_to_id', 'id')],
				order_by=rank_order,
			),
		)
		.filter(_rank=1)
		.values('id')
	)
	return qs.filter(id__in=Subquery(preferred_ids))


@tag_router.get('search', response=list[TagWorkSearchResultSchema])
@paginate(AutocompletePagination)
def search(
	request: HttpRequest,
	query: str,
	category: WorkTagCategory | None = None,
	media_type: list[int] | None = Query(None),
	order: str = 'newest',
	deprecated_only: bool = False,
	hide_orphans: bool = True,
	wiki_lang: list[int] | None = Query(None),
	wiki_lang_missing: list[int] | None = Query(None),
	lang_pref: list[int] | None = Query(None),
	lang_pref_missing: list[int] | None = Query(None),
	has_connections: bool | None = None,
	autocomplete: bool = False,
	min_parents: int | None = None,
	max_parents: int | None = None,
):
	cleaned_slug_query = canonicalize_tag(query)
	cleaned_name_query = NFKC(query)
	qs = TagWork.objects.filter(
		Q(slug__contains=cleaned_slug_query) | Q(name__icontains=cleaned_name_query)
	)

	if autocomplete:
		# Alias results show their base tag's lang_prefs, so fetch those up front
		# instead of running extra queries for every result.
		qs = qs.prefetch_related(
			Prefetch(
				'aliased_to__tagworklangpreference_set',
				queryset=TagWorkLangPreference.objects.select_related('tag'),
			),
			'aliased_to__aliases',
		)
	elif not cleaned_slug_query and not cleaned_name_query:
		qs = qs.filter(aliased_to__isnull=True)
	else:
		# Only list base tags. If an alias matches, show its base tag instead.
		qs = TagWork.objects.filter(
			id__in=qs.annotate(base_id=Coalesce('aliased_to_id', 'id')).values(
				'base_id'
			)
		)

	if category is not None and category != -1:
		qs = qs.filter(category=category)
		if category == WorkTagCategory.MEDIA and media_type:
			qs = filter_tags_by_media_type(qs, media_type)

	qs = qs.filter(deprecated=deprecated_only)
	parent_count_sub = (
		TagWorkParenthood.objects.filter(
			tag_id=Coalesce(OuterRef('aliased_to_id'), OuterRef('pk'))
		)
		.order_by()
		.values('tag_id')
		.annotate(c=Count('*'))
		.values('c')
	)
	qs = qs.annotate(
		n_instance=Coalesce(F('aliased_to__count'), F('count')),
		_has_connections=Exists(TagWorkConnection.objects.filter(tag=OuterRef('pk')))
		| Exists(TagWorkMediaConnection.objects.filter(tag=OuterRef('pk')))
		| Exists(TagWorkCreatorConnection.objects.filter(tag=OuterRef('pk'))),
		n_parents=Coalesce(
			Subquery(parent_count_sub, output_field=models.IntegerField()), 0
		),
	)

	if autocomplete:
		# Surface only categorized orphans
		qs = qs.exclude(n_instance=0, category=WorkTagCategory.UNCATEGORIZED)

	if hide_orphans:
		qs = qs.exclude(n_instance=0)

	wiki_sub = WikiPage.objects.filter(tag=OuterRef('pk'))
	pref_sub = TagWorkLangPreference.objects.filter(
		Q(tag=OuterRef('pk')) | Q(tag__aliased_to=OuterRef('pk'))
	)

	if wiki_lang:
		qs = qs.filter(Exists(wiki_sub.filter(lang__in=wiki_lang)))
	if wiki_lang_missing:
		qs = qs.filter(~Exists(wiki_sub.filter(lang__in=wiki_lang_missing)))

	if lang_pref:
		values = [v for v in lang_pref if v > 0]
		cond = Q()
		if values:
			cond |= Exists(pref_sub.filter(lang__in=values))
		if -1 in lang_pref:
			cond |= ~Exists(pref_sub)
		qs = qs.filter(cond)
	if lang_pref_missing:
		values = [v for v in lang_pref_missing if v > 0]
		cond = Q()
		if values:
			cond &= ~Exists(pref_sub.filter(lang__in=values))
		if -1 in lang_pref_missing:
			cond &= Exists(pref_sub)
		qs = qs.filter(cond)

	if has_connections is not None:
		qs = qs.filter(_has_connections=has_connections)

	if min_parents is not None:
		qs = qs.filter(n_parents__gte=min_parents)
	if max_parents is not None:
		qs = qs.filter(n_parents__lte=max_parents)

	order_fields = {
		'newest': ['-id'],
		'count': ['-n_instance', 'name'],  # tie-breaker to keep pages stable
		'name': ['name'],
	}.get(order, ['-id'])

	cleaned_slug = slugify_tag(query)
	if cleaned_slug:
		qs = _tag_exact_match(qs, cleaned_slug).order_by('exact_match', *order_fields)
	else:
		qs = qs.order_by(*order_fields)

	if autocomplete:
		qs = _collapse_aliases_into_single_suggestion(qs, cleaned_slug)

	return qs


@tag_router.get('tag', response=FatTagWorkSchema)
def tag(request: HttpRequest, tag_slug: str):
	cleaned = slugify_tag(tag_slug)
	tag = get_object_or_404(TagWork, slug=cleaned)
	if tag.aliased_to:
		tag = tag.aliased_to
	return tag


@tag_router.get('details', response=TagWorkDetailsSchema)
def details(request: HttpRequest, tag_slug: str):
	tag = get_object_or_404(
		TagWork.objects.prefetch_related('childhood', 'wikipage_set'),
		slug=tag_slug,
	)

	primary_parent = [
		*tag.childhood.filter(primary=True).values_list('parent__slug', flat=True)
	]
	primary_parent = primary_parent[0] if primary_parent else None

	paths = tag.get_paths().exclude(fr='')

	adj = {
		k: [vv[0] for vv in v]
		for k, v in groupby(
			paths.order_by('fr').values_list('slug', 'fr'), lambda x: x[1]
		)
	}
	return {
		'paths': (paths.distinct(), adj),
		'primary_parent': primary_parent,
		'wiki_page': tag.wikipage_set,
		'aliases': tag.aliases,
	}


@tag_router.get('works', response=list[ThinWorkSchema])
@paginate
def works(request: HttpRequest, tag_slug: str):
	return MediaWork.active_objects.filter(tags__slug=tag_slug).visible()


class TagTypes(str, Enum):
	WORK = 'work'
	SONG = 'song'


def tag_route_switch(work_route: Route, song_route: Route):
	def decorator(f):
		@wraps(f)
		def wrapper(request, *args, **kwargs):
			type = kwargs.pop('type')
			kwargs['model'] = (
				(TagWork, TagWorkLangPreference)
				if type == 'work'
				else (TagSong, TagSongLangPreference)
			)
			return f(request, *args, **kwargs)

		contribute_operation_args(
			wrapper,
			'type',
			TagTypes,
			Query(TagTypes.WORK),
		)

		return with_revision_route(
			lambda request, kwargs: (
				work_route
				if kwargs.get('type', TagTypes.WORK) == 'work'
				else song_route
			)
		)(wrapper)

	return decorator


class AliasResponse(Schema):
	merged_slug: str


@tag_router.post('alias', auth=django_auth, response=AliasResponse)
@user_is_trusted
@transaction.atomic
@tag_route_switch(Route.TAGWORK_ALIAS, Route.SONGTAG_ALIAS)
def alias_tags(
	request: AuthedHttpRequest,
	from_tags: list[str],
	into_tag: str,
	delete: bool,
	**kwargs,
):
	model, _ = kwargs['model']

	tags = []
	for tag_name in from_tags:
		try:
			tags.append(model.objects.get(slug=slugify_tag(tag_name)))
		except model.DoesNotExist:
			tags.append(model.objects.create(name=tag_name.replace('_', ' ')))

	into = get_object_or_404(
		model.objects.select_related('aliased_to'), slug=slugify_tag(into_tag)
	)
	if into.aliased_to:
		into = into.aliased_to
	assert into.aliased_to is None

	# Prevent users below editor from merging if any `from_tag` has instances
	effective_from_tags = [
		t.aliased_to or t for t in tags if (t.aliased_to_id or t.pk) != into.pk
	]
	if not request.user.is_editor and model.any_have_instances(effective_from_tags):
		raise ApiError(
			403,
			ErrorCode.TAG_WITH_INSTANCES_MERGE_REQUIRES_EDITOR,
			data={'into_tag': into.slug},
		)

	model.alias(tags, into)
	if delete:
		for tag in tags:
			tag.aliased_to = None
			tag.save()
			if tag.can_be_deleted:
				tag.delete()

	return AliasResponse(merged_slug=into.slug)


@tag_router.delete('tag', auth=django_auth, response={200: None, 400: Error})
@user_is_trusted
@tag_route_switch(Route.TAGWORK_DELETE, Route.SONGTAG_DELETE)
def delete(request: HttpRequest, tag_slug: str, **kwargs):
	model, _ = kwargs['model']

	tag = get_object_or_404(model, slug=tag_slug)
	if tag.can_be_deleted:
		tag.delete()
	else:
		raise ApiError(400, ErrorCode.TAG_HAS_INFORMATION)


class TagAliasControlSchema(Schema):
	base_slug: str
	unalias_slugs: list[str]
	lang_prefs: dict[LanguageTypes, str | None]
	names: dict[str, str] = {}


@tag_router.post('tag_aliases', auth=django_auth, response={200: None, 400: Error})
@user_is_trusted
@transaction.atomic
@tag_route_switch(Route.TAGWORK_UNALIAS, Route.SONGTAG_UNALIAS)
def tag_alias_control(
	request: HttpRequest, tag_slug: str, payload: TagAliasControlSchema, **kwargs
):
	model, model_lang_prefs = kwargs['model']

	tag = get_object_or_404(model, slug=tag_slug)

	assert tag.aliased_to is None
	assert payload.base_slug not in payload.unalias_slugs
	curr_aliases = [*tag.aliases.all()]

	curr_aliases_slugs = [t.slug for t in curr_aliases]
	assert payload.base_slug == tag.slug or payload.base_slug in curr_aliases_slugs
	assert all(v == tag_slug or v in curr_aliases_slugs for v in payload.unalias_slugs)

	assert all(
		v == tag.slug or v in curr_aliases_slugs
		for v in payload.lang_prefs.values()
		if v is not None
	)

	# update display names
	all_group_slugs = [tag.slug] + curr_aliases_slugs
	for slug, new_name in payload.names.items():
		assert slug in all_group_slugs
		target = model.objects.get(slug=slug)
		target.name = new_name
		try:
			target.save()
		except ValidationError:
			raise ApiError(
				400,
				ErrorCode.NAME_SLUG_MISMATCH,
				data={
					'name': new_name,
					'slug': target.slug,
					'result': slugify_tag(new_name),
				},
			)

	# unalias
	if payload.unalias_slugs:
		model.objects.filter(slug__in=payload.unalias_slugs).update(aliased_to=None)
	# They may be stale now, just requery
	del curr_aliases, curr_aliases_slugs

	# lang prefs
	for lang, slug_val in payload.lang_prefs.items():
		assert lang != 0
		if slug_val:
			tags_to_clear = list(tag.aliases.exclude(slug=slug_val))
			if slug_val != tag.slug:
				tags_to_clear.append(tag)
			model_lang_prefs.objects.filter(tag__in=tags_to_clear, lang=lang).delete()
			model_lang_prefs.objects.get_or_create(
				tag=model.objects.get(slug=slug_val), lang=lang
			)

	# set base
	if payload.base_slug != tag_slug:
		new_base = tag.aliases.get(slug=payload.base_slug)
		model.transfer_data(tag, new_base)

		tag.aliases.exclude(pk=new_base.pk).update(aliased_to=new_base)
		tag.aliased_to = None if tag_slug in payload.unalias_slugs else new_base
		tag.save()
		new_base.aliased_to = None
		new_base.save()


class WorkTagInSchema(Schema):
	category: WorkTagCategory
	deprecated: bool
	parent_slugs: list[str]
	media_type: list[int] | None = None
	primary: int | None


class SongTagInSchema(Schema):
	parent_slug: str | None
	category: SongTagCategory


class SongInSchema(ModelSchema):
	class Meta:
		model = MediaSong
		fields = ['title', 'bpm', 'variable_bpm', 'author']


@tag_router.put('tag', auth=django_auth)
@user_is_trusted
@transaction.atomic
@with_revision_route(Route.TAGWORK_UPDATE)
def update(
	request: HttpRequest,
	tag_slug: str,
	payload: WorkTagInSchema,
	song_payload: SongInSchema | None = None,
):
	tag = get_object_or_404(
		TagWork.objects.select_for_update(of=('self',)), slug=tag_slug
	)
	original_category = tag.category
	if (
		tag.category == WorkTagCategory.SONG
		and payload.category != WorkTagCategory.SONG
	):
		tag.mediasong.delete()
	if payload.category == WorkTagCategory.SONG:
		song_payload.title = song_payload.title.strip()
		song_payload.author = song_payload.author.strip()
		assert song_payload.title
		assert song_payload.author
		try:
			song = tag.mediasong
			song.title = song_payload.title
			song.bpm = song_payload.bpm
			song.author = song_payload.author
			song.variable_bpm = song_payload.variable_bpm
			song.save()
		except MediaSong.DoesNotExist:
			tag.category = WorkTagCategory.SONG
			song = MediaSong.objects.create(work_tag=tag, **song_payload.dict())
	# If category changed from source to a sampleable category, preserve the
	# existing entries as a source by marking all instances used_as_source.
	# Compare against the original category since the song branch above may
	# have already reassigned tag.category in memory.
	if (
		original_category == WorkTagCategory.SOURCE
		and payload.category in WorkTagCategory.sampleable()
	):
		TagWorkInstance.objects.filter(work_tag=tag).update(used_as_source=True)

	# Remove creator connections if no longer a creator
	if (
		tag.category == WorkTagCategory.CREATOR
		and payload.category != WorkTagCategory.CREATOR
	):
		TagWorkCreatorConnection.objects.filter(tag=tag).delete()

	# Remove media connections and media type if no longer media
	if (
		tag.category == WorkTagCategory.MEDIA
		and payload.category != WorkTagCategory.MEDIA
	):
		TagWorkMediaConnection.objects.filter(tag=tag).delete()
		tag.set_media_type([])

	if payload.category == WorkTagCategory.MEDIA and payload.media_type:
		tag.category = payload.category
		tag.set_media_type(payload.media_type)

	tag.deprecated = payload.deprecated
	tag.category = payload.category
	tag.save()

	ps = [
		get_object_or_404(TagWork, slug=s)
		for s in [slugify_tag(p) for p in payload.parent_slugs]
	]
	ps = [p.aliased_to if p.aliased_to else p for p in ps]
	assert payload.primary is None or 0 <= payload.primary < len(ps)
	tag.childhood.exclude(parent__in=ps).delete()
	desc = tag.get_descendants()
	for p in ps:
		if (
			not TagWorkParenthood.objects.filter(tag=tag, parent=p).exists()
			and p not in desc
		):
			TagWorkParenthood.objects.create(parent=p, tag=tag)
	if ps:
		tag.childhood.update(primary=False)
		if payload.primary is not None:
			tag.childhood.filter(parent=ps[payload.primary]).update(primary=True)


class TagWorkConnectionSchema(ConnectionSchema):
	site: TagWorkConnectionTypes


class TagWorkExtraConnectionSchema(ConnectionSchema):
	site: MediaConnectionTypes | ProfileConnectionTypes


@tag_router.get(
	'connection',
	response=tuple[
		list[TagWorkConnectionSchema], list[TagWorkExtraConnectionSchema] | None
	],
)
def connection(request: HttpRequest, tag_slug: str):
	tag = get_object_or_404(TagWork, slug=tag_slug)
	cs = tag.tagworkconnection_set.all()
	if tag.category == WorkTagCategory.MEDIA:
		return 200, (cs, tag.tagworkmediaconnection_set.all())
	elif tag.category == WorkTagCategory.CREATOR:
		return 200, (cs, tag.tagworkcreatorconnection_set.all().order_by('dead'))
	return 200, (cs, None)


def query_parser(param_arg: str, param_match=None):
	def match(link):
		try:
			parse = parse_qs(urlparse(link).query)[param_arg][0]
			if param_match is None or param_match(parse):
				return parse
		except KeyError, IndexError, ValueError:
			return None

	return match


def parser_conjunction(parser, conditions):
	def match(link):
		if all(c(link) for c in conditions):
			return parser(link)

	return match


song_connection_parser = make_alt_value_parser(
	(
		SongConnectionTypes.VGMDB,
		re_to_parser(re.compile(r'https?:\/\/vgmdb\.net\/album\/(\d+)(?:\/*)?')),
	),
	(
		SongConnectionTypes.VOCADB,
		re_to_parser(re.compile(r'https?:\/\/vocadb\.net\/S\/(\d+)(?:\/*)?')),
	),
	(
		SongConnectionTypes.DISCOGS,
		re_to_parser(
			re.compile(r'https?:\/\/www\.discogs\.com\/master\/(\d+)(?:\/*)?')
		),
	),
	(
		SongConnectionTypes.MUSICBRAINZ,
		re_to_parser(
			re.compile(r'https?:\/\/musicbrainz\.org\/recording\/([a-f0-9-]+)(?:\/*)?')
		),
	),
	(
		SongConnectionTypes.RATEYOURMUSIC,
		re_to_parser(
			re.compile(r'https?:\/\/rateyourmusic\.com\/song\/([^/]+)(?:\/+)?')
		),
	),
	(
		SongConnectionTypes.DOJINMUSIC,
		re_to_parser(
			re.compile(r'https?:\/\/www.dojin-music\.info\/song\/(\d+)(?:\/+)?')
		),
	),
	(
		SongConnectionTypes.TOUHOUDB,
		re_to_parser(re.compile(r'https?:\/\/touhoudb\.com\/S\/(\d+)(?:\/*)?')),
	),
	(
		SongConnectionTypes.REMYWIKI,
		re_to_parser(re.compile(r'https?:\/\/remywiki\.com\/(.+?)(?:\/*)?')),
	),
	(
		SongConnectionTypes.SILENTBLUE,
		re_to_parser(
			re.compile(r'https?:\/\/silentblue\.remywiki\.com\/(.+?)(?:\/*)?')
		),
	),
	(
		SongConnectionTypes.ZENIUS,
		parser_conjunction(
			query_parser('songid', lambda s: s.isdigit()),
			[
				lambda link: re.compile(
					r'https?:\/\/zenius-i-vanisher\.com\/v5\.2\/songdb\.php'
				).match(link),
			],
		),
	),
	(
		SongConnectionTypes.NNDMEDLEYWIKI,
		re_to_parser(re.compile(r'https?:\/\/medley\.bepis\.io\/wiki\/(.+?)(?:\/*)?')),
	),
	(
		SongConnectionTypes.MODARCHIVE,
		parser_conjunction(
			query_parser('query', lambda s: s.isdigit()),
			[
				lambda link: query_parser('request')(link) == 'view_by_moduleid',
				lambda link: re.compile(r'https?:\/\/modarchive\.org\/index.php').match(
					link
				),
			],
		),
	),
)

tag_work_connection_parser = make_alt_value_parser(
	(
		TagWorkConnectionTypes.OTOMADWIKI,
		re_to_parser(re.compile(r'https?:\/\/otomad\.wiki\/([^/?#]+)\/?')),
	),
	(
		TagWorkConnectionTypes.OTOMADFANDOM,
		re_to_parser(
			re.compile(r'https?:\/\/otomad\.fandom\.com\/ja\/wiki\/([^/?#]+)\/?')
		),
	),
	(
		TagWorkConnectionTypes.NICOPEDIA,
		re_to_parser(
			re.compile(r'https?:\/\/dic\.nicovideo\.jp\/((?:a|v|u|l)\/[^/?#]+)\/?')
		),
	),
	(
		TagWorkConnectionTypes.PIXIV_DICT,
		re_to_parser(re.compile(r'https?:\/\/dic\.pixiv\.net\/a\/([^/?#]+)\/?')),
	),
	(
		TagWorkConnectionTypes.WIKIPEDIA,
		re_to_parser(re.compile(r'https?:\/\/en\.wikipedia\.org\/wiki\/([^/?#]+)\/?')),
	),
	(
		TagWorkConnectionTypes.NAMUWIKI,
		re_to_parser(
			re.compile(r'https?:\/\/(?:[a-z]{2,}\.)?namu\.wiki\/w\/([^/?#]+)\/?')
		),
	),
	(
		TagWorkConnectionTypes.KNOWYOURMEME,
		re_to_parser(re.compile(r'https?:\/\/knowyourmeme\.com\/([^?#]+)\/?')),
	),
)

media_connection_parser = make_alt_value_parser(
	(
		MediaConnectionTypes.ANIKORE,
		re_to_parser(re.compile(r'https?:\/\/www\.anikore\.jp\/anime\/(\d+)\/?')),
	),
	(
		MediaConnectionTypes.BANGUMI,
		re_to_parser(re.compile(r'https?:\/\/bangumi\.tv\/subject\/(\d+)\/?')),
	),
	(
		MediaConnectionTypes.ANIDB,
		re_to_parser(re.compile(r'https?:\/\/anidb\.net\/anime\/(\d+)\/?')),
	),
	(
		MediaConnectionTypes.MYANIMELIST,
		re_to_parser(re.compile(r'https?:\/\/myanimelist\.net\/anime\/(\d+)\/?')),
	),
	(
		MediaConnectionTypes.ANILIST,
		re_to_parser(re.compile(r'https?:\/\/anilist\.co\/anime\/(\d+)\/?')),
	),
	(
		MediaConnectionTypes.KITSU,
		re_to_parser(re.compile(r'https?:\/\/kitsu\.io\/anime\/([^/?#]+)\/?')),
	),
	(
		MediaConnectionTypes.ANIMEPLANET,
		re_to_parser(
			re.compile(r'https?:\/\/www\.anime-planet\.com\/anime\/([^/?#]+)\/?')
		),
	),
	(
		MediaConnectionTypes.IMDB,
		re_to_parser(re.compile(r'https?:\/\/www\.imdb\.com\/title\/(tt\d+)\/?')),
	),
	(
		MediaConnectionTypes.LETTERBOXD,
		re_to_parser(re.compile(r'https?:\/\/letterboxd\.com\/film\/([^/?#]+)\/?')),
	),
	(
		MediaConnectionTypes.VNDB,
		re_to_parser(re.compile(r'https?:\/\/vndb\.org\/(v\d+)\/?')),
	),
	(
		MediaConnectionTypes.EROGAMESCAPE,
		parser_conjunction(
			query_parser('game', lambda s: s.isdigit()),
			[
				lambda link: re.compile(
					r'https?:\/\/erogamescape\.dyndns\.org\/~ap2\/ero\/toukei_kaiseki\/game\.php'
				).match(link),
			],
		),
	),
	(
		MediaConnectionTypes.VGMDB,
		re_to_parser(re.compile(r'https?:\/\/vgmdb\.net\/product\/(\d+)\/?')),
	),
)


def make_dead_link_parser(parser):
	def match(link):
		dead = link.startswith('-')
		parse = parser(link[1:] if dead else link)
		return (dead, parse) if parse else None

	return match


creator_tag_connection_parser = make_alt_value_parser(
	*[(v, make_dead_link_parser(parser)) for v, parser in profile_connection_parsers]
)


@tag_router.put('connection', auth=django_auth)
@user_is_trusted
@with_revision_route(Route.TAGWORK_EDIT_CONNECTIONS)
def edit_connections(request: HttpRequest, tag_slug: str, urls: str):
	tag = get_object_or_404(TagWork, slug=tag_slug)
	category_parser_tp = {
		WorkTagCategory.SONG: (MediaSongConnection, song_connection_parser),
		WorkTagCategory.MEDIA: (TagWorkMediaConnection, media_connection_parser),
		WorkTagCategory.CREATOR: (
			TagWorkCreatorConnection,
			creator_tag_connection_parser,
		),
	}.get(tag.category, (None, lambda _: None))
	total_parser = make_alt_value_parser(
		(TagWorkConnection, tag_work_connection_parser), category_parser_tp
	)
	urls = [total_parser(url) for url in urls.split('\n') if url.strip()]
	urls = [url for url in urls if url]
	general_con = [url for tp, url in urls if tp is TagWorkConnection]
	category_con = [url for tp, url in urls if tp is not TagWorkConnection]

	# Category specific connections
	Table = category_parser_tp[0]
	if Table is not None:

		def get_content_dict(parse):
			return (
				{'content_id': parse[1], 'dead': parse[0]}
				if Table is TagWorkCreatorConnection
				else {'content_id': parse}
			)

		target = (
			{'song': tag.mediasong}
			if tag.category == WorkTagCategory.SONG
			else {'tag': tag}
		)
		Table.objects.filter(**target).exclude(
			reduce(
				lambda a, b: a | b,
				[
					Q(site=site) & Q(content_id=get_content_dict(parse)['content_id'])
					for site, parse in category_con
				],
				Q(),
			)
		).delete()
		for site, parse in category_con:
			old = Table.objects.filter(
				**target, site=site, content_id=get_content_dict(parse)['content_id']
			)
			if not old.exists():
				Table.objects.create(**target, site=site, **get_content_dict(parse))
			elif Table is TagWorkCreatorConnection:
				old.update(dead=get_content_dict(parse)['dead'])

	# All general connections
	TagWorkConnection.objects.filter(tag=tag).exclude(
		reduce(
			lambda a, b: a | b,
			[
				Q(site=site) & Q(content_id=content_id)
				for site, content_id in general_con
			],
			Q(),
		)
	).delete()
	for site, content_id in general_con:
		old = TagWorkConnection.objects.filter(
			tag=tag, site=site, content_id=content_id
		)
		if not old.exists():
			TagWorkConnection.objects.create(site=site, content_id=content_id, tag=tag)


@tag_router.get('song', response=str)
def song(request: HttpRequest, id: OtodbID):
	return get_object_or_404(MediaSong, id=id).work_tag.slug


_SONG_TAG_CATEGORY_METATAGS = {
	'gentags': SongTagCategory.GENERAL,
	'genretags': SongTagCategory.GENRE,
	'authortags': SongTagCategory.AUTHOR,
	'metatags': SongTagCategory.META,
}

song_metatag_grammars = {
	'tagcount': MetatagSpec(
		int,
		make_range_metatag(model=TagSongInstance, fk_field='song_id', count=True),
	),
	**{
		name: MetatagSpec(
			int,
			make_range_metatag(
				model=TagSongInstance,
				fk_field='song_id',
				count=True,
				song_tag__category=cat,
			),
		)
		for name, cat in _SONG_TAG_CATEGORY_METATAGS.items()
	},
}
song_search_grammar = get_search_grammar(song_metatag_grammars)


class SongTagTransformer(AbstractTagTransformer):
	TagModel = TagSong
	TagInstanceModel = TagSongInstance
	tag_join_name = 'song_tag'
	tagged_join_name = 'song'
	metatag_grammars = song_metatag_grammars


@tag_router.get('song_search', response=list[SongSchema])
@paginate
def song_search(
	request: HttpRequest,
	query: str,
	author: str,
	tags: str | None = None,
	bpm_range: tuple[int, int] | None = Query(None),
):
	cleaned_query = canonicalize_tag(query)
	qs = MediaSong.objects.filter(
		Q(title__icontains=query)
		| Q(work_tag__name__icontains=cleaned_query)
		| Q(work_tag__aliases__name__icontains=cleaned_query),
		author__icontains=author,
		work_tag__aliased_to__isnull=True,
	).distinct()
	if tags:
		try:
			if tags_parse := SongTagTransformer().transform(
				song_search_grammar.parse(tags.strip())
			):
				qs = qs.filter(tags_parse)
		except lark.exceptions.UnexpectedInput:
			return []
	elif query.isdigit():
		qs = qs.annotate(priority=Value(100))
		qs = (
			MediaSong.objects.filter(id=int(query))
			.annotate(priority=Value(0))
			.union(qs)
		)
		qs = qs.order_by('priority')
	if bpm_range:
		qs = qs.filter(bpm__gte=bpm_range[0], bpm__lte=bpm_range[1])
	return qs


@tag_router.get(
	'song_relations',
	response=tuple[list[SongRelationSchema], list[SlimSongSchema]],
)
def song_relations(request: HttpRequest, song_id: OtodbID):
	song = get_object_or_404(MediaSong.objects, id=song_id)
	relations = list(SongRelation.get_component(song.id))
	song_ids = {x_id for r in relations for x_id in (r.A_id, r.B_id)}
	songs = MediaSong.objects.filter(id__in=song_ids).select_related('work_tag')
	return 200, (relations, songs)


@tag_router.post('song_relation', auth=django_auth)
@with_revision_route(Route.SONGRELATION_CREATE)
@user_is_trusted
def song_relation(
	request: HttpRequest, this_id: OtodbID, payload: list[SongRelationSchema]
):
	post_relations(MediaSong, this_id, payload)


class TagSongSearchResultSchema(TagSongSchema):
	n_instance: int


@tag_router.get('song_tag_search', response=list[TagSongSearchResultSchema])
@paginate(AutocompletePagination)
def song_tag_search(
	request: HttpRequest,
	query: str,
	category: SongTagCategory | None = None,
	autocomplete: bool = False,
):
	cleaned_slug_query = canonicalize_tag(query)
	cleaned_name_query = NFKC(query)
	qs = TagSong.objects.filter(
		Q(slug__contains=cleaned_slug_query) | Q(name__icontains=cleaned_name_query)
	)

	if autocomplete:
		# Alias results show their base tag's lang_prefs, so fetch those up front
		# instead of running extra queries for every result.
		qs = qs.prefetch_related(
			Prefetch(
				'aliased_to__tagsonglangpreference_set',
				queryset=TagSongLangPreference.objects.select_related('tag'),
			),
			'aliased_to__aliases',
		)
	elif not cleaned_slug_query and not cleaned_name_query:
		qs = qs.filter(aliased_to__isnull=True)
	else:
		# Only list base tags. If an alias matches, show its base tag instead.
		qs = TagSong.objects.filter(
			id__in=qs.annotate(base_id=Coalesce('aliased_to_id', 'id')).values(
				'base_id'
			)
		)

	if category is not None and category != -1:
		qs = qs.filter(category=category)

	qs = qs.annotate(
		n_instance=Coalesce(F('aliased_to__count'), F('count')),
	)

	cleaned_slug = slugify_tag(query)
	if cleaned_slug:
		qs = _tag_exact_match(qs, cleaned_slug).order_by(
			'exact_match', '-n_instance', 'name'
		)
	else:
		qs = qs.order_by('-n_instance', 'name')

	if autocomplete:
		qs = _collapse_aliases_into_single_suggestion(qs, cleaned_slug)

	return qs


@tag_router.post('song_tags', auth=django_auth)
@user_is_trusted
@with_revision_route(Route.MEDIASONG_SET_TAGS)
def song_tags(
	request: HttpRequest,
	song_id: OtodbID,
	tags: list[str],
):
	song = get_object_or_404(MediaSong.objects, id=song_id)
	ids = []
	for t in tags:
		try:
			tag = TagSong.objects.get(slug=slugify_tag(t))
			if tag.aliased_to:
				tag = tag.aliased_to
		except TagSong.DoesNotExist:
			tag = TagSong.objects.create(name=t.replace('_', ' '))
		ids.append(tag.id)
		TagSongInstance.objects.update_or_create(song=song, song_tag=tag)
	song.tags.remove(*song.tags.exclude(id__in=ids))


@tag_router.get('song_tag', response=FatTagSongSchema)
def song_tag(request: HttpRequest, tag_slug: str):
	cleaned = slugify_tag(tag_slug)
	tag = get_object_or_404(TagSong, slug=cleaned)
	if tag.aliased_to:
		tag = tag.aliased_to
	return tag


@tag_router.get('song_tag_details', response=TagSongDetailsSchema)
def song_tag_details(request: HttpRequest, tag_slug: str):
	tag = get_object_or_404(TagSong, slug=tag_slug)
	return {
		'tree': list(tag.get_tree())[:-1],
		'aliases': tag.aliases,
	}


@tag_router.put('song_tag', auth=django_auth)
@user_is_trusted
@transaction.atomic
@with_revision_route(Route.SONGTAG_UPDATE)
def update_song_tag(request: HttpRequest, tag_slug: str, payload: SongTagInSchema):
	tag = get_object_or_404(
		TagSong.objects.select_for_update(of=('self',)), slug=tag_slug
	)
	tag.category = payload.category
	if payload.parent_slug:
		parent = get_object_or_404(TagSong, slug=payload.parent_slug)
		if parent.aliased_to:
			parent = parent.aliased_to
		assert all(tag.id != t.id for t in parent.get_tree())
		tag.parent = parent
	else:
		tag.parent = None
	tag.save()


@tag_router.get('songs', response=list[SongSchema])
@paginate
def songs(request: HttpRequest, tag_slug: str):
	return (
		MediaSong.objects.filter(tags__slug=tag_slug)
		.select_related('work_tag')
		.prefetch_related('tags')
	)


class SongConnectionSchema(ConnectionSchema):
	site: SongConnectionTypes


@tag_router.get('song_connection', response=list[SongConnectionSchema])
def song_connection(request: HttpRequest, song_id: OtodbID):
	song = get_object_or_404(MediaSong.objects, id=song_id)
	return song.mediasongconnection_set


@tag_router.get('similar', response=list[TagWorkSchema])
def similar(request: HttpRequest, tag_slug: str):
	tag = get_object_or_404(TagWork, slug=tag_slug)
	tw = (
		MediaWork.active_objects.filter(tags=tag).visible().values_list('id', flat=True)
	)
	return (
		TagWork.objects.exclude(id=tag.id)
		.filter(works__in=Subquery(tw), deprecated=False)
		.annotate(shared_works_count=Count('works', filter=Q(works__in=Subquery(tw))))
		.order_by('-shared_works_count')
		.filter(shared_works_count__gt=3)
	)[:10]


@tag_router.get(
	'query_connection', response={200: ConnectionLookupResponse, 404: Error}
)
def query_connection(request: HttpRequest, url: str):
	results = {}  # tag.pk -> (tag, has_connection)

	split = urlsplit(url)
	segments = split.path.rstrip('/').split('/')[:9]
	variants = {url}
	for i in range(1, len(segments) + 1):
		prefix = f'{split.scheme}://{split.netloc}{"/".join(segments[:i])}'
		variants |= {prefix, prefix + '/'}

	# TagWork connections
	twc_results = {p for v in variants if (p := tag_work_connection_parser(v))}
	if twc_results:
		site_types, content_ids = zip(*twc_results)
		for tag in TagWork.objects.filter(
			tagworkconnection__site__in=site_types,
			tagworkconnection__content_id__in=content_ids,
			aliased_to__isnull=True,
		):
			results[tag.pk] = (tag, True)

	# Song connections -> work_tag
	sc_results = {p for v in variants if (p := song_connection_parser(v))}
	if sc_results:
		site_types, content_ids = zip(*sc_results)
		for song in MediaSong.objects.filter(
			mediasongconnection__site__in=site_types,
			mediasongconnection__content_id__in=content_ids,
		):
			tag = song.work_tag
			if tag.pk not in results:
				results[tag.pk] = (tag, True)

	# Media connections -> tag
	mc_results = {p for v in variants if (p := media_connection_parser(v))}
	if mc_results:
		site_types, content_ids = zip(*mc_results)
		for tag in TagWork.objects.filter(
			tagworkmediaconnection__site__in=site_types,
			tagworkmediaconnection__content_id__in=content_ids,
			aliased_to__isnull=True,
		):
			if tag.pk not in results:
				results[tag.pk] = (tag, True)

	# Creator/profile connections -> tag
	profile_parser = make_alt_value_parser(*profile_connection_parsers)
	pc_results = {p for v in variants if (p := profile_parser(v))}
	if pc_results:
		site_types, content_ids = zip(*pc_results)
		for tag in TagWork.objects.filter(
			tagworkcreatorconnection__site__in=site_types,
			tagworkcreatorconnection__content_id__in=content_ids,
			aliased_to__isnull=True,
		):
			if tag.pk not in results:
				results[tag.pk] = (tag, True)

	# Fallback: match tag names/aliases by last path segment of the URL
	last_segment = urlparse(url).path.rstrip('/').split('/')[-1]
	if last_segment:
		decoded_id = canonicalize_tag(unquote(last_segment))
		if decoded_id:
			name_matched = TagWork.objects.filter(
				Q(name=decoded_id) | Q(aliases__name=decoded_id),
				aliased_to__isnull=True,
			).exclude(pk__in=results.keys())
			for tag in name_matched:
				results[tag.pk] = (tag, False)

	if not results:
		raise ApiError(404, ErrorCode.NO_MATCHING_ENTITIES)

	entities = []
	for tag, has_connection in results.values():
		tag.has_connection = has_connection
		entities.append(tag)

	return 200, {'entities': entities}
