#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/notify.py

import asyncio
import ipaddress
import json
import logging
import re
import socket
import urllib.parse

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

try:
	import aiohttp
	import aiohttp.abc
	import yarl
except ImportError:
	raise ImportError('missing aiohttp library (pip install aiohttp)')

from . import kanban


BASE_URL    = '' # set by app.py from HOST and PORT
STALE_DAYS  = 3 # a task in doing with no update for this many days shows in the digest
HOOK_FIELDS = ('title', 'status', 'priority', 'due', 'project', 'labels', 'assignees', 'description') # task fields whose changes go out on team webhooks
HOOK_FORMATS = ('', 'raw', 'slack', 'discord', 'teams', 'googlechat') # '' picks one from the URL; slack also covers Mattermost, Rocket.Chat and Zulip's Slack-compatible webhook
HOOK_COLORS  = {'todo': 0x8A85A8, 'doing': 0xA78BFA, 'done': 0x4ADE80} # Discord embed colour by status
MENTION_RE  = re.compile(r'(?<![\w@])@([a-z0-9_-]{2,32})')
REPLY_RE    = re.compile(r'^> \*\*@([a-z0-9_-]{2,32})\*\* \[wrote\]\(#/task/\d+/c/\d+\)', re.M) # the quote the Reply button starts a comment with
USER_AGENT  = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36'

HOOK_QUEUE  = None # (url, payload) posts waiting for HOOK_SENDER; past HOOK_MAX, the oldest is dropped
HOOK_MAX    = 500
HOOK_SENDER = None # background task posting HOOK_QUEUE, started on first use
SESSION     = None # shared HTTP session for sign-in providers, the update check and admins' ntfy servers, opened on first use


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
		try:
			zone = ZoneInfo(person['timezone'] or person['timezone_auto'] or conf['timezone'])
		except (KeyError, ValueError) as exc: # a zone that left tzdata, or a bad stored name, skips only this person
			logging.warning('ntfy check skipped %s: bad timezone %s', person['username'], exc)
			continue
		now   = datetime.now(zone)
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


async def deliver(user: dict, kind: str, task: dict, text: str, comment_id: int = None):
	'''
	Put a notification in a user's inbox if they can see the task, and push it to their ntfy topic if they want this kind pushed.

	:param user: Recipient row with prefs
	:param kind: mention, assign or activity
	:param task: Task dict
	:param text: Notification text
	:param comment_id: Comment the notification is about, so it opens scrolled to it
	'''

	actor = kanban.ACTOR.get()

	if actor and actor['id'] == user['id']:
		return

	async with kanban.connect() as db:
		lv = await kanban.levels(db, user)
		if lv is not None and not lv.get(task['project_id']):
			return
		await db.execute('INSERT INTO notifications (user_id, task_id, kind, actor, text, created, comment_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (user['id'], task['id'], kind, actor['username'] if actor else 'system', text, kanban.now(), comment_id))

	if user['ntfy_topic'] and user[f'notify_{kind}']: # the switches only decide what is pushed; the inbox keeps everything
		try:
			await send(user, text, f'{task["title"]}\n{task["project"]}', task['id'], tags={'mention': 'speech_balloon', 'assign': 'bust_in_silhouette', 'activity': 'memo'}[kind], comment_id=comment_id)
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


async def send(user: dict, title: str, message: str, task_id: int = None, priority: int = 3, tags: str = '', comment_id: int = None):
	'''
	Publish one ntfy message to a person's own server and topic (ntfy.sh when they set no server); raises on failure. Only an admin's server may be a private address
	(a self-hosted ntfy on the LAN); anyone else's must be public and is connected to at the checked address, so no user can make the server reach inside the network.

	:param user: Recipient with is_admin, ntfy_url, ntfy_topic and ntfy_token
	:param title: Notification title
	:param message: Body text
	:param task_id: Task to open when the notification is tapped
	:param priority: ntfy priority 1-5
	:param tags: ntfy tags (emoji shortcodes)
	:param comment_id: Comment to scroll to when the notification is tapped
	'''

	body    = {'topic': user['ntfy_topic'], 'title': title, 'message': message, 'priority': priority, 'tags': [tags] if tags else [], 'icon': f'{BASE_URL}/icons/icon-192.png'}
	headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}

	if task_id:
		body['click'] = f'{BASE_URL}/#/task/{task_id}' + (f'/c/{comment_id}' if comment_id else '')
	if user.get('ntfy_token'):
		headers['Authorization'] = f'Bearer {user["ntfy_token"]}'

	url     = (user.get('ntfy_url') or 'https://ntfy.sh').rstrip('/')
	address = None if user.get('is_admin') else await webhook_address(urllib.parse.urlsplit(url).hostname or '')

	await post(url, json.dumps(body).encode('utf-8'), headers, address)


async def post(url: str, body: bytes, headers: dict, address: str = None):
	'''
	POST a body and raise on failure or any non-2xx reply; redirects are never followed.

	:param url: Full URL
	:param body: Request body
	:param headers: Request headers
	:param address: Checked IP address to connect to instead of looking the hostname up again, or None for the shared session's own lookup
	'''

	pinned = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PinnedResolver(address), force_close=True), timeout=aiohttp.ClientTimeout(total=10)) if address else None

	try:
		async with (pinned or session()).post(yarl.URL(url, encoded=True), data=body, headers=headers, allow_redirects=False) as resp:
			if not 200 <= resp.status < 300:
				raise OSError(f'HTTP {resp.status} from {resp.url.host}')
	finally:
		if pinned:
			await pinned.close()


def session() -> aiohttp.ClientSession:
	'''Return the shared HTTP session, opening it on first use.'''

	global SESSION

	if not SESSION or SESSION.closed:
		SESSION = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), headers={'User-Agent': USER_AGENT})

	return SESSION


async def session_close():
	'''Close the shared HTTP session at shutdown.'''

	if SESSION:
		await SESSION.close()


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
	cid   = after['comments'][-1]['id'] if comment else None # comment_add returns the task with the new comment last

	for name in sorted(set(after['assignees']) - old):
		if name in people:
			await deliver(people[name], 'assign', after, f'{who} assigned you {tag}')
			done.add(name)

	text = comment
	if not before or before['description'] != after['description']:
		text += '\n' + after['description']
	seen = set(MENTION_RE.findall(before['description'])) if before and not comment else set()

	replied = set(REPLY_RE.findall(comment))

	for name in sorted(set(MENTION_RE.findall(text)) - seen - done):
		if name in people:
			await deliver(people[name], 'mention', after, f'{who} replied to you on {tag}' if name in replied else f'{who} mentioned you in {tag}', cid)
			done.add(name)

	what = f'{who} commented on {tag}' if comment else f'{who} moved {tag} to {after["status"]}' if before and before['status'] != after['status'] else ''

	if what:
		for name in after['assignees']:
			if name in people and name not in done:
				await deliver(people[name], 'activity', after, what, cid)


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
			HOOK_QUEUE.task_done() # counts as handled, so a shutdown drain does not wait on it
			logging.warning('team webhook queue full, dropped a %s post', dropped[1]['event'])
		HOOK_QUEUE.put_nowait((url, payload))


def own_addresses() -> set:
	'''Return this machine's own IP addresses (Linux: every interface, from /proc), so a public one is never a webhook target: a request to it would reach services listening here.'''

	found = set()

	try:
		with open('/proc/net/fib_trie') as f:
			lines = f.read().splitlines()
		found |= {lines[i - 1].split()[-1] for i, text in enumerate(lines) if text.strip() == '/32 host LOCAL'}
	except OSError:
		pass

	try:
		with open('/proc/net/if_inet6') as f:
			found |= {str(ipaddress.IPv6Address(int(row.split()[0], 16))) for row in f if row.strip()}
	except OSError:
		pass

	try:
		found |= {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, proto=socket.IPPROTO_TCP)}
	except OSError:
		pass

	return found


async def webhook_address(host: str) -> str:
	'''
	Resolve a host once and return the address to connect to, raising ValueError unless every address it resolves to is public (no loopback, LAN, tailnet or cloud metadata) and none is this machine's own. The send connects to this exact address, so a second lookup can never point it somewhere else.
	Any spelling of an address (hex, octal, decimal, short or Unicode digits) is checked as the address it resolves to.

	:param host: Hostname or IP literal
	'''

	try:
		addresses = [info[4][0] for info in await asyncio.get_running_loop().getaddrinfo(host, None, proto=socket.IPPROTO_TCP)]
	except (OSError, UnicodeError):
		raise ValueError(f'{host} does not resolve')

	if not addresses or not all(ipaddress.ip_address(address.split('%')[0]).is_global for address in addresses):
		raise ValueError(f'{host} is not a public address')

	if {str(ipaddress.ip_address(address.split('%')[0])) for address in addresses} & own_addresses():
		raise ValueError(f'{host} is this server\'s own address')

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
	POST one payload to the address checked by webhook_address, shaped for the chat service the team's webhook points at; raises on failure or any non-2xx reply, and redirects are never followed. A key= URL parameter is sent as a Bearer header instead, keeping it out of proxy logs (except for Google Chat, which needs it in the address).

	:param url: Webhook URL
	:param payload: Event payload
	'''

	parts   = urllib.parse.urlsplit(url)
	address = await webhook_address(parts.hostname or '')
	query   = urllib.parse.parse_qsl(parts.query)
	headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}

	async with kanban.connect() as db:
		row = (await db.execute('SELECT webhook_format FROM teams WHERE webhook = ? LIMIT 1', (url,))).fetchone()

	fmt     = hook_format(url, row['webhook_format'] if row else '')
	payload = hook_body(fmt, payload)

	if fmt != 'googlechat' and (key := next((v for k, v in query if k == 'key'), None)): # Google Chat needs its key in the address
		headers['Authorization'] = f'Bearer {key}'
		query = [(k, v) for k, v in query if k != 'key']

	url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))

	await post(url, json.dumps(payload).encode('utf-8'), headers, address)


def hook_format(url: str, chosen: str = '') -> str:
	'''
	Return the message format for a webhook: the one a team owner picked, else one recognized from the URL, else raw JSON.

	:param url: Webhook URL
	:param chosen: Format set on the team, '' for automatic
	'''

	if chosen:
		return chosen

	parts = urllib.parse.urlsplit(url)
	host  = (parts.hostname or '').lower()

	if host == 'hooks.slack.com' or parts.path.startswith('/api/v1/external/slack_incoming') or re.match(r'/hooks/[A-Za-z0-9]{10,}', parts.path): # Slack, Zulip, Mattermost and Rocket.Chat
		return 'slack'
	if host in ('discord.com', 'discordapp.com', 'canary.discord.com', 'ptb.discord.com') and parts.path.startswith('/api/webhooks/'):
		return 'discord'
	if host.endswith(('.webhook.office.com', '.logic.azure.com', '.powerplatform.com')):
		return 'teams'
	if host == 'chat.googleapis.com':
		return 'googlechat'

	return 'raw'


def hook_body(fmt: str, payload: dict) -> dict:
	'''
	Turn an event payload into the message a chat service expects; raw sends it as it is. Text from tasks is escaped for each service, so a title can never ping @channel or @everyone.

	:param fmt: raw, slack, discord, teams or googlechat
	:param payload: Event payload from webhook or webhook_bulk
	'''

	if fmt == 'raw':
		return payload

	who   = payload['actor'] + (f' ({payload["agent"]})' if payload.get('agent') else '')
	tasks = payload['tasks'] if payload['event'] == 'bulk' else [payload['task']]
	esc   = {'slack': lambda t: t.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'), 'googlechat': lambda t: t.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'), 'discord': lambda t: re.sub(r'([\\*_~`|>\[\]()])', r'\\\1', t), 'teams': lambda t: re.sub(r'([\\*_~`>\[\]()#])', r'\\\1', t)}[fmt]
	link  = {'slack': lambda t: f'<{t["url"]}|#{t["id"]} {esc(t["title"])}>', 'googlechat': lambda t: f'<{t["url"]}|#{t["id"]} {esc(t["title"])}>', 'discord': lambda t: f'[#{t["id"]} {esc(t["title"])}]({t["url"]})', 'teams': lambda t: f'[#{t["id"]} {esc(t["title"])}]({t["url"]})'}[fmt]
	bold  = (lambda t: f'*{t}*') if fmt in ('slack', 'googlechat') else (lambda t: f'**{t}**')

	if payload['event'] == 'bulk':
		head  = f'{bold(esc(who))} {"deleted" if payload["action"] == "deleted" else "updated"} {len(tasks)} task{"s" if len(tasks) != 1 else ""}' + (f' ({esc(", ".join(payload["fields"]))})' if payload.get('fields') else '')
		lines = [head] + [f'• {link(t)}' for t in tasks[:10]] + ([f'and {len(tasks) - 10} more'] if len(tasks) > 10 else [])
	else:
		task  = payload['task']
		where = f'{link(task)} in {esc(task["project"])}'
		value = lambda v: esc(', '.join(v) if isinstance(v, list) and v else 'none' if not v and v != 0 else str(v))
		moved = payload['event'] == 'updated' and [c['field'] for c in payload['changes']] == ['status']
		if moved: # the common case gets one line
			lines = [f'{bold(esc(who))} moved {where} to {bold(value(payload["changes"][0]["new"]))}']
		else:
			lines = [f'{bold(esc(who))} {({"created": "created", "deleted": "deleted", "commented": "commented on"}).get(payload["event"], "updated")} {where}']
			lines += [f'• {esc(c["field"])}' + ('' if c['field'] == 'description' else f': {value(c["old"])} → {value(c["new"])}') for c in payload.get('changes') or []]
		if payload.get('comment'):
			lines.append('> ' + esc(payload['comment'][:500]).replace('\n', '\n> '))

	text = '\n'.join(lines)

	if fmt == 'slack':
		return {'text': text, 'unfurl_links': False}
	if fmt == 'googlechat':
		return {'text': text}
	if fmt == 'discord':
		embed = {'description': text[:4000], 'color': HOOK_COLORS.get(tasks[0]['status'], HOOK_COLORS['todo']) if len(tasks) == 1 else HOOK_COLORS['todo']}
		return {'username': 'kanopy', 'embeds': [embed], 'allowed_mentions': {'parse': []}}

	card = {'$schema': 'http://adaptivecards.io/schemas/adaptive-card.json', 'type': 'AdaptiveCard', 'version': '1.4', 'body': [{'type': 'TextBlock', 'text': line, 'wrap': True} for line in lines]} # teams
	return {'type': 'message', 'attachments': [{'contentType': 'application/vnd.microsoft.card.adaptive', 'content': card}]}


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
		finally:
			HOOK_QUEUE.task_done()


async def webhook_drain(seconds: float):
	'''
	At shutdown, give queued webhook posts up to this long to go out, then stop the sender; whatever is left is logged as dropped.

	:param seconds: Most time to wait
	'''

	if not HOOK_SENDER or HOOK_SENDER.done():
		return

	try:
		await asyncio.wait_for(HOOK_QUEUE.join(), seconds)
	except TimeoutError:
		logging.warning('shutting down with %d team webhook posts unsent', HOOK_QUEUE.qsize())

	HOOK_SENDER.cancel()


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

	hooked = {} # project id -> whether a webhook covers it, looked up once each
	out    = []

	for t in await kanban.tasks(ids=ids, archived=True, brief=True):
		if t['project_id'] not in hooked:
			hooked[t['project_id']] = bool(await webhook_urls(t['project_id']))
		if hooked[t['project_id']]:
			out.append(t['id'])

	return out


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


class PinnedResolver(aiohttp.abc.AbstractResolver):
	'''Answers every lookup with one already-checked address, so a connection can never go anywhere else; TLS is still verified against the hostname.'''

	def __init__(self, address: str):
		'''
		Remember the address to connect to.

		:param address: IP address
		'''

		self.address = address


	async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list:
		'''
		Return the pinned address for any host.

		:param host: Hostname being looked up
		:param port: Port
		:param family: Address family asked for
		'''

		return [{'hostname': host, 'host': self.address, 'port': port, 'family': socket.AF_INET6 if ':' in self.address else socket.AF_INET, 'proto': 0, 'flags': socket.AI_NUMERICHOST}]


	async def close(self):
		'''Nothing to release.'''
