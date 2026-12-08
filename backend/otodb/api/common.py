import inspect
import operator
import re
from abc import abstractmethod
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from functools import reduce, wraps
from typing import Annotated, Any, Literal, NamedTuple, Self

import lark
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connection
from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet
from django.http import HttpRequest
from ninja import Field, Header, ModelSchema, Query, Router, Schema
from ninja.errors import HttpError
from ninja.utils import contribute_operation_args
from pydantic import (
	GetCoreSchemaHandler,
	GetJsonSchemaHandler,
	create_model,
	field_validator,
	model_validator,
)
from pydantic_core import core_schema

from otodb.account.models import Account
from otodb.common import NFKC, slugify_tag
from otodb.models import (
	MediaSong,
	MediaWork,
	ModerationEvent,
	Pool,
	PoolItem,
	SongRelation,
	WorkRelation,
	WorkSource,
)
from otodb.models.enums import (
	PLATFORM_TIMEZONES,
	ErrorCode,
	FlagStatus,
	LanguageTypes,
	Platform,
	Preferences,
	PreferencesValueTypeMap,
	ProfileConnectionTypes,
	Rating,
	Role,
	Route,
	SongRelationTypes,
	Status,
	WorkOrigin,
	WorkRelationTypes,
	WorkStatus,
	WorkTagCategory,
)
from otodb.models.tag import OtodbTagModel
from otodb.revision_db import db_revision


class AuthedHttpRequest(HttpRequest):
	user: Account


class Error(Schema):
	code: ErrorCode
	data: dict | None = None


class OtodbID(int):
	@classmethod
	def __get_pydantic_core_schema__(cls, source, handler: GetCoreSchemaHandler):
		return core_schema.no_info_after_validator_function(
			cls.validate,
			core_schema.union_schema(
				[
					core_schema.int_schema(),
					core_schema.str_schema(),
				]
			),
			serialization=core_schema.plain_serializer_function_ser_schema(
				cls.serialize
			),
		)

	@classmethod
	def validate(cls, v):
		if isinstance(v, int):
			return v
		if isinstance(v, str):
			return int(v)
		raise TypeError('Invalid type')

	@classmethod
	def serialize(cls, v):
		return str(v)

	@classmethod
	def __get_pydantic_json_schema__(cls, core_schema, handler: GetJsonSchemaHandler):
		schema = handler(core_schema)
		schema.update(type='string')
		schema.pop('anyOf')
		return schema


class ProfileSchema(ModelSchema):
	id: OtodbID
	level: Account.Levels
	date_created: datetime

	class Meta:
		model = Account
		fields = ['username', 'date_created']


class TagLangPreferenceSchema(Schema):
	tag: str = Field(..., alias='tag.name')
	slug: str = Field(..., alias='tag.slug')
	lang: LanguageTypes = Field(..., gt=0)


class TagWorkSchema(Schema):
	id: OtodbID
	lang_prefs: list[TagLangPreferenceSchema]
	aliased_to: TagWorkSchema | None
	name: str
	slug: str
	category: WorkTagCategory
	deprecated: bool


class ConnectionTagResult(TagWorkSchema):
	has_connection: bool


class ConnectionLookupResponse(Schema):
	entities: list[ConnectionTagResult]


class WorkSourceSchema(ModelSchema):
	id: OtodbID
	added_by: ProfileSchema
	thumbnail: str | None = None  # Exposed as property
	media_title: str | None = None
	platform: Platform
	work_origin: WorkOrigin
	work_status: WorkStatus

	@staticmethod
	def resolve_media_title(obj):
		return obj.media.title if obj.media else None

	@staticmethod
	def resolve_published_at(obj):
		if obj.published_at is None:
			return None
		return obj.published_at.astimezone(PLATFORM_TIMEZONES[obj.platform])

	class Meta:
		model = WorkSource
		fields = [
			'url',
			'published_date',
			'published_at',
			'work_width',
			'work_height',
			'work_duration',
			'title',
			'description',
			'source_id',
			'uploader_id',
			'is_pending',
			'media',
		]


class TagWorkInstanceThinSchema(TagWorkSchema):
	sample: bool
	creator_roles: list[int] | None

	@field_validator('creator_roles', mode='before', check_fields=False)
	@classmethod
	def roles(cls, value: int | None) -> list[int] | None:
		return [r for r in Role if r & value] if value else None


class TagWorkInstanceSchema(TagWorkInstanceThinSchema):
	primary_path: list[TagWorkSchema]


class RelationSchema(Schema):
	A_id: OtodbID
	B_id: OtodbID
	relation: int


class WorkRelationSchema(RelationSchema):
	relation: WorkRelationTypes


class SongRelationSchema(RelationSchema):
	relation: SongRelationTypes


class SlimWorkSchema(ModelSchema):
	id: OtodbID
	thumbnail: str | None = None  # Exposed as property
	status: Status

	class Meta:
		model = MediaWork
		fields = ['title']


class WikiPageContentSchema(Schema):
	lang: LanguageTypes
	page: str
	title: str | None = None


class PendingModerationEventSchema(ModelSchema):
	"""Thin view of a pending flag or appeal exposed on a work."""

	id: OtodbID
	by: ProfileSchema | None = None
	status: FlagStatus

	class Meta:
		model = ModerationEvent
		fields = ['reason', 'date']


class WorkSchema(ModelSchema):
	id: OtodbID
	thumbnail_source_id: OtodbID | None
	tags: list[TagWorkInstanceSchema] = Field(..., alias='tags_annotated')
	thumbnail: str | None = None  # Exposed as property
	pending_flag: PendingModerationEventSchema | None = None
	pending_appeal: PendingModerationEventSchema | None = None
	relations: tuple[list[WorkRelationSchema], list[SlimWorkSchema]]
	rating: Rating
	status: Status
	wiki_page: list[WikiPageContentSchema] = Field([], alias='wikipage_set')

	class Meta:
		model = MediaWork
		fields = ['title', 'description']


class ThinWorkSchema(ModelSchema):
	id: OtodbID
	tags: list[TagWorkInstanceThinSchema] = Field(..., alias='tags_annotated_thin')
	thumbnail: str | None = None  # Exposed as property
	pending_flag: PendingModerationEventSchema | None = None
	pending_appeal: PendingModerationEventSchema | None = None
	status: Status

	class Meta:
		model = MediaWork
		fields = ['title']


class SourceCreationResponse(Schema):
	source_id: OtodbID | None = None
	work_id: OtodbID | None = None


class TagWorkInstanceInSchema(Schema):
	slug: str
	name: str | None = None
	# N.B. when name is supplied, it is assumed that the tag does not exist
	# in which case the accompanying slug should NEVER be used to create the new tag
	sample: bool | None = None
	roles: list[Annotated[int, Field(ge=1, le=max(Role.values))]] | None = None


class CreateWorkPayload(Schema):
	source_id: OtodbID
	title: str | None = None
	description: str | None = None
	rating: Rating = Rating.GENERAL
	tags: list[TagWorkInstanceInSchema] = []


class SourceSuggestionsResponse(Schema):
	title: str | None = None
	description: str | None = None
	source_tags: list[TagWorkSchema] = []
	new_tags: list[TagWorkSchema] = []
	creator_tags: list[TagWorkSchema] = []


class ListItemSchema(ModelSchema):
	work: ThinWorkSchema

	class Meta:
		model = PoolItem
		fields = ['description']


class ListSchema(ModelSchema):
	id: OtodbID
	author: ProfileSchema
	upstream: str | None = Field(None, alias='poolupstream')

	class Meta:
		model = Pool
		fields = ['name', 'description']

	@field_validator('upstream', mode='before', check_fields=False)
	@classmethod
	def upstream_str(cls, value) -> str:
		return value.upstream


def make_decorator(before, after=None):
	def universal_decorator(func):
		if inspect.iscoroutinefunction(func):

			@wraps(func)
			async def async_wrapper(request, *args, **kwargs):
				request, args, kwargs = before(request, *args, **kwargs)
				ret = await func(request, *args, **kwargs)
				if after is None:
					return ret
				return await sync_to_async(after)(ret, request, *args, **kwargs)

			return async_wrapper
		else:

			@wraps(func)
			def sync_wrapper(request, *args, **kwargs):
				request, args, kwargs = before(request, *args, **kwargs)
				ret = func(request, *args, **kwargs)
				if after is None:
					return ret
				return after(ret, request, *args, **kwargs)

			return sync_wrapper

	return universal_decorator


def perm_decorator_ctor(uf):
	def before(request, *args, **kwargs):
		if uf(request.user):
			return request, args, kwargs
		else:
			raise HttpError(403, 'Forbidden')

	return make_decorator(before)


user_is_trusted = perm_decorator_ctor(
	lambda user: user.level > Account.Levels.RESTRICTED
)
user_is_editor = perm_decorator_ctor(lambda user: user.is_editor)
user_is_mod = perm_decorator_ctor(lambda user: user.is_mod)
user_is_admin = perm_decorator_ctor(lambda user: user.is_admin)


class ApiError(Exception):
	def __init__(self, status: int, code: ErrorCode, data: dict | None = None) -> None:
		super().__init__(code.name)
		self.status = status
		self.code = code
		self.data = data


def ensure_can_moderate(user: Account, work: MediaWork | None) -> None:
	"""Block anybody below mod from resolving a work they contributed to."""
	if user.is_mod:
		return
	if work is not None and work.was_contributed_by(user):
		raise ApiError(403, ErrorCode.SELF_MODERATION)


def post_relations(cls, obj_id: int, payload: list[RelationSchema]):
	assert cls is MediaWork or cls is MediaSong
	assert all(rel.A_id == obj_id or rel.B_id == obj_id for rel in payload)

	rel_cls, _rt_cls = (
		(WorkRelation, WorkRelationTypes)
		if cls is MediaWork
		else (SongRelation, SongRelationTypes)
	)
	old_As, old_Bs = (
		rel_cls.objects.filter(A_id=obj_id),
		rel_cls.objects.filter(B_id=obj_id),
	)
	new_As_B, new_Bs_A = (
		[rel.B_id for rel in payload if rel.A_id == obj_id],
		[rel.A_id for rel in payload if rel.B_id == obj_id],
	)

	old_As.exclude(B_id__in=new_As_B).delete()
	old_Bs.exclude(A_id__in=new_Bs_A).delete()

	if cls is MediaWork:
		assert not cls.objects.filter(
			id__in=new_As_B + new_Bs_A,
			moved_to__isnull=False,
		).exists()

	for rel in payload:
		rel_cls.objects.update_or_create(
			A_id=rel.A_id,
			B_id=rel.B_id,
			defaults={'relation': rel.relation},
		)


class ConnectionSchema(Schema):
	site: int
	content_id: Annotated[str, Query(min_length=1)]
	dead: bool | None = None


@model_validator(mode='after')
def _UserPreferenceSchema_verify_value(self) -> Self:
	disallowed_values = {
		Preferences.LANGUAGE: [LanguageTypes.NOT_APPLICABLE],
	}
	for setting, value in self.dict().items():
		if value is not None:
			setting = getattr(Preferences, setting)
			v = PreferencesValueTypeMap[setting](value)
			if setting in disallowed_values:
				assert v not in disallowed_values[setting]
			setattr(self, setting.name, v)
	return self


UserPreferenceSchema = create_model(
	'UserPreferenceSchema',
	__base__=Schema,
	__validators__={'verify_value': _UserPreferenceSchema_verify_value},
	**{
		name: (PreferencesValueTypeMap[value], None)
		for name, value in zip(Preferences.names, Preferences.values)
	},
)


def re_to_parser(regex):
	def matcher(link):
		m = regex.fullmatch(link)
		if m:
			return m.group(1)

	return matcher


def make_alt_value_parser(*parsers):
	def match(link):
		for v, parser in parsers:
			parse = parser(link)
			if parse:
				return (v, parse)

	return match


profile_connection_parsers = [
	(
		ProfileConnectionTypes.NICONICO,
		re_to_parser(
			re.compile(
				r'https?:\/\/www\.nico(?:video|log)\.jp\/user\/(\d+)\/?(?:[?#].*)?'
			)
		),
	),
	(
		ProfileConnectionTypes.YOUTUBE,
		re_to_parser(
			re.compile(r'https?:\/\/www\.youtube\.com\/([^/?#]+(?:\/[^/?#]+)*)\/?')
		),
	),
	(
		ProfileConnectionTypes.BILIBILI,
		re_to_parser(re.compile(r'https?:\/\/space\.bilibili\.com\/(\d+)\/?')),
	),
	(
		ProfileConnectionTypes.TWITTER,
		re_to_parser(
			re.compile(
				r'https?:\/\/(?:twitter|x)\.com\/((?:[A-Za-z0-9_]{1,15})|(?:i\/user\/\d+))\/?'
			)
		),
	),
	(
		ProfileConnectionTypes.BLUESKY,
		re_to_parser(re.compile(r'https?:\/\/bsky\.app\/profile\/(.+?)(?:\/*)')),
	),
	(
		ProfileConnectionTypes.SOUNDCLOUD,
		re_to_parser(re.compile(r'https?:\/\/soundcloud\.com\/(.+?)(?:\/*)')),
	),
	(
		ProfileConnectionTypes.OTOMAD_SITE,
		re_to_parser(re.compile(r'https?:\/\/otomad\.site\/@([A-Za-z0-9_]+)\/?')),
	),
	(ProfileConnectionTypes.WEBSITE, re_to_parser(re.compile(r'(https?://.+)'))),
]


def print_queries(f):
	@wraps(f)
	def wrapper(request, *args, **kwargs):
		from django.db import connection

		r = f(request, *args, **kwargs)
		print(connection.queries)
		return r

	return wrapper


_READ_ONLY_HTTP_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})


def track_revision(view_func):
	"""Wrap an endpoint so its writes are captured as one Revision by the DB triggers:
	open a `db_revision` transaction stamped with the request user + route (the route
	is tagged onto the handler by `@with_revision_route`). Read-only requests skip the
	transaction + stamping round-trips entirely -- they have nothing to capture.
	Handles sync and async handlers; for async, the sync DB work runs in a thread via
	`sync_to_async` (the same thread the handler's own `sync_to_async` DB calls use,
	so it shares the transaction).
	"""

	def _kwargs(request, kwargs):
		route = getattr(view_func, '_otodb_route', Route.UNKNOWN)
		if callable(route):
			route = route(request, kwargs)
		return {'user': getattr(request, 'user', None), 'route': route.value}

	if inspect.iscoroutinefunction(view_func):

		@wraps(view_func)
		async def async_wrapper(request, *args, **kwargs):
			if request.method in _READ_ONLY_HTTP_METHODS:
				return await view_func(request, *args, **kwargs)
			ctx = db_revision(**_kwargs(request, kwargs))
			await sync_to_async(ctx.__enter__)()
			try:
				ret = await view_func(request, *args, **kwargs)
			except BaseException as exc:
				if not await sync_to_async(ctx.__exit__)(
					type(exc), exc, exc.__traceback__
				):
					raise
				return None
			await sync_to_async(ctx.__exit__)(None, None, None)
			return ret

		return async_wrapper

	@wraps(view_func)
	def wrapper(request, *args, **kwargs):
		if request.method in _READ_ONLY_HTTP_METHODS:
			return view_func(request, *args, **kwargs)
		with db_revision(**_kwargs(request, kwargs)):
			return view_func(request, *args, **kwargs)

	return wrapper


def add_revision_message(message: str):
	"""Append to the current transaction's revision message (and to the Revision row too,
	if a capture trigger has already created it)."""
	with connection.cursor() as cursor:
		cursor.execute(
			"SELECT nullif(current_setting('otodb.message', true), ''),"
			" nullif(current_setting('otodb.rev_id', true), '')::bigint"
		)
		current, rev_id = cursor.fetchone()
		combined = (current + '\n' + message) if current else message
		cursor.execute("SELECT set_config('otodb.message', %s, true)", [combined])
		if rev_id is not None:
			cursor.execute(
				'UPDATE otodb_revision SET message = %s WHERE id = %s',
				[combined, rev_id],
			)


@contextmanager
def revision(
	user: Account | None = None, *, message: str = '', route: Route = Route.SYSTEM
):
	"""Wrap arbitrary tracked-model mutations into a single Revision (shell / programmatic
	use). Capture is done by the DB triggers; this only stamps the transaction."""
	if user is None:
		user = Account.get_system()
	with db_revision(user=user, message=message, route=route):
		yield


def with_revision_route(route: Route | Callable[[HttpRequest, dict], Route]):
	"""Tag endpoint with its revision route.

	`route` is either a fixed `Route` or a callable `(request, kwargs) -> Route` for
	endpoints whose route depends on the request (`kwargs` are the parsed operation
	arguments, so query/body params are available).
	"""

	def decorator(func):
		func._otodb_route = route
		return func

	return decorator


class RouterWithRevision(Router):
	def add_api_operation(self, path, methods, view_func, **kwargs):
		view_func = track_revision(view_func)
		return super().add_api_operation(path, methods, view_func, **kwargs)


def restrict_internal(f):
	@wraps(f)
	def wrapper(request, *args, **kwargs):
		secret = kwargs.pop('otodb-internal-secret')
		if secret == settings.INTERNAL_API_SECRET:
			return f(request, *args, **kwargs)
		else:
			raise HttpError(403, 'Forbidden')

	contribute_operation_args(wrapper, 'otodb-internal-secret', str, Header(...))

	return wrapper


class MetatagSpec(NamedTuple):
	kind: Any
	to_q: Callable


class OrderEnum:
	def __init__(self, enum):
		self.enum = enum

	@property
	def names(self):
		return self.enum.names

	def __getitem__(self, name):
		return self.enum[name]


def get_search_grammar(metatag_grammars: dict[str, MetatagSpec]):
	def metatag_rule(name: str, spec: MetatagSpec):
		if spec.kind is int:
			value_rule = 'range_value'
		elif spec.kind is str:
			value_rule = 'SLUG'
		elif spec.kind is datetime:
			value_rule = 'date_range_value'
		else:
			value_rule = f'{name.upper()}_VALUE'
		return f'{name}_meta: "{name}"i _META_CONN {value_rule}'

	enum_value_terminals = '\n'.join(
		f'{k.upper()}_VALUE: /{"|".join(sorted(spec.kind.names, key=len, reverse=True))}/i'
		for k, spec in metatag_grammars.items()
		if spec.kind not in (int, str, datetime)
	)

	return lark.Lark(rf"""
start: _WS? or_expr? _WS?
or_expr: and_expr (_WS? _OR _WS? and_expr)*
and_expr: atom (_WS atom)*
atom: MODIFIERS? (tag_part | metatag_part | _LPAR _WS? or_expr _WS? _RPAR)

tag_part: TAG_MODIFIERS? SLUG attr_block*
attr_block: _LBRACK attr_assertion _RBRACK
attr_assertion: SLUG                            -> attr_bool_pos
              | "-" SLUG                        -> attr_bool_neg
              | SLUG _META_CONN attr_values     -> attr_kv
attr_values: attr_value ("," attr_value)*
attr_value: SLUG                                -> attr_value_pos
          | "-" SLUG                            -> attr_value_neg

range_value: range_atom ("," range_atom)*
range_atom: COMPARATOR INT      -> range_compare
          | INT _RANGE_EXC INT  -> range_between_exc
          | INT _RANGE_INC INT  -> range_between
          | INT _RANGE_EXC      -> range_min
          | INT _RANGE_INC      -> range_min
          | _RANGE_EXC INT      -> range_max_exc
          | _RANGE_INC INT      -> range_max
          | INT                 -> range_eq

date_range_value: date_range_atom ("," date_range_atom)*
date_range_atom: COMPARATOR _date_value               -> range_compare
               | _date_value _RANGE_EXC _date_value   -> range_between_exc
               | _date_value _RANGE_INC _date_value   -> range_between
               | _date_value _RANGE_EXC               -> range_min
               | _date_value _RANGE_INC               -> range_min
               | _RANGE_EXC _date_value               -> range_max_exc
               | _RANGE_INC _date_value               -> range_max
               | _date_value                          -> range_eq
_date_value: ABS_DATE | REL_DATE

MODIFIERS:     /[-]/
TAG_MODIFIERS: /[\^]/
SLUG:          /\w[\w-]*/u
COMPARATOR:    ">=" | "<=" | ">" | "<"
INT:           /\d+(_\d+)*/
ABS_DATE:      /\d{{4}}-\d{{2}}-\d{{2}}/
REL_DATE:      /\d+(\.\d+)?[a-z]+/i
_RANGE_EXC: "..."
_RANGE_INC: ".."
_LPAR:   "("
_RPAR:   ")"
_LBRACK: "["
_RBRACK: "]"
_OR: "|"
_WS: WS
{'\n'.join(metatag_rule(k, spec) for k, spec in metatag_grammars.items())}
{enum_value_terminals}
metatag_part: {'|'.join([k + '_meta' for k in metatag_grammars])}
_META_CONN: ":"

%import common.WS
""")


def _parse_range_atom(node):
	match node.data, node.children:
		case 'range_eq', (v,):
			return [('exact', int(v))]
		case 'range_compare', ('>', v):
			return [('gt', int(v))]
		case 'range_compare', ('>=', v):
			return [('gte', int(v))]
		case 'range_compare', ('<', v):
			return [('lt', int(v))]
		case 'range_compare', ('<=', v):
			return [('lte', int(v))]
		case 'range_between', (lo, hi):
			return [('range', (int(lo), int(hi)))]
		case 'range_between_exc', (lo, hi):
			return [('gte', int(lo)), ('lt', int(hi))]
		case 'range_min', (v,):
			return [('gte', int(v))]
		case 'range_max', (v,):
			return [('lte', int(v))]
		case 'range_max_exc', (v,):
			return [('lt', int(v))]
		case _:
			raise ValueError(
				f'unrecognized range_atom: {node.data!r}/{node.children!r}'
			)


_AGE_UNITS = {  # Order matters: `m` is a prefix of both and means minutes
	'seconds': timedelta(seconds=1),
	'minutes': timedelta(minutes=1),
	'hours': timedelta(hours=1),
	'days': timedelta(days=1),
	'weeks': timedelta(weeks=1),
	'months': timedelta(days=365.25 / 12),
	'years': timedelta(days=365.25),
}


def _date_bounds(token, now):
	"""
	The UTC interval a date value covers: `2010-03-15` is that whole day,
	`2w` is the instant 2 weeks before `now`
	"""
	if token.type == 'ABS_DATE':
		start = datetime.combine(date.fromisoformat(token), time.min, tzinfo=UTC)
		return start, start + timedelta(days=1)
	number, unit = re.fullmatch(r'([\d.]+)(\D+)', token.lower()).groups()
	unit = {'hr': 'hours', 'wk': 'weeks', 'yr': 'years'}.get(unit, unit)
	step = next((d for name, d in _AGE_UNITS.items() if name.startswith(unit)), None)
	if step is None:
		raise ValueError(f'unknown unit in {token!r}')
	instant = now - float(number) * step
	return instant, instant


def _day_or_instant(bound, token):
	"""The calendar day of a date's bound, or the exact instant of a relative one, so
	each field can compare calendar days its own way"""
	return bound.date() if token.type == 'ABS_DATE' else bound


def _date_compare(op, token, now):
	start, end = _date_bounds(token, now)
	if token.type == 'REL_DATE':  # Ages compare how old, so `<2w` is after now-2w
		op = {'<': '>', '<=': '>=', '>': '<', '>=': '<='}[op]
	lookup, bound = {
		'>': ('gte', end),
		'>=': ('gte', start),
		'<': ('lt', start),
		'<=': ('lt', end),
	}[op]
	return lookup, _day_or_instant(bound, token)


def _parse_date_atom(node, now):
	match node.data, node.children:
		case 'range_eq', (v,):
			start, end = _date_bounds(v, now)
			if v.type == 'REL_DATE':
				start = datetime.combine(start.date(), time.min, tzinfo=UTC)
				end = start + timedelta(days=1)
			return [('gte', _day_or_instant(start, v)), ('lt', _day_or_instant(end, v))]
		case 'range_compare', (op, v):
			return [_date_compare(op, v, now)]
		case 'range_min', (v,):
			return [_date_compare('>=', v, now)]
		case 'range_max', (v,):
			return [_date_compare('<=', v, now)]
		case 'range_max_exc', (v,):
			return [_date_compare('<', v, now)]
		case 'range_between' | 'range_between_exc', (a, b):
			lo, hi = sorted([a, b], key=lambda token: _date_bounds(token, now))
			start, _ = _date_bounds(lo, now)
			hi_start, hi_end = _date_bounds(hi, now)
			end = hi_end if node.data == 'range_between' else hi_start
			return [
				('gte', _day_or_instant(start, lo)),
				('lt', _day_or_instant(end, hi)),
			]
		case _:
			raise ValueError(
				f'unrecognized date_range_atom: {node.data!r}/{node.children!r}'
			)


class _AttrError(Exception):
	pass


class BoolAttr:
	"""
	Per-instance boolean attribute. Bracket form:
	`[name]` (true)
	`[-name]` (false)
	"""

	def __init__(self, field):
		self.field = field

	def apply(self, qs, values, negated):
		if values is not None:
			raise _AttrError(f'attribute {self.field!r} does not take values')
		return qs.filter(**{self.field: not negated})


class _KVEnumAttr:
	"""Base for KV bracket attributes whose values are enum members."""

	def __init__(self, field, enum):
		self.field = field
		self.enum = enum

	def _resolve(self, name):
		try:
			return int(self.enum[name.upper()])
		except KeyError:
			raise _AttrError(f'unknown {self.enum.__name__} value: {name!r}')

	def _split(self, values):
		positives, negatives = [], []
		for is_neg, name in values:
			(negatives if is_neg else positives).append(self._resolve(name))
		return positives, negatives

	def apply(self, qs, values, negated):
		if negated:
			raise _AttrError(
				f'attribute {self.field!r} cannot be negated as a whole; '
				f'use per-value `-` or negate the tag itself'
			)
		if values is None:
			raise _AttrError(f'attribute {self.field!r} requires values')
		return self._apply(qs, values)

	@abstractmethod
	def _apply(self, qs, values): ...


class EnumAttr(_KVEnumAttr):
	"""
	Integer-enum attribute. Bracket form:
	`[name:value]`
	`[name:v1,v2]` (matches if any of these values)
	`[name:-v]` (excludes this value)
	"""

	def _apply(self, qs, values):
		positives, negatives = self._split(values)
		if positives:
			qs = qs.filter(**{f'{self.field}__in': positives})
		if negatives:
			qs = qs.exclude(**{f'{self.field}__in': negatives})
		return qs


class BitmaskAttr(_KVEnumAttr):
	"""
	Per-instance integer-bitmask attribute. Bracket form:
	`[name:value]`
	`[name:v1,v2,-v3]`,
	`[name:any]`
	`[name:none]`
	"""

	def _apply(self, qs, values):
		if any(name in ('any', 'none') for _, name in values):
			if len(values) != 1 or values[0][0]:
				raise _AttrError(
					f'{self.field!r}: `any`/`none` must appear alone and unsigned'
				)
			(_, sentinel) = values[0]
			if sentinel == 'any':
				return qs.filter(**{f'{self.field}__gt': 0})
			return qs.filter(
				Q(**{f'{self.field}__isnull': True}) | Q(**{self.field: 0})
			)

		positives_list, negatives_list = self._split(values)
		positives = reduce(operator.or_, positives_list, 0)
		negatives = reduce(operator.or_, negatives_list, 0)
		considered = positives | negatives
		ann = f'_attr_{self.field}_{id(values)}'
		return qs.annotate(**{ann: F(self.field).bitand(considered)}).filter(
			**{ann: positives}
		)


def count_predicate_q(
	base: QuerySet,
	fk_field: str,
	op: Literal['exact', 'gt', 'gte', 'lt', 'lte', 'range'],
	value,  # int, or (low, high) for 'range'
	distinct_field: str | None = None,
) -> Q:
	"""
	Match rows (by `id`) of whatever queryset this `Q` filters, by how many
	`base` rows point at them via `fk_field`.

	For example, `songtags:>=3` on the work search is:
	`count_predicate_q(TagWorkInstance.objects.filter(<song tags>), 'work_id', 'gte', 3)`

	`distinct_field` counts distinct values of that field instead of rows.
	"""
	related = Q(Exists(base.filter(**{fk_field: OuterRef('id')})))

	# "At least one" and "none" don't need counting, just EXISTS / NOT EXISTS
	if (op, value) in (('gte', 1), ('gt', 0)):
		return related
	if (op, value) in (('exact', 0), ('lt', 1), ('lte', 0)):
		return ~related

	counter = Count(distinct_field, distinct=True) if distinct_field else Count('*')
	positive = Q(
		id__in=base.filter(**{f'{fk_field}__isnull': False})
		.values(fk_field)
		.annotate(c=counter)
		.filter(**{f'c__{op}': value})
		.values(fk_field)
	)

	zero_matches = (
		op == 'lte'
		or (op in ('exact', 'gte') and value == 0)
		or (op == 'lt' and value > 0)
		or (op == 'range' and value[0] == 0)
	)
	return positive | ~related if zero_matches else positive


def make_range_metatag(
	field=None, *, model=None, fk_field=None, count=False, **filters
):
	if count:
		return lambda op, value: count_predicate_q(
			model.objects.filter(**filters), fk_field, op, value
		)

	if model is not None:
		return lambda op, value: Exists(
			model.objects.filter(
				**{fk_field: OuterRef('id'), f'{field}__{op}': value}, **filters
			)
		)

	return lambda op, value: Q(**{f'{field}__{op}': value})


_NOOP = object()


class AbstractTagTransformer(lark.Transformer):
	TagModel: OtodbTagModel
	tag_join_name: str
	tagged_join_name: str
	metatag_grammars: dict
	attribute_handlers: dict = {}

	def __init__(self):
		super().__init__()
		self.orderings: list = []

	def transform(self, tree):
		self.orderings = []
		self.now = datetime.now(UTC)
		return super().transform(tree)

	def start(self, v):
		if not v or v[0] is _NOOP:
			return None
		return v[0]

	def or_expr(self, v):
		real = [c for c in v if c is not _NOOP]
		if not real:
			return _NOOP
		return real[0] if len(real) == 1 else reduce(operator.or_, real)

	def and_expr(self, v):
		real = [c for c in v if c is not _NOOP]
		if not real:
			return _NOOP
		return real[0] if len(real) == 1 else reduce(operator.and_, real)

	def atom(self, v):
		if len(v) == 1:
			return v[0]
		elif v[0] == '-':
			return _NOOP if v[1] is _NOOP else ~v[1]

	MODIFIERS = str
	TAG_MODIFIERS = str

	def SLUG(self, v):
		return NFKC(str(v))

	def attr_value_pos(self, v):
		return (False, str(v[0]))

	def attr_value_neg(self, v):
		return (True, str(v[0]))

	def attr_values(self, v):
		return list(v)

	def attr_bool_pos(self, v):
		return (str(v[0]), None, False)

	def attr_bool_neg(self, v):
		return (str(v[0]), None, True)

	def attr_kv(self, v):
		return (str(v[0]), v[1], False)

	def attr_block(self, v):
		return v[0]

	def tag_part(self, v):
		# v: [TAG_MODIFIERS?, SLUG, *attr_block_results]
		has_mod = str(v[0]) == '^'
		slug = v[1] if has_mod else v[0]
		attr_blocks = v[2:] if has_mod else v[1:]

		try:
			tag = self.TagModel.objects.get(slug=slugify_tag(slug))
		except self.TagModel.DoesNotExist:
			return Q(pk__in=[])
		if tag.aliased_to:
			tag = tag.aliased_to

		twi_q = self.TagInstanceModel.objects.filter(
			**{self.tagged_join_name: OuterRef('id')}
		)
		if has_mod:
			twi_q = twi_q.filter(**{self.tag_join_name: tag})
		else:
			ids = [tag.id, *tag.get_descendants().values_list('id', flat=True)]
			twi_q = twi_q.filter(**{f'{self.tag_join_name}__in': ids})

		try:
			twi_q = self._apply_attr_blocks(twi_q, attr_blocks)
		except _AttrError:
			return Q(pk__in=[])
		return Exists(twi_q)

	def _apply_attr_blocks(self, qs, blocks):
		"""Collapse `[attr:a][attr:b]` into `[attr:a,b]`, and so on"""
		grouped: dict[str, tuple[bool, list | None]] = {}
		for key, values, negated in blocks:
			if key not in grouped:
				grouped[key] = (negated, values)
				continue
			prev_neg, prev_vals = grouped[key]
			if prev_neg != negated or (values is None) != (prev_vals is None):
				raise _AttrError(f'conflicting brackets for {key!r}')
			grouped[key] = (
				negated,
				prev_vals if values is None else prev_vals + values,
			)

		for key, (negated, values) in grouped.items():
			handler = self.attribute_handlers.get(key)
			if handler is None:
				raise _AttrError(f'unknown tag attribute: {key!r}')
			qs = handler.apply(qs, values, negated)
		return qs

	def metatag_part(self, v):
		v = v[0]
		metatag = v.data.value[:-5]
		spec = self.metatag_grammars[metatag]
		if spec.kind in (int, datetime):
			atoms = v.children[0].children
			if spec.kind is int:
				groups = [_parse_range_atom(a) for a in atoms]
			else:
				try:
					groups = [_parse_date_atom(a, self.now) for a in atoms]
				except ValueError, OverflowError:
					# e.g. `2010-02-30`, an unknown unit, or out of range (`3000y`)
					return Q(pk__in=[])
			or_qs = [
				reduce(operator.and_, (spec.to_q(op, val) for op, val in group))
				for group in groups
			]
			return reduce(operator.or_, or_qs)
		if spec.kind is str:
			return spec.to_q(str(v.children[0]))
		E = spec.kind
		enum_val = E[str(v.children[0]).upper()]
		if isinstance(spec.kind, OrderEnum):
			self.orderings.append(spec.to_q(enum_val))
			return _NOOP
		return spec.to_q(enum_val)
