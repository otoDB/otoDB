import logging
from typing import Any, cast

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

WEBHOOK_URL: str | None = getattr(settings, 'OTODB_DISCORD_WEBHOOK_URL', None) or None
BASE_URL: str | None = (
	f'https://{settings.OTODB_FRONTEND_DOMAIN}'
	if getattr(settings, 'OTODB_FRONTEND_DOMAIN', None)
	else None
)
ENABLED = bool(WEBHOOK_URL and BASE_URL)

POST_EMOJI: dict[int, str] = {
	0: '📢',
	1: '💡',
	2: '🐛',
	3: '🌱',
}
POST_COLOR: dict[int, int] = {
	# Matches frontend tag colors
	0: 0xDC2626,  # red
	1: 0xE879F9,  # pink
	2: 0xFBBF24,  # orange
	3: 0x65A30D,  # green
}
DEFAULT_POST_COLOR = 0x0891B2
DEFAULT_COMMENT_COLOR = 0x9FA3A9
# Comments on posts (replies) will use Discord default color


def _send_webhook(embeds: list[dict[str, Any]]) -> None:
	payload = {
		'username': f'{settings.OTODB_CONFIG_DICT["site_name"]} Discussions',
		'embeds': embeds,
	}
	try:
		resp = requests.post(cast(str, WEBHOOK_URL), json=payload, timeout=5)
		resp.raise_for_status()
	except Exception:
		logger.exception('Discord webhook failed')


def _entity_info(
	model_name: str, entity_pk: int, comment_pk: int | None = None
) -> tuple[str, str | None]:
	"""Return (display_label, url_or_None) for a commentable entity."""
	match model_name:
		case 'mediawork':
			from otodb.models.media import MediaWork

			title: str | None = (
				MediaWork.objects.filter(pk=entity_pk)
				.values_list('title', flat=True)
				.first()
			)
			label = f'{title} (work #{entity_pk})' if title else f'work #{entity_pk}'
			return label, f'{BASE_URL}/work/{entity_pk}'
		case 'pool':
			return f'list #{entity_pk}', f'{BASE_URL}/list/{entity_pk}'
		case 'tagwork':
			from otodb.models.tag import TagWork

			slug: str | None = (
				TagWork.objects.filter(pk=entity_pk)
				.values_list('slug', flat=True)
				.first()
			)
			label = slug or f'tag #{entity_pk}'
			return label, f'{BASE_URL}/tag/{slug}' if slug else None
		case 'tagsong':
			from otodb.models.tag import TagSong

			slug: str | None = (
				TagSong.objects.filter(pk=entity_pk)
				.values_list('slug', flat=True)
				.first()
			)
			label = slug or f'song attribute #{entity_pk}'
			return label, f'{BASE_URL}/song_attribute/{slug}' if slug else None
		case 'account':
			from otodb.account.models import Account

			username: str | None = (
				Account.objects.filter(pk=entity_pk)
				.values_list('username', flat=True)
				.first()
			)
			label = username or f'user #{entity_pk}'
			return label, f'{BASE_URL}/user/{username}' if username else None
		case _:
			return f'{model_name} #{entity_pk}', None


def discord_thread(thread_id: int, username: str) -> None:
	if not ENABLED:
		return

	from otodb.models.posts import Thread, ThreadPost

	thread = Thread.objects.get(pk=thread_id)
	op = ThreadPost.objects.filter(thread=thread, num=1).first()
	page: str = op.body if op else ''
	description = (page[:2000] + '...') if len(page) > 2000 else page

	_send_webhook(
		[
			{
				'title': f'{POST_EMOJI.get(thread.category, "")} {thread.title}'.strip(),
				'description': description,
				'color': POST_COLOR.get(thread.category, DEFAULT_POST_COLOR),
				'url': f'{BASE_URL}/thread/{thread.pk}',
				'timestamp': (op.created_at if op else thread.created_at).isoformat(),
				'author': {
					'name': username,
					'url': f'{BASE_URL}/user/{username}',
				},
			}
		]
	)


def discord_threadpost(post_id: int, username: str) -> None:
	if not ENABLED:
		return

	from otodb.models.posts import ThreadPost

	post = ThreadPost.objects.select_related('thread').get(pk=post_id)
	thread = post.thread
	text: str = post.body
	description = (text[:2000] + '...') if len(text) > 2000 else text

	posts = ThreadPost.objects.filter(thread=thread, is_removed=False)
	_send_webhook(
		[
			{
				'title': f'💬 {thread.title}',
				'description': description,
				'url': f'{BASE_URL}/thread/{thread.pk}.{post.num}',
				'timestamp': post.created_at.isoformat(),
				'author': {
					'name': username,
					'url': f'{BASE_URL}/user/{username}',
				},
				'fields': [
					{
						'name': '↩️ Replies',
						'value': str(posts.count()),
						'inline': True,
					},
					{
						'name': '👥 Users',
						'value': str(posts.values('user').distinct().count()),
						'inline': True,
					},
				],
			}
		]
	)


def discord_comment(
	comment_id: int,
	model_name: str,
	entity_pk: int,
	username: str,
) -> None:
	if not ENABLED:
		return

	from django.contrib.contenttypes.models import ContentType

	from otodb.models import Comment

	comment = Comment.objects.get(pk=comment_id)
	text: str = comment.comment
	description = (text[:2000] + '...') if len(text) > 2000 else text
	label, url = _entity_info(model_name, entity_pk, comment.pk)

	ct = ContentType.objects.get(model=model_name)
	comments = Comment.objects.filter(content_type=ct, object_pk=entity_pk)

	embed: dict[str, Any] = {
		'title': f'💬 {label}',
		'description': description,
		'timestamp': comment.submit_date.isoformat(),
		'author': {
			'name': username,
			'url': f'{BASE_URL}/user/{username}',
		},
		'fields': [
			{
				'name': '↩️ Replies',
				'value': str(comments.count()),
				'inline': True,
			},
			{
				'name': '👥 Users',
				'value': str(comments.values('user').distinct().count()),
				'inline': True,
			},
		],
	}
	if url:
		embed['url'] = url
	if model_name != 'post':
		embed['color'] = DEFAULT_COMMENT_COLOR
	_send_webhook([embed])
