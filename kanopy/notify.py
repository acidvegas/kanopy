#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/notify.py

import asyncio
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import urllib.parse

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import kanban


BASE_URL    = '' # set by app.py from HOST and PORT
STALE_DAYS  = 3 # a task in doing with no update for this many days shows in the digest
HOOK_FIELDS = ('title', 'status', 'priority', 'due', 'project', 'labels', 'assignees', 'description') # task fields whose changes go out on team webhooks
MENTION_RE  = re.compile(r'(?<![\w@])@([a-z0-9_-]{2,32})')
USER_AGENT  = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36'

HOOK_QUEUE  = None # (url, payload) posts waiting for HOOK_SENDER; past HOOK_MAX, the oldest is dropped
HOOK_MAX    = 500
HOOK_SENDER = None # background task posting HOOK_QUEUE, started on first use


DEFAULTS = {
	'timezone'     : 'UTC',   # for people whose browser has not reported a timezone yet
	'due_time'     : '09:00', # due-today pushes, at this hour in each person's own timezone
	'digest_time'  : '09:00', # overdue digest, likewise
	'archive_days' : '30',
	'signup'       : 'invite' # invite: accounts only from invite links; open: anyone can sign up
}
PUSH_COLS = 'id, username, is_admin, ntfy_topic, ntfy_url, ntfy_token, notify_remind, notify_due, notify_digest, notify_agent, notify_mention, notify_assign, notify_activity, timezone, timezone_auto' # what pushes need, never avatars or password hashes


async def agent_done(task: dict, agent: str):
	'''
	Push to the person whose API token the agent used that it finished a task, if they have a topic and want these.

	:param task: Task dict from kanban.task
	:param agent: Agent tag
	'''

	if not (actor := kanban.ACTOR.get()):
		return

	async with kanban.connect() as db:
		user = (await db.execute(f'SELECT {PUSH_COLS} FROM users WHERE id = ?', (actor['id'],))).fetchone()

	if user and user['ntfy_topic'] and user['notify_agent']:
		try:
			await send(dict(user), f'{agent} finished #{task["id"]}', f'{task["title"]}\n{task["project"]}', task['id'], tags='white_check_mark')
		except Exception as exc:
			logging.warning('ntfy agent-done push failed: %s', exc)


async def check():
	'''Send each person's due reminder, due-today and digest pushes that have not gone out yet, at their own local time.'''

	conf  = await settings()
	open_ = await kanban.tasks(statuses=['todo', 'doing'], scheduled=True)

	async with kanban.connect() as db:
		people = [dict(row) for row in await db.execute(f"SELECT {PUSH_COLS} FROM users WHERE ntfy_topic != ''")]
		access = {person['id']: await kanban.levels(db, person) for person in people}

	for person in people:
		now   = datetime.now(ZoneInfo(person['timezone'] or person['timezone_auto'] or conf['timezone']))
		stamp = now.strftime('%Y-%m-%dT%H:%M')
		today = now.strftime('%Y-%m-%d')
		clock = now.strftime('%H:%M')
		floor = (now - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M')
		stale = (now - timedelta(days=STALE_DAYS)).strftime('%Y-%m-%d')
		seen  = access[person['id']]
		mine  = [t for t in open_ if person['username'] in t['assignees'] and (seen is None or seen.get(t['project_id']))] # skip tasks they lost access to; admins see all
		for t in mine:
			if person['notify_remind'] and t['remind_at'] and floor < t['remind_at'][:16] <= stamp:
				await once('remind', f'{person["id"]}:{t["id"]}:{t["remind_at"]}', lambda t=t, person=person: send(person, f'Reminder #{t["id"]}', f'{t["title"]}\n{t["project"]}', t['id'], priority=4, tags='bell'))
			if person['notify_due'] and clock >= conf['due_time'] and t['due'] and t['due'][:10] == today:
				await once('due', f'{person["id"]}:{t["id"]}:{today}', lambda t=t, person=person: send(person, f'Due today #{t["id"]}', f'{t["title"]}\n{t["project"]}', t['id'], tags='calendar'))
		title, body = digest(mine, today, stale)
		if person['notify_digest'] and title and clock >= conf['digest_time']:
			await once('digest', f'{person["id"]}:{today}', lambda title=title, body=body, person=person: send(person, title, body, tags='warning'))


async def deliver(user: dict, kind: str, task: dict, text: str):
	'''
	Put a notification in a user's inbox if they can see the task, and push it to their ntfy topic if they want this kind pushed.

	:param user: Recipient row with prefs
	:param kind: mention, assign or activity
	:param task: Task dict
	:param text: Notification text
	'''

	actor = kanban.ACTOR.get()

	if actor and actor['id'] == user['id']:
		return

	async with kanban.connect() as db:
		lv = await kanban.levels(db, user)
		if lv is not None and not lv.get(task['project_id']):
			return
		await db.execute('INSERT INTO notifications (user_id, task_id, kind, actor, text, created) VALUES (?, ?, ?, ?, ?, ?)', (user['id'], task['id'], kind, actor['username'] if actor else 'system', text, kanban.now()))

	if user['ntfy_topic'] and user[f'notify_{kind}']: # the switches only decide what is pushed; the inbox keeps everything
		try:
			await send(user, text, f'{task["title"]}\n{task["project"]}', task['id'], tags={'mention': 'speech_balloon', 'assign': 'bust_in_silhouette', 'activity': 'memo'}[kind])
		except Exception as exc:
			logging.warning('ntfy push to %s failed: %s', user['username'], exc)


def digest(tasks: list, today: str, stale: str) -> tuple:
	'''
	Build the daily digest: overdue tasks, then tasks stuck in doing. Returns ('', '') when there is nothing to send.

	:param tasks: Open tasks to consider
	:param today: Today as YYYY-MM-DD
	:param stale: Tasks in doing last updated on or before this date are stuck
	'''

	late  = sorted((t for t in tasks if t['due'] and t['due'][:10] < today), key=lambda t: t['due'])
	stuck = sorted((t for t in tasks if t['status'] == 'doing' and t['updated'][:10] <= stale), key=lambda t: t['updated'])
	parts = ([f'{len(late)} overdue'] if late else []) + ([f'{len(stuck)} stuck in doing'] if stuck else [])
	lines = [f'#{t["id"]} {t["title"]} (due {t["due"][:10]})' for t in late] + [f'#{t["id"]} {t["title"]} (doing, no update since {t["updated"][:10]})' for t in stuck]

	return ', '.join(parts), '\n'.join(lines[:20])


async def loop():
	'''Run check() every 30 seconds forever; meant for a background task.'''

	while True:
		try:
			await check()
		except Exception as exc:
			logging.warning('notify check failed: %s', exc)
		await asyncio.sleep(30)


async def once(kind: str, key: str, push):
	'''
	Run push() unless this notification was already sent, then record it. A failed push is logged and retried next pass, without holding up the others.

	:param kind: remind, due or digest
	:param key: Unique key within the kind
	:param push: Callable returning the awaitable that sends the notification
	'''

	async with kanban.connect() as db:
		if (await db.execute('SELECT 1 FROM sent WHERE kind = ? AND key = ?', (kind, key))).fetchone():
			return

	try:
		await push()
	except Exception as exc:
		logging.warning('ntfy %s push %s failed: %s', kind, key, exc)
		return

	async with kanban.connect() as db:
		await db.execute('INSERT OR IGNORE INTO sent (kind, key, at) VALUES (?, ?, ?)', (kind, key, kanban.now()))


async def save(values: dict):
	'''
	Validate and store the board's notification times, default timezone, auto-archive and signup.

	:param values: Settings from the UI
	'''

	clean = {}

	for key, value in values.items():
		if key not in DEFAULTS:
			continue
		value = str(value).strip()
		if key.endswith('_time') and not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', value):
			raise ValueError(f'{key} must look like HH:MM')
		if key == 'timezone':
			try:
				ZoneInfo(value)
			except Exception:
				raise ValueError(f'unknown timezone {value}')
		if key == 'archive_days' and not (value.isdigit() and int(value) <= 3650):
			raise ValueError('archive_days must be 0-3650 (0 turns it off)')
		if key == 'signup' and value not in ('invite', 'open'):
			raise ValueError('signup must be invite or open')
		clean[key] = value

	await kanban.settings_save(clean)


async def send(user: dict, title: str, message: str, task_id: int = None, priority: int = 3, tags: str = ''):
	'''
	Publish one ntfy message to a person's own server and topic (ntfy.sh when they set no server); raises on failure. Only an admin's server may be a private address
	(a self-hosted ntfy on the LAN); anyone else's must be public and is connected to at the checked address, so no user can make the server reach inside the network.

	:param user: Recipient with is_admin, ntfy_url, ntfy_topic and ntfy_token
	:param title: Notification title
	:param message: Body text
	:param task_id: Task to open when the notification is tapped
	:param priority: ntfy priority 1-5
	:param tags: ntfy tags (emoji shortcodes)
	'''

	body    = {'topic': user['ntfy_topic'], 'title': title, 'message': message, 'priority': priority, 'tags': [tags] if tags else []}
	headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}

	if task_id:
		body['click'] = f'{BASE_URL}/#/task/{task_id}'
	if user.get('ntfy_token'):
		headers['Authorization'] = f'Bearer {user["ntfy_token"]}'

	parts   = urllib.parse.urlsplit((user.get('ntfy_url') or 'https://ntfy.sh').rstrip('/'))
	secure  = parts.scheme == 'https'
	port    = parts.port or (443 if secure else 80)
	address = parts.hostname if user.get('is_admin') else await webhook_address(parts.hostname or '')
	conn    = PinnedHTTPSConnection(parts.hostname, port, address, timeout=10, context=ssl.create_default_context()) if secure else PinnedHTTPConnection(parts.hostname, port, address, timeout=10)

	await asyncio.to_thread(post, conn, parts.path or '/', json.dumps(body).encode('utf-8'), headers)


def post(conn: http.client.HTTPConnection, path: str, body: bytes, headers: dict):
	'''
	POST a body over a pinned connection and close it; raises on failure or any non-2xx reply. Blocking, so it runs in a worker thread.

	:param conn: Pinned connection, not yet open
	:param path: Path and query
	:param body: Request body
	:param headers: Request headers
	'''

	try:
		conn.request('POST', path, body=body, headers=headers)
		resp = conn.getresponse()
		resp.read()
		if not 200 <= resp.status < 300:
			raise OSError(f'HTTP {resp.status} from {conn.host}')
	finally:
		conn.close()


async def sent_purge(days: int = 30):
	'''
	Forget sent-push records older than the given days; every key holds a date or time, so old ones never come round again.

	:param days: Days to keep
	'''

	cutoff = (datetime.now(ZoneInfo('UTC')) - timedelta(days=days)).isoformat(timespec='seconds')

	async with kanban.connect() as db:
		await db.execute('DELETE FROM sent WHERE at < ?', (cutoff,))


async def settings() -> dict:
	'''Return notification settings with defaults filled in.'''

	return {**DEFAULTS, **{k: v for k, v in (await kanban.setting_values()).items() if k in DEFAULTS}}


async def task_event(before: dict, after: dict, comment: str = ''):
	'''
	Fan out assignment, @mention and activity notifications for one task change made by the signed-in user.

	:param before: Task before the change, or None for a new task
	:param after: Task after the change
	:param comment: Body of a new comment, if the change was a comment
	'''

	actor = kanban.ACTOR.get()

	if not actor:
		return

	await webhook('commented' if comment else 'updated' if before else 'created', before, after, comment)

	async with kanban.connect() as db:
		people = {row['username']: dict(row) for row in await db.execute(f'SELECT {PUSH_COLS} FROM users')}

	who   = actor['username']
	tag   = f'#{after["id"]}'
	done  = set()
	old   = set(before['assignees']) if before else set()

	for name in sorted(set(after['assignees']) - old):
		if name in people:
			await deliver(people[name], 'assign', after, f'{who} assigned you {tag}')
			done.add(name)

	text = comment
	if not before or before['description'] != after['description']:
		text += '\n' + after['description']
	seen = set(MENTION_RE.findall(before['description'])) if before and not comment else set()

	for name in sorted(set(MENTION_RE.findall(text)) - seen - done):
		if name in people:
			await deliver(people[name], 'mention', after, f'{who} mentioned you in {tag}')
			done.add(name)

	what = f'{who} commented on {tag}' if comment else f'{who} moved {tag} to {after["status"]}' if before and before['status'] != after['status'] else ''

	if what:
		for name in after['assignees']:
			if name in people and name not in done:
				await deliver(people[name], 'activity', after, what)


async def webhook(event: str, before: dict, after: dict, comment: str = ''):
	'''
	Post a task change made by the signed-in user to the webhook of every team its project is shared with.

	:param event: created, updated, commented or deleted
	:param before: Task before the change, or None for a new task
	:param after: Task after the change (the deleted task for deleted)
	:param comment: Body of a new comment, if the change was a comment
	'''

	if not (actor := kanban.ACTOR.get()):
		return

	changes = [{'field': key, 'old': None if key == 'description' else before[key], 'new': None if key == 'description' else after[key]} for key in HOOK_FIELDS if event == 'updated' and before[key] != after[key]] # descriptions are too long to repeat

	if event == 'updated' and not changes:
		return

	if not (urls := await webhook_urls(after['project_id'])):
		return

	for change in changes:
		if change['field'] == 'project' and not set(urls) <= set(await webhook_urls(before['project_id'])): # the old project is not shared with these teams
			change['old'] = 'a private project'

	task = {key: after[key] for key in ('id', 'title', 'project', 'status', 'priority', 'due', 'assignees', 'labels')}

	webhook_post(urls, {'event': event, 'actor': actor['username'], 'agent': kanban.AGENT.get(), 'task': dict(task, url=f'{BASE_URL}/#/task/{after["id"]}'), 'changes': changes, 'comment': comment})


async def webhook_bulk(action: str, before: dict, after: dict):
	'''
	Post one summary per webhook for a bulk change made by the signed-in user, instead of one message per task.

	:param action: updated or deleted
	:param before: Task id to task before the change
	:param after: Task id to task after the change (empty for deleted)
	'''

	if not (actor := kanban.ACTOR.get()):
		return

	groups = {}

	for task_id, old in before.items():
		new    = after.get(task_id, old)
		fields = [key for key in HOOK_FIELDS if old[key] != new[key]]
		if action == 'updated' and not fields:
			continue
		for url in await webhook_urls(new['project_id']):
			group = groups.setdefault(url, {'tasks': [], 'fields': set()})
			group['tasks'].append({'id': new['id'], 'title': new['title'], 'project': new['project'], 'status': new['status'], 'url': f'{BASE_URL}/#/task/{new["id"]}'})
			group['fields'].update(fields)

	for url, group in groups.items():
		webhook_post([url], {'event': 'bulk', 'action': action, 'actor': actor['username'], 'agent': kanban.AGENT.get(), 'tasks': group['tasks'], 'fields': sorted(group['fields'])})


def webhook_post(urls: list, payload: dict):
	'''
	Queue the payload for each URL; one background sender posts them in order, so a slow receiver never holds up a request and a burst never opens a connection per task at once.

	:param urls: Webhook URLs
	:param payload: Event payload
	'''

	global HOOK_QUEUE, HOOK_SENDER

	if not HOOK_SENDER or HOOK_SENDER.done():
		HOOK_QUEUE  = asyncio.Queue(HOOK_MAX)
		HOOK_SENDER = asyncio.get_running_loop().create_task(webhook_sender())

	for url in urls:
		if HOOK_QUEUE.full():
			dropped = HOOK_QUEUE.get_nowait()
			logging.warning('team webhook queue full, dropped a %s post', dropped[1]['event'])
		HOOK_QUEUE.put_nowait((url, payload))


async def webhook_address(host: str) -> str:
	'''
	Resolve a host once and return the address to connect to, raising ValueError unless every address it resolves to is public (no loopback, LAN, tailnet or cloud metadata). The send connects to this exact address, so a second lookup can never point it somewhere else.

	:param host: Hostname or IP literal
	'''

	try:
		addresses = [info[4][0] for info in await asyncio.get_running_loop().getaddrinfo(host, None, proto=socket.IPPROTO_TCP)]
	except (OSError, UnicodeError):
		raise ValueError(f'{host} does not resolve')

	if not addresses or not all(ipaddress.ip_address(address.split('%')[0]).is_global for address in addresses):
		raise ValueError(f'{host} is not a public address')

	return addresses[0]


async def webhook_public(host: str) -> bool:
	'''
	Return whether a host resolves only to public addresses.

	:param host: Hostname or IP literal
	'''

	try:
		await webhook_address(host)
	except ValueError:
		return False

	return True


async def webhook_send(url: str, payload: dict):
	'''
	POST one payload as JSON to the address checked by webhook_address; raises on failure or any non-2xx reply, and redirects are never followed. A key= URL parameter is sent as a Bearer header instead, keeping it out of proxy logs.

	:param url: Webhook URL
	:param payload: Event payload
	'''

	parts   = urllib.parse.urlsplit(url)
	secure  = parts.scheme == 'https'
	port    = parts.port or (443 if secure else 80)
	address = await webhook_address(parts.hostname or '')
	query   = urllib.parse.parse_qsl(parts.query)
	headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}

	if (key := next((v for k, v in query if k == 'key'), None)):
		headers['Authorization'] = f'Bearer {key}'
		query = [(k, v) for k, v in query if k != 'key']

	path = (parts.path or '/') + (f'?{urllib.parse.urlencode(query)}' if query else '')
	conn = PinnedHTTPSConnection(parts.hostname, port, address, timeout=10, context=ssl.create_default_context()) if secure else PinnedHTTPConnection(parts.hostname, port, address, timeout=10)

	await asyncio.to_thread(post, conn, path, json.dumps(payload).encode('utf-8'), headers)


async def webhook_sender():
	'''Post queued webhook payloads one at a time forever; meant for a background task.'''

	while True:
		url, payload = await HOOK_QUEUE.get()
		try:
			await webhook_send(url, payload)
			await webhook_status(url, '')
		except Exception as exc:
			logging.warning('team webhook %s failed: %s', payload['event'], exc)
			await webhook_status(url, str(exc)[:200] or type(exc).__name__)


async def webhook_status(url: str, error: str):
	'''
	Record the result of the latest send on the teams using this URL, so owners see failures on the team card; a success clears it.

	:param url: Webhook URL
	:param error: Error text, or empty for a success
	'''

	try:
		async with kanban.connect() as db:
			if error:
				await db.execute('UPDATE teams SET webhook_error = ?, webhook_failed = ? WHERE webhook = ?', (error, kanban.now(), url))
			else:
				await db.execute("UPDATE teams SET webhook_error = '', webhook_failed = NULL WHERE webhook = ? AND webhook_error != ''", (url,))
	except Exception as exc:
		logging.warning('could not record team webhook status: %s', exc)


async def webhook_tasks(ids: list) -> list:
	'''
	Return the ids among these tasks that some team webhook covers; none at all when no team has a webhook.

	:param ids: Task ids
	'''

	async with kanban.connect() as db:
		if not (await db.execute("SELECT 1 FROM teams WHERE webhook != ''")).fetchone():
			return []

	hooked = {}

	return [t['id'] for t in await kanban.tasks(ids=ids, archived=True, brief=True) if hooked.setdefault(t['project_id'], bool(await webhook_urls(t['project_id'])))]


async def webhook_urls(project_id: int) -> list:
	'''
	Return the webhook URLs of the teams a project is shared with, directly or through a parent project.

	:param project_id: Project id
	'''

	async with kanban.connect() as db:
		parent = {row['id']: row['parent_id'] for row in await db.execute('SELECT id, parent_id FROM projects')}
		chain  = []
		node   = project_id
		while node:
			chain.append(node)
			node = parent.get(node)
		return [row['webhook'] for row in await db.execute(f"SELECT DISTINCT t.webhook FROM shares s JOIN teams t ON t.id = s.team_id WHERE t.webhook != '' AND s.project_id IN ({kanban.marks(chain)})", chain)]


class PinnedHTTPConnection(http.client.HTTPConnection):
	'''HTTP connection to a fixed, already-checked address; the hostname is only used for the Host header.'''

	def __init__(self, host: str, port: int, address: str, **kwargs):
		'''
		Remember the address to connect to.

		:param host: Hostname for the Host header
		:param port: Port
		:param address: IP address to connect to
		'''

		super().__init__(host, port, **kwargs)
		self.address = address


	def connect(self):
		'''Connect to the pinned address instead of resolving the hostname again.'''

		self.sock = socket.create_connection((self.address, self.port), self.timeout)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
	'''HTTPS connection to a fixed, already-checked address; the certificate is still verified against the hostname.'''

	def __init__(self, host: str, port: int, address: str, **kwargs):
		'''
		Remember the address to connect to.

		:param host: Hostname for the Host header, SNI and certificate check
		:param port: Port
		:param address: IP address to connect to
		'''

		super().__init__(host, port, **kwargs)
		self.address = address


	def connect(self):
		'''Connect to the pinned address, then do TLS against the hostname.'''

		self.sock = self._context.wrap_socket(socket.create_connection((self.address, self.port), self.timeout), server_hostname=self.host)
