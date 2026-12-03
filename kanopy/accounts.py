#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/accounts.py

import asyncio
import base64
import hashlib
import hmac
import os
import re
import secrets
import urllib.parse

from datetime import datetime, timedelta, timezone

from zoneinfo import ZoneInfo

from . import kanban
from . import notify


INVITE_DAYS  = 7
SESSION_DAYS = 30
SETUP_KEY    = secrets.token_urlsafe(16) # the first admin can only be made with this, from the setup link printed at start, so no stranger can claim a fresh board
PASSWORD_MAX = 256 # characters; scrypt runs on every attempt, so a huge password must never reach it
PASSWORDS    = os.environ.get('KANOPY_PASSWORDS', '1') != '0' # 0 leaves sign-in and signup to the providers; the first admin still sets up with a password
TOKEN_ROLES  = {'viewer': 1, 'editor': 2, 'manager': 3, 'owner': 4} # highest role an API token may use
USERNAME_RE  = re.compile(r'^[a-z0-9_-]{2,32}$')
PREFS        = ('notify_remind', 'notify_due', 'notify_digest', 'notify_agent', 'notify_mention', 'notify_assign', 'notify_activity') # which pushes go to the user's ntfy topic
PUBLIC       = 'id, username, is_admin, ntfy_topic, ntfy_url, notify_remind, notify_due, notify_digest, notify_agent, notify_mention, notify_assign, notify_activity, timezone, timezone_auto, created, avatar_at'
AVATAR_MAX   = 512 * 1024 # bytes; the browser resizes before upload
AVATAR_MIME  = ('image/png', 'image/jpeg', 'image/webp', 'image/gif')
PROFILE      = ('status_emoji', 'status_text', 'status_until', 'location', 'website', 'socials', 'pgp_key') # what someone shares on their profile, shown only to people they work with
PROFILE_MAX  = {'status_emoji': 16, 'status_text': 80, 'location': 64, 'website': 200, 'pgp_key': 20_000} # characters each may hold
SOCIALS      = { # platform -> (pattern for the username, how to say it); a leading @ is dropped first, except on Mastodon
	'signal'  : (r'[A-Za-z][A-Za-z0-9_]{2,31}\.\d{2,10}', 'a Signal username like name.42'),
	'github'  : (r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})', 'a GitHub username'),
	'gitea'   : (r'[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?::\d{1,5})?/[A-Za-z0-9_.-]+', 'the server and username, like git.example.com/name'),
	'x'       : (r'[A-Za-z0-9_]{1,15}', 'an X username'),
	'discord' : (r'[a-z0-9_.]{2,32}', 'a Discord username'),
	'mastodon': (r'@?[A-Za-z0-9_]{1,30}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', 'a handle like @name@mastodon.social'),
	'bluesky' : (r'[A-Za-z0-9.-]+\.[A-Za-z]{2,}', 'a handle like name.bsky.social'),
	'nostr'   : (r'npub1[02-9ac-hj-np-z]{58}', 'an npub1... public key')
}
SOCIALS_MAX  = 10 # accounts on a profile
DUMMY_HASH   = 'scrypt$16384$8$1$' + '00' * 16 + '$' + '00' * 32 # checked against for unknown usernames so a miss costs as long as a hit


async def avatar_get(user_id: int) -> tuple:
	'''
	Return a user's picture as (bytes, mime) or raise LookupError.

	:param user_id: User id
	'''

	async with kanban.connect() as db:
		row = (await db.execute('SELECT avatar, avatar_mime FROM users WHERE id = ?', (user_id,))).fetchone()

	if not row or not row['avatar']:
		raise LookupError('no picture')

	return row['avatar'], row['avatar_mime']


async def avatar_set(user: dict, data: bytes, mime: str) -> dict:
	'''
	Set or clear (empty data) the user's own picture.

	:param user: User dict
	:param data: Image bytes
	:param mime: Image MIME type
	'''

	if data and mime not in AVATAR_MIME:
		raise ValueError('pictures must be PNG, JPEG, WebP or GIF')

	if len(data) > AVATAR_MAX:
		raise ValueError('picture is too large')

	async with kanban.connect() as db:
		await db.execute('UPDATE users SET avatar = ?, avatar_mime = ?, avatar_at = ? WHERE id = ?', (data or None, mime if data else None, kanban.now() if data else None, user['id']))
		row = (await db.execute(f'SELECT {PUBLIC} FROM users WHERE id = ?', (user['id'],))).fetchone()

	return dict(row)


def digest(token: str) -> str:
	'''
	Hash a random token for storage.

	:param token: Raw token
	'''

	return hashlib.sha256(token.encode()).hexdigest()


def expires(days: int) -> str:
	'''
	Return an ISO time some days from now.

	:param days: Days ahead
	'''

	return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec='seconds')


async def invite_check(token: str) -> dict:
	'''
	Return a usable invite or raise LookupError.

	:param token: Raw invite token
	'''

	async with kanban.connect() as db:
		row = (await db.execute('SELECT * FROM invites WHERE token = ? AND used IS NULL AND expires > ?', (digest(token), kanban.now()))).fetchone()

	if not row:
		raise LookupError('this invite link is invalid, used or expired')

	return dict(row)


async def invite_create(user: dict) -> dict:
	'''
	Create a single-use invite link token (admin only); the raw token is only returned here.

	:param user: Admin creating it
	'''

	need_admin(user)
	token = secrets.token_urlsafe(24)

	async with kanban.connect() as db:
		invite_id = (await db.execute('INSERT INTO invites (token, created_by, created, expires) VALUES (?, ?, ?, ?)', (digest(token), user['id'], kanban.now(), expires(INVITE_DAYS)))).lastrowid

	return {'id': invite_id, 'token': token}


async def invite_delete(user: dict, invite_id: int):
	'''
	Revoke an unused invite (admin only).

	:param user: Admin
	:param invite_id: Invite id
	'''

	need_admin(user)

	async with kanban.connect() as db:
		if not (await db.execute('DELETE FROM invites WHERE id = ? AND used IS NULL', (invite_id,))).rowcount:
			raise LookupError('invite not found or already used')


async def invites(user: dict) -> list:
	'''
	List invites, newest first (admin only).

	:param user: Admin
	'''

	need_admin(user)

	async with kanban.connect() as db:
		return [dict(row) for row in await db.execute('SELECT i.id, i.created, i.expires, i.used, u.username AS used_by FROM invites i LEFT JOIN users u ON u.id = i.used_by ORDER BY i.id DESC LIMIT 50')]


async def login(username: str, password: str) -> str:
	'''
	Check credentials and open a session; returns the raw session token. The web sign-in uses password_user instead, to ask for a second factor first.

	:param username: Username
	:param password: Password
	'''

	return await session_create(await password_user(username, password))


async def password_user(username: str, password: str) -> int:
	'''
	Check credentials; returns the user id.

	:param username: Username
	:param password: Password
	'''

	if not isinstance(username or '', str) or not isinstance(password or '', str):
		raise ValueError('username and password must be text')

	async with kanban.connect() as db:
		row = (await db.execute('SELECT * FROM users WHERE username = ?', ((username or '').strip().lower(),))).fetchone()

	stored = row['password'] if row and row['password'] else DUMMY_HASH # accounts made through GitHub or Google may have no password

	if not await asyncio.to_thread(password_ok, password or '', stored) or stored == DUMMY_HASH: # hash even for unknown users so timing does not reveal them
		raise PermissionError('wrong username or password')

	return row['id']


def device_value(row) -> str:
	'''
	Return the trusted-device cookie value for a user row with username and password: keyed by the password hash, so only the server can make it and a new password forgets every device. Empty without a password.

	:param row: User row
	'''

	return hmac.new(row['password'].encode(), f'device:{row["username"]}'.encode(), hashlib.sha256).hexdigest() if row and row['password'] else ''


async def device_cookie(user_id: int) -> str:
	'''
	Return the trusted-device cookie value for a user who just signed in with their password.

	:param user_id: User id
	'''

	async with kanban.connect() as db:
		return device_value((await db.execute('SELECT username, password FROM users WHERE id = ?', (user_id,))).fetchone())


async def device_ok(username: str, value: str) -> bool:
	'''
	Say whether a browser's trusted-device cookie belongs to this username, so its owner can still sign in while strangers guessing have paused password sign-in.

	:param username: Username as typed, lowercased
	:param value: Cookie value
	'''

	async with kanban.connect() as db:
		expect = device_value((await db.execute('SELECT username, password FROM users WHERE username = ?', (username,))).fetchone())

	return bool(expect and value) and hmac.compare_digest(expect, str(value))


def need_admin(user: dict):
	'''
	Raise PermissionError unless the user is an admin.

	:param user: User dict
	'''

	if not user or not user['is_admin']:
		raise PermissionError('admin only')


async def notifications(user: dict) -> dict:
	'''
	Return the user's newest notifications and unread count.

	:param user: User dict
	'''

	async with kanban.connect() as db:
		lv     = await kanban.levels(db, user)
		where  = 'n.user_id = ?' + ('' if lv is None else f' AND (n.task_id IS NULL OR t.project_id IN ({kanban.marks(lv) or "NULL"}))') # drop ones about tasks they can no longer see
		params = [user['id']] + ([] if lv is None else sorted(lv))
		rows   = [dict(row) for row in await db.execute(f'SELECT n.*, t.title FROM notifications n LEFT JOIN tasks t ON t.id = n.task_id WHERE {where} ORDER BY n.id DESC LIMIT 100', params)]
		unread = (await db.execute(f'SELECT COUNT(*) FROM notifications n LEFT JOIN tasks t ON t.id = n.task_id WHERE {where} AND n.read = 0', params)).fetchone()[0]

	return {'notifications': rows, 'unread': unread}


async def notifications_read(user: dict, ids: list = None):
	'''
	Mark notifications read; all of them when ids is empty.

	:param user: User dict
	:param ids: Notification ids
	'''

	async with kanban.connect() as db:
		if ids:
			await db.executemany('UPDATE notifications SET read = 1 WHERE id = ? AND user_id = ?', [(int(i), user['id']) for i in ids])
		else:
			await db.execute('UPDATE notifications SET read = 1 WHERE user_id = ?', (user['id'],))


def password_hash(password: str) -> str:
	'''
	Hash a password with scrypt.

	:param password: Plain password
	'''

	salt = secrets.token_bytes(16)
	key  = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)

	return f'scrypt$16384$8$1${salt.hex()}${key.hex()}'


def password_ok(password: str, stored: str) -> bool:
	'''
	Check a password against a stored scrypt hash.

	:param password: Plain password
	:param stored: Stored hash from password_hash
	'''

	if len(password) > PASSWORD_MAX:
		return False

	_, n, r, p, salt, key = stored.split('$')
	test = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=len(key) // 2)

	return hmac.compare_digest(test.hex(), key)


async def session_create(user_id: int, method: str = 'password') -> str:
	'''
	Open a session; returns the raw token for the cookie.

	:param user_id: User id
	:param method: How it signed in: password, or a sign-in provider's name
	'''

	token = secrets.token_urlsafe(32)

	async with kanban.connect() as db:
		await db.execute('DELETE FROM sessions WHERE expires < ?', (kanban.now(),))
		await db.execute('INSERT INTO sessions (token, user_id, expires, method, created, seen) VALUES (?, ?, ?, ?, ?, ?)', (digest(token), user_id, expires(SESSION_DAYS), method, kanban.now(), kanban.now()))

	return token


async def session_method(token: str) -> str:
	'''
	Return how a session signed in: password or a provider's name.

	:param token: Raw session token
	'''

	async with kanban.connect() as db:
		row = (await db.execute('SELECT method FROM sessions WHERE token = ?', (digest(token or ''),))).fetchone()

	return row['method'] if row else ''


async def session_delete(token: str):
	'''
	End a session.

	:param token: Raw session token
	'''

	async with kanban.connect() as db:
		await db.execute('DELETE FROM sessions WHERE token = ?', (digest(token or ''),))


async def share_add(project_id: int, role: str, username: str = None, team: str = None) -> list:
	'''
	Share a project with a user or a team (manager or owner only, and a team only by its members or an admin); re-sharing changes the role.

	:param project_id: Project id
	:param role: viewer, editor or manager
	:param username: User to share with
	:param team: Team name to share with
	'''

	if role not in kanban.ROLES:
		raise ValueError('role must be viewer, editor or manager')

	async with kanban.connect() as db:
		await kanban.require(db, 'projects', project_id)
		await kanban.need(db, project_id, kanban.MANAGE)
		if username:
			row = (await db.execute('SELECT id FROM users WHERE username = ?', (username.strip().lower().lstrip('@'),))).fetchone()
			if not row:
				raise LookupError(f'no user named {username}')
			await db.execute('DELETE FROM shares WHERE project_id = ? AND user_id = ?', (project_id, row['id']))
			await db.execute('INSERT INTO shares (project_id, user_id, role) VALUES (?, ?, ?)', (project_id, row['id'], role))
		elif team:
			row   = (await db.execute('SELECT id FROM teams WHERE name = ?', (team.strip(),))).fetchone()
			actor = kanban.ACTOR.get()
			if not row:
				raise LookupError(f'no team named {team}')
			if actor and not actor['is_admin'] and not (await db.execute('SELECT 1 FROM team_members WHERE team_id = ? AND user_id = ?', (row['id'], actor['id']))).fetchone(): # sharing with a team lists its members to you and posts to its webhook
				raise PermissionError(f'you are not in {team}; only its members or an admin can share with it')
			await db.execute('DELETE FROM shares WHERE project_id = ? AND team_id = ?', (project_id, row['id']))
			await db.execute('INSERT INTO shares (project_id, team_id, role) VALUES (?, ?, ?)', (project_id, row['id'], role))
		else:
			raise ValueError('give a username or a team')

	return await shares(project_id)


async def share_remove(share_id: int) -> list:
	'''
	Remove a share (manager or owner of the project only).

	:param share_id: Share id
	'''

	async with kanban.connect() as db:
		row = await kanban.require(db, 'shares', share_id)
		await kanban.need(db, row['project_id'], kanban.MANAGE)
		await db.execute('DELETE FROM shares WHERE id = ?', (share_id,))

	return await shares(row['project_id'])


async def shares(project_id: int) -> list:
	'''
	List who a project is shared with, plus its owner and shares inherited from parents.

	:param project_id: Project id
	'''

	async with kanban.connect() as db:
		await kanban.require(db, 'projects', project_id)
		await kanban.need(db, project_id, kanban.VIEW)
		names = await kanban.paths(db)
		chain = []
		node  = project_id
		while node:
			chain.append(node)
			node = (await db.execute('SELECT parent_id FROM projects WHERE id = ?', (node,))).fetchone()['parent_id']
		out = []
		for pid in chain:
			owner = (await db.execute('SELECT u.username FROM projects p JOIN users u ON u.id = p.owner_id WHERE p.id = ? AND p.parent_id IS NULL', (pid,))).fetchone()
			if owner:
				out.append({'id': None, 'kind': 'owner', 'name': owner['username'], 'role': 'owner', 'project': names[pid], 'inherited': pid != project_id})
			for row in await db.execute('SELECT s.id, s.role, u.username, t.name AS team FROM shares s LEFT JOIN users u ON u.id = s.user_id LEFT JOIN teams t ON t.id = s.team_id WHERE s.project_id = ? ORDER BY s.id', (pid,)):
				out.append({'id': row['id'], 'kind': 'team' if row['team'] else 'user', 'name': row['team'] or row['username'], 'role': row['role'], 'project': names[pid], 'inherited': pid != project_id})

	return out


async def people(project_id: int) -> list:
	'''
	List the usernames that can see a project (its owner, or the admins when it has none, shared users and team members, here or on a parent), the most recently active in it or its sub-projects first.

	:param project_id: Project id
	'''

	async with kanban.connect() as db:
		await kanban.require(db, 'projects', project_id)
		await kanban.need(db, project_id, kanban.VIEW)
		chain = []
		node  = project_id
		while node:
			chain.append(node)
			node = (await db.execute('SELECT parent_id FROM projects WHERE id = ?', (node,))).fetchone()['parent_id']
		ids   = kanban.marks(chain)
		names = sorted(row['username'] for row in await db.execute(f'SELECT username FROM users WHERE id IN (SELECT owner_id FROM projects WHERE id IN ({ids}) AND parent_id IS NULL) OR id IN (SELECT user_id FROM shares WHERE project_id IN ({ids})) OR id IN (SELECT m.user_id FROM team_members m JOIN shares s ON s.team_id = m.team_id WHERE s.project_id IN ({ids})) OR (is_admin = 1 AND EXISTS (SELECT 1 FROM projects WHERE id = ? AND owner_id IS NULL))', chain * 3 + [chain[-1]])) # admins own ownerless top-level projects
		lv    = await kanban.levels(db)
		scope = [pid for pid in await kanban.subtree(db, project_id) if lv is None or lv.get(pid)]
		last  = {row['actor']: row['at'] for row in await db.execute(f'SELECT e.actor, MAX(e.at) AS at FROM task_events e JOIN tasks t ON t.id = e.task_id WHERE t.project_id IN ({kanban.marks(scope)}) GROUP BY e.actor', scope)}

	return sorted(names, key=lambda name: last.get(name, ''), reverse=True) # stable: people with no activity keep their alphabetical order at the end


async def setup(username: str, password: str, key: str) -> str:
	'''
	Create the first account as admin on a board with no users, and sign in; returns the raw session token.

	:param username: New username
	:param password: New password
	:param key: SETUP_KEY, from the setup link printed when kanopy starts
	'''

	if not secrets.compare_digest(str(key or ''), SETUP_KEY):
		raise PermissionError("open the setup link kanopy printed when it started (docker logs kanopy)")

	username = valid_username(username)
	valid_password(password)

	async with kanban.connect() as db:
		await db.execute('BEGIN IMMEDIATE') # the empty check and the insert happen under one write lock
		if (await db.execute('SELECT 1 FROM users')).fetchone():
			raise PermissionError('this board already has an admin')
		user_id = (await db.execute('INSERT INTO users (username, password, is_admin, created) VALUES (?, ?, 1, ?)', (username, await asyncio.to_thread(password_hash, password), kanban.now()))).lastrowid

	return await session_create(user_id)


async def setup_needed() -> bool:
	'''Say whether the board has no accounts yet.'''

	async with kanban.connect() as db:
		return not (await db.execute('SELECT 1 FROM users')).fetchone()


async def signup(token: str, username: str, password: str, identity: tuple = None) -> str:
	'''
	Create an account and sign in; returns the raw session token. Needs an invite unless the board allows open signup.

	:param token: Raw invite token, or empty for open signup
	:param username: New username
	:param password: New password (unused with identity)
	:param identity: (provider, subject, name) of a GitHub or Google account to sign in with instead of a password
	'''

	invite = await invite_check(token) if token else None

	if not invite and not await signup_open():
		raise PermissionError('this board is invite-only; ask an admin for an invite link')

	username = valid_username(username)

	if not identity:
		valid_password(password)

	async with kanban.connect() as db:
		if (await db.execute('SELECT 1 FROM users WHERE username = ?', (username,))).fetchone():
			raise ValueError('that username is taken')
		user_id = (await db.execute('INSERT INTO users (username, password, created) VALUES (?, ?, ?)', (username, '' if identity else await asyncio.to_thread(password_hash, password), kanban.now()))).lastrowid
		if identity:
			await db.execute('INSERT INTO identities (user_id, provider, subject, name, created) VALUES (?, ?, ?, ?, ?)', (user_id, *identity, kanban.now()))
		if invite and not (await db.execute('UPDATE invites SET used = ?, used_by = ? WHERE id = ? AND used IS NULL', (kanban.now(), user_id, invite['id']))).rowcount:
			raise LookupError('this invite link was just used')

	return await session_create(user_id, identity[0] if identity else 'password')


async def signup_open() -> bool:
	'''Say whether anyone may create an account without an invite (the admin's signup setting).'''

	return (await notify.settings())['signup'] == 'open'


async def team_create(user: dict, name: str) -> list:
	'''
	Create a team owned by the user.

	:param user: Creator
	:param name: Team name
	'''

	name = (name or '').strip()

	if not re.fullmatch(r'[\w .-]{2,40}', name):
		raise ValueError('team names are 2-40 letters, digits, spaces, dots, dashes or underscores')

	async with kanban.connect() as db:
		if (await db.execute('SELECT 1 FROM teams WHERE name = ?', (name,))).fetchone():
			raise ValueError('that team name is taken')
		team_id = (await db.execute('INSERT INTO teams (name, created) VALUES (?, ?)', (name, kanban.now()))).lastrowid
		await db.execute('INSERT INTO team_members VALUES (?, ?, 1)', (team_id, user['id']))

	return await teams(user)


async def team_delete(user: dict, team_id: int) -> list:
	'''
	Delete a team (team owner or admin).

	:param user: Acting user
	:param team_id: Team id
	'''

	async with kanban.connect() as db:
		await team_owner(db, user, team_id)
		await db.execute('DELETE FROM teams WHERE id = ?', (team_id,))

	return await teams(user)


async def team_member_add(user: dict, team_id: int, username: str) -> list:
	'''
	Add a user to a team by username (team owner or admin).

	:param user: Acting user
	:param team_id: Team id
	:param username: User to add
	'''

	async with kanban.connect() as db:
		await team_owner(db, user, team_id)
		row = (await db.execute('SELECT id FROM users WHERE username = ?', ((username or '').strip().lower().lstrip('@'),))).fetchone()
		if not row:
			raise LookupError(f'no user named {username}')
		await db.execute('INSERT OR IGNORE INTO team_members VALUES (?, ?, 0)', (team_id, row['id']))

	return await teams(user)


async def team_member_remove(user: dict, team_id: int, user_id: int) -> list:
	'''
	Remove a member (team owner or admin), or leave a team (anyone, themselves). The last owner cannot leave.

	:param user: Acting user
	:param team_id: Team id
	:param user_id: Member to remove
	'''

	async with kanban.connect() as db:
		if user_id != user['id']:
			await team_owner(db, user, team_id)
		member = (await db.execute('SELECT owner FROM team_members WHERE team_id = ? AND user_id = ?', (team_id, user_id))).fetchone()
		if not member:
			raise LookupError('not a member of that team')
		if member['owner'] and (await db.execute('SELECT COUNT(*) FROM team_members WHERE team_id = ? AND owner = 1', (team_id,))).fetchone()[0] == 1:
			raise ValueError('the last owner cannot leave; promote someone or delete the team')
		await db.execute('DELETE FROM team_members WHERE team_id = ? AND user_id = ?', (team_id, user_id))

	return await teams(user)


async def team_member_role(user: dict, team_id: int, user_id: int, owner: bool) -> list:
	'''
	Promote a member to team owner or demote them (team owner or admin).

	:param user: Acting user
	:param team_id: Team id
	:param user_id: Member
	:param owner: New owner flag
	'''

	async with kanban.connect() as db:
		await team_owner(db, user, team_id)
		if not owner and (await db.execute('SELECT COUNT(*) FROM team_members WHERE team_id = ? AND owner = 1 AND user_id != ?', (team_id, user_id))).fetchone()[0] == 0:
			raise ValueError('a team needs at least one owner')
		if not (await db.execute('UPDATE team_members SET owner = ? WHERE team_id = ? AND user_id = ?', (int(bool(owner)), team_id, user_id))).rowcount:
			raise LookupError('not a member of that team')

	return await teams(user)


async def team_owner(db, user: dict, team_id: int):
	'''
	Raise unless the user owns the team or is an admin.

	:param db: Open database connection
	:param user: Acting user
	:param team_id: Team id
	'''

	await kanban.require(db, 'teams', team_id)

	if not user['is_admin'] and not (await db.execute('SELECT 1 FROM team_members WHERE team_id = ? AND user_id = ? AND owner = 1', (team_id, user['id']))).fetchone():
		raise PermissionError('only a team owner can do that')


async def team_webhook(user: dict, team_id: int, url: str, fmt: str = '') -> list:
	'''
	Set or clear the URL that changes on the team's shared projects are posted to (team owner or admin).

	:param user: Acting user
	:param team_id: Team id
	:param url: https URL, or empty to turn it off
	:param fmt: Message format (notify.HOOK_FORMATS), '' to pick one from the URL
	'''

	url = (url or '').strip()
	fmt = fmt or ''

	if fmt not in notify.HOOK_FORMATS:
		raise ValueError('format must be one of: auto, ' + ', '.join(f for f in notify.HOOK_FORMATS if f))

	if url and (not re.fullmatch(r'https://\S+', url) or len(url) > 500):
		raise ValueError('the webhook must be an https:// URL under 500 characters')

	async with kanban.connect() as db:
		await team_owner(db, user, team_id)
		if url and not await notify.webhook_public(urllib.parse.urlsplit(url).hostname or ''):
			raise ValueError('the webhook must point at a public address, not loopback, LAN or tailnet')
		await db.execute("UPDATE teams SET webhook = ?, webhook_format = ?, webhook_error = '', webhook_failed = NULL WHERE id = ?", (url, fmt if url else '', team_id))

	return await teams(user)


async def teams(user: dict) -> list:
	'''
	Return the teams the user belongs to (admins see all) with their members and the projects shared with them.

	:param user: User dict
	'''

	async with kanban.connect() as db:
		query = 'SELECT * FROM teams ORDER BY name' if user['is_admin'] else 'SELECT t.* FROM teams t JOIN team_members m ON m.team_id = t.id WHERE m.user_id = ? ORDER BY t.name'
		rows  = (await db.execute(query, () if user['is_admin'] else (user['id'],))).fetchall()
		out   = []
		for team in rows:
			members = [dict(row) for row in await db.execute('SELECT u.id, u.username, m.owner FROM team_members m JOIN users u ON u.id = m.user_id WHERE m.team_id = ? ORDER BY m.owner DESC, u.username', (team['id'],))]
			mine    = any(m['id'] == user['id'] and m['owner'] for m in members)
			owner   = mine or bool(user['is_admin'])
			projects = [row[0] for row in await db.execute('SELECT project_id FROM shares WHERE team_id = ? ORDER BY project_id', (team['id'],))]
			out.append({'id': team['id'], 'name': team['name'], 'members': members, 'projects': projects, 'owner': owner, 'webhook': team['webhook'] if owner else '', 'webhook_format': team['webhook_format'] if owner else '', 'webhook_detected': notify.hook_format(team['webhook'], team['webhook_format']) if owner and team['webhook'] else '', 'webhook_error': team['webhook_error'] if owner else '', 'webhook_failed': team['webhook_failed'] if owner else None}) # the URL can hold a key, so only owners see it

	return out


async def token_create(user: dict, name: str, role: str = 'owner', projects: list = None, days: int = None) -> dict:
	'''
	Create an API token for agents; the raw token is only returned here. A token never gets more than its user's own role.

	:param user: Token owner
	:param name: Label like claude or hermes
	:param role: Highest role the token may use: viewer (read-only), editor, manager or owner (everything you can do)
	:param projects: Project ids the token is limited to, with everything under them; empty for all your projects
	:param days: Days until it stops working (30, 90 or 365), or None to keep it until revoked
	'''

	if days not in (None, 30, 90, 365):
		raise ValueError('a token expires after 30, 90 or 365 days, or never')

	name     = (name or '').strip()[:40] or 'token'
	token    = 'bk_' + secrets.token_urlsafe(32)
	projects = sorted({int(pid) for pid in projects or []})

	if role not in TOKEN_ROLES:
		raise ValueError('role must be viewer, editor, manager or owner')

	async with kanban.connect() as db:
		lv = await kanban.levels(db, user)
		for pid in projects:
			await kanban.require(db, 'projects', pid)
			if lv is not None and not lv.get(pid):
				raise PermissionError('you do not have access to that project')
		token_id = (await db.execute('INSERT INTO tokens (user_id, name, token, created, role, projects, expires) VALUES (?, ?, ?, ?, ?, ?, ?)', (user['id'], name, digest(token), kanban.now(), role, ','.join(map(str, projects)), expires(days) if days else None))).lastrowid

	return {'id': token_id, 'name': name, 'token': token, 'role': role, 'projects': projects}


async def token_delete(user: dict, token_id: int):
	'''
	Revoke one of the user's API tokens.

	:param user: Token owner
	:param token_id: Token id
	'''

	async with kanban.connect() as db:
		if not (await db.execute('DELETE FROM tokens WHERE id = ? AND user_id = ?', (token_id, user['id']))).rowcount:
			raise LookupError('token not found')


async def tokens(user: dict) -> list:
	'''
	List the user's API tokens (never the secrets).

	:param user: Token owner
	'''

	async with kanban.connect() as db:
		names = await kanban.paths(db)
		rows  = (await db.execute('SELECT id, name, created, used, role, projects, expires FROM tokens WHERE user_id = ? ORDER BY id', (user['id'],))).fetchall()

	return [dict(row, projects=[names.get(int(pid), 'a deleted project') for pid in row['projects'].split(',') if pid]) for row in rows]


async def user_by_session(token: str, agent: str = None) -> dict:
	'''
	Return the user for a session cookie, or None; notes when the session was last used (at most every few minutes) and the browser it was first used from.

	:param token: Raw session token
	:param agent: The request's User-Agent, for the sessions list
	'''

	if not token:
		return None

	async with kanban.connect() as db:
		row = (await db.execute(f'SELECT {", ".join("u." + c.strip() for c in PUBLIC.split(","))} FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = ? AND s.expires > ?', (digest(token), kanban.now()))).fetchone()
		if row and agent is not None:
			stale = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec='seconds')
			await db.execute("UPDATE sessions SET seen = ?, agent = CASE WHEN agent = '' THEN ? ELSE agent END WHERE token = ? AND (seen IS NULL OR seen < ? OR agent = '')", (kanban.now(), (agent or '?')[:200], digest(token), stale)) # '?' for no User-Agent, so an empty one is not rewritten every request

	return dict(row) if row else None


async def sessions(user: dict, current: str) -> list:
	'''
	List a user's signed-in sessions, newest use first; each id is a short hash of the stored hash, so it can name a session but never sign one in.

	:param user: User dict
	:param current: Raw token of the session asking, marked current
	'''

	async with kanban.connect() as db:
		rows = (await db.execute('SELECT token, method, created, seen, agent FROM sessions WHERE user_id = ? AND expires > ? ORDER BY seen DESC', (user['id'], kanban.now()))).fetchall()

	return [{'id': session_id(row['token']), 'method': row['method'], 'created': row['created'], 'seen': row['seen'], 'agent': row['agent'], 'current': row['token'] == digest(current or '')} for row in rows]


def session_id(stored: str) -> str:
	'''
	Return the public id of a stored session hash.

	:param stored: Hash kept in the sessions table
	'''

	return hashlib.sha256(stored.encode()).hexdigest()[:16]


async def sessions_end(user: dict, current: str, session: str = None) -> list:
	'''
	Sign out one of the user's sessions by id, or every one but the current; returns the sessions left.

	:param user: User dict
	:param current: Raw token of the session asking, which is kept
	:param session: Id from sessions(), or None for all the others
	'''

	async with kanban.connect() as db:
		for row in (await db.execute('SELECT token FROM sessions WHERE user_id = ? AND token != ?', (user['id'], digest(current or '')))).fetchall():
			if session is None or session_id(row['token']) == session:
				await db.execute('DELETE FROM sessions WHERE token = ?', (row['token'],))

	return await sessions(user, current)


async def user_by_token(token: str) -> dict:
	'''
	Return the user for an API token, or None; records when it was last used. The user dict carries read_only, and for a limited token its projects and role (see kanban.levels).

	:param token: Raw API token
	'''

	if not token:
		return None

	async with kanban.connect() as db:
		row = (await db.execute('SELECT id, user_id, role, projects, expires FROM tokens WHERE token = ?', (digest(token),))).fetchone()
		if not row or (row['expires'] and row['expires'] < kanban.now()):
			return None
		await db.execute('UPDATE tokens SET used = ? WHERE id = ?', (kanban.now(), row['id']))
		user = (await db.execute(f'SELECT {PUBLIC} FROM users WHERE id = ?', (row['user_id'],))).fetchone()

	if not user:
		return None

	user = dict(user, read_only=row['role'] == 'viewer')
	if row['role'] != 'owner' or row['projects']: # a limited token: its projects and role only, and never admin powers
		user.update(token_admin=bool(user['is_admin']), is_admin=0, token_level=TOKEN_ROLES[row['role']], token_projects={int(pid) for pid in row['projects'].split(',') if pid})

	return user


async def user_tree(db, user_id: int) -> set:
	'''
	Return the ids of every project in the trees a user owns at the top level, sub-projects others made in them included.

	:param db: Open database connection
	:param user_id: User id
	'''

	out = set()
	for row in (await db.execute('SELECT id FROM projects WHERE owner_id = ? AND parent_id IS NULL', (user_id,))).fetchall():
		out |= await kanban.subtree(db, row['id'])

	return out


async def user_footprint(user: dict, user_id: int) -> dict:
	'''
	Return what deleting a user would remove (admin only): their projects and tasks, how many of those projects are shared, and how many tags their personal labels put on other people's tasks.

	:param user: Admin
	:param user_id: User id
	'''

	need_admin(user)

	async with kanban.connect() as db:
		if not (await db.execute('SELECT 1 FROM users WHERE id = ?', (user_id,))).fetchone():
			raise LookupError('user not found')
		tree   = sorted(await user_tree(db, user_id))
		ids    = tree or [0] # IN () is not valid SQL
		marks  = kanban.marks(ids)
		tasks  = (await db.execute(f'SELECT COUNT(*) FROM tasks WHERE project_id IN ({marks})', ids)).fetchone()[0]
		shared = (await db.execute(f'SELECT COUNT(DISTINCT project_id) FROM shares WHERE project_id IN ({marks})', ids)).fetchone()[0]
		tags   = (await db.execute(f'SELECT COUNT(*) FROM task_labels JOIN labels ON labels.id = task_labels.label_id JOIN tasks ON tasks.id = task_labels.task_id WHERE labels.owner_id = ? AND tasks.project_id NOT IN ({marks})', [user_id] + ids)).fetchone()[0]

	return {'projects': len(tree), 'tasks': tasks, 'shared': shared, 'tags': tags}


async def user_delete(user: dict, user_id: int, keep_labels: bool = True):
	'''
	Delete a user (admin only) with the projects they own and every task in them. Sub-projects they own inside other people's trees pass to that tree's owner. Their personal labels pass to the admin (merged by name) when kept, so other people's tasks keep their tags.

	:param user: Admin
	:param user_id: User to delete
	:param keep_labels: Keep their personal labels as the admin's, else remove them everywhere
	'''

	need_admin(user)

	if user_id == user['id']:
		raise ValueError('you cannot delete yourself')

	async with kanban.connect() as db:
		if not (await db.execute('SELECT 1 FROM users WHERE id = ?', (user_id,))).fetchone():
			raise LookupError('user not found')
		tree = sorted(await user_tree(db, user_id))
		if tree:
			marks = kanban.marks(tree)
			await db.execute(f'DELETE FROM tasks WHERE project_id IN ({marks})', tree)
			await db.execute(f'DELETE FROM trash WHERE project_id IN ({marks})', tree)
			await db.execute(f'DELETE FROM projects WHERE id IN ({marks})', tree)
		for row in (await db.execute('SELECT id FROM projects WHERE owner_id = ?', (user_id,))).fetchall(): # their sub-projects in other people's trees
			await db.execute('UPDATE projects SET owner_id = ? WHERE id = ?', (await kanban.root_owner(db, row['id']), row['id']))
		if keep_labels:
			for row in (await db.execute('SELECT id, name FROM labels WHERE owner_id = ?', (user_id,))).fetchall():
				same = (await db.execute('SELECT id FROM labels WHERE name = ? AND owner_id = ?', (row['name'], user['id']))).fetchone()
				if same:
					await db.execute('INSERT INTO task_labels (task_id, label_id) SELECT task_id, ? FROM task_labels WHERE label_id = ? AND task_id NOT IN (SELECT task_id FROM task_labels WHERE label_id = ?)', (same['id'], row['id'], same['id']))
				else:
					await db.execute('UPDATE labels SET owner_id = ? WHERE id = ?', (user['id'], row['id']))
		await db.execute('DELETE FROM users WHERE id = ?', (user_id,))


async def user_reset(user: dict, user_id: int, password: str):
	'''
	Set another user's password (admin only), sign them out everywhere, revoke their API tokens and unlink their sign-in providers.

	:param user: Admin
	:param user_id: User id
	:param password: New password
	'''

	need_admin(user)
	valid_password(password)

	async with kanban.connect() as db:
		if not (await db.execute('UPDATE users SET password = ? WHERE id = ?', (await asyncio.to_thread(password_hash, password), user_id))).rowcount:
			raise LookupError('user not found')
		await db.execute('DELETE FROM sessions WHERE user_id = ?', (user_id,))
		await db.execute('DELETE FROM tokens WHERE user_id = ?', (user_id,)) # a reset means the account may be in the wrong hands
		await db.execute('DELETE FROM identities WHERE user_id = ?', (user_id,)) # so is any GitHub, Google or OIDC account linked to it


async def user_update(user: dict, data: dict, session: str = None) -> dict:
	'''
	Update the user's own profile: password (needs the current one, if they have one), their own ntfy server, token and topic, notification toggles. A new password signs out every other session.

	:param user: User dict
	:param data: Any of: password + current_password, ntfy_url, ntfy_token (blank keeps it), clear_ntfy_token, ntfy_topic, timezone, timezone_auto, notify_* flags, and the PROFILE fields
	:param session: Raw session token of the request, kept signed in after a password change
	'''

	if data.get('password') and not PASSWORDS:
		raise PermissionError('passwords are turned off on this board')

	async with kanban.connect() as db:
		if data.get('password'):
			row = (await db.execute('SELECT password FROM users WHERE id = ?', (user['id'],))).fetchone()
			if row['password'] and not await asyncio.to_thread(password_ok, data.get('current_password') or '', row['password']): # an account made through GitHub or Google sets its first password without one
				raise PermissionError('current password is wrong')
			valid_password(data['password'])
			await db.execute('UPDATE users SET password = ? WHERE id = ?', (await asyncio.to_thread(password_hash, data['password']), user['id']))
			await db.execute('DELETE FROM sessions WHERE user_id = ? AND token != ?', (user['id'], digest(session) if session else ''))
		if 'ntfy_url' in data: # their own ntfy server; blank means ntfy.sh
			server = (data['ntfy_url'] or '').strip().rstrip('/')
			if server and (not re.fullmatch(r'https?://\S+', server) or len(server) > 500):
				raise ValueError('the ntfy server must be an http:// or https:// address of at most 500 characters')
			if server and not user['is_admin'] and not await notify.webhook_public(urllib.parse.urlsplit(server).hostname or ''):
				raise ValueError('the ntfy server must be a public address; only an admin can use one on a private network')
			await db.execute('UPDATE users SET ntfy_url = ? WHERE id = ?', (server, user['id']))
		if len(data.get('ntfy_token') or '') > 200:
			raise ValueError('the ntfy access token is over 200 characters')
		if data.get('ntfy_token'): # blank keeps the stored one
			await db.execute('UPDATE users SET ntfy_token = ? WHERE id = ?', (data['ntfy_token'].strip(), user['id']))
		if data.get('clear_ntfy_token'):
			await db.execute("UPDATE users SET ntfy_token = '' WHERE id = ?", (user['id'],))
		if 'ntfy_topic' in data:
			topic = (data['ntfy_topic'] or '').strip()
			if topic and not re.fullmatch(r'[\w-]{1,64}', topic):
				raise ValueError('ntfy topics are letters, digits, dashes and underscores')
			await db.execute('UPDATE users SET ntfy_topic = ? WHERE id = ?', (topic, user['id']))
		for key in ('timezone', 'timezone_auto'): # the one they picked, and the one their browser reports
			if key in data:
				zone = (data[key] or '').strip()
				if zone:
					try:
						ZoneInfo(zone)
					except Exception:
						raise ValueError(f'unknown timezone {zone}') from None
				await db.execute(f'UPDATE users SET {key} = ? WHERE id = ?', (zone, user['id']))
		for key in PREFS:
			if key in data:
				await db.execute(f'UPDATE users SET {key} = ? WHERE id = ?', (int(bool(data[key])), user['id']))
		for key, value in profile_clean(data).items():
			await db.execute(f'UPDATE users SET {key} = ? WHERE id = ?', (value, user['id']))
		row = (await db.execute(f'SELECT {PUBLIC} FROM users WHERE id = ?', (user['id'],))).fetchone()

	return dict(row)


def pgp_fingerprint(key: str) -> str:
	'''
	Return the fingerprint of an ASCII-armored OpenPGP public key, or raise ValueError; a private key is refused.

	:param key: Armored key block
	'''

	if 'PRIVATE KEY BLOCK' in key:
		raise ValueError('that is a private key; paste the public one')

	body = re.search(r'-----BEGIN PGP PUBLIC KEY BLOCK-----\s*\n(?:[^\n]*:[^\n]*\n)*\s*([A-Za-z0-9+/=\s]+?)(?:\n=[A-Za-z0-9+/]{4})?\s*-----END PGP PUBLIC KEY BLOCK-----', key)

	try:
		data = base64.b64decode(re.sub(r'\s', '', body.group(1)), validate=True)
		head = data[0]
		if head & 0x40: # new packet format: tag in the low 6 bits, then a 1, 2 or 5 byte length
			tag, first = head & 0x3f, data[1]
			size, at = (first, 2) if first < 192 else ((first - 192 << 8) + data[2] + 192, 3) if first < 224 else (int.from_bytes(data[2:6], 'big'), 6)
		else: # old format: tag in bits 2-5, length type in the low 2
			tag, kind = (head >> 2) & 0x0f, head & 3
			width = (1, 2, 4)[kind]
			size, at = int.from_bytes(data[1:1 + width], 'big'), 1 + width
		packet = data[at:at + size]
	except Exception:
		raise ValueError('that does not look like an armored PGP public key') from None

	if tag == 5:
		raise ValueError('that is a private key; paste the public one')
	if tag != 6 or len(packet) != size or packet[0] not in (4, 5, 6):
		raise ValueError('that does not look like an armored PGP public key')

	digest_ = hashlib.sha1(b'\x99' + size.to_bytes(2, 'big') + packet) if packet[0] == 4 else hashlib.sha256((b'\x9a' if packet[0] == 5 else b'\x9b') + size.to_bytes(4, 'big') + packet)
	hexed   = digest_.hexdigest().upper()

	return ' '.join(hexed[i:i + 4] for i in range(0, len(hexed), 4))


def social_name(platform: str, value: str) -> str:
	'''
	Return the username to store from what someone typed: a profile URL, @name or the bare name all give the same result.

	:param platform: A SOCIALS platform
	:param value: Username, @username or profile URL
	'''

	value = re.sub(r'^(https?://)?(www\.)?', '', value.strip(), flags=re.I).split('?')[0].split('#')[0].rstrip('/')
	url   = {
		'github'  : r'github\.com/([^/]+)(?:/.*)?',
		'x'       : r'(?:x|twitter)\.com/([^/]+)(?:/.*)?',
		'bluesky' : r'bsky\.app/profile/([^/]+)(?:/.*)?',
		'nostr'   : r'(?:njump\.me|primal\.net/p|snort\.social/p|iris\.to)/([^/]+)',
		'gitea'   : r'([^/]+/[^/]+)(?:/.*)?',
		'mastodon': r'([^/]+)/@([^/@]+)(?:/.*)?'
	}.get(platform)
	hit   = re.fullmatch(url, value, flags=re.I) if url else None

	if hit and platform == 'mastodon': # server.example/@name becomes @name@server.example
		return f'@{hit.group(2)}@{hit.group(1)}'
	if hit:
		value = hit.group(1)
	if platform == 'nostr':
		value = re.sub(r'^nostr:', '', value)
	if platform == 'mastodon':
		return '@' + value.lstrip('@')

	return value.lstrip('@')


def profile_clean(data: dict) -> dict:
	'''
	Check and tidy the profile fields in a request, returning column -> stored text for those present.

	:param data: Any of: status_emoji, status_text, status_until (ISO time or blank), location, website, socials (list of {platform, value} with a SOCIALS platform and username), pgp_key
	'''

	out = {}

	for key in PROFILE:
		if key not in data:
			continue
		if key == 'socials':
			items = data[key] or []
			if not isinstance(items, list) or not all(isinstance(item, dict) for item in items) or len(items) > SOCIALS_MAX * 2:
				raise ValueError('socials must be a list of {platform, value}')
			kept = []
			for item in items:
				platform = str(item.get('platform', '')).lower()
				value    = str(item.get('value', '')).strip()
				if not value:
					continue
				if len(value) > 200:
					raise ValueError(f'the {platform[:20]} account is over 200 characters')
				if platform not in SOCIALS:
					raise ValueError(f'unknown platform {platform[:20]}')
				value = social_name(platform, value)
				if not re.fullmatch(SOCIALS[platform][0], value):
					raise ValueError(f'"{value[:60]}" is not {SOCIALS[platform][1]}')
				if len(value) > 100:
					raise ValueError(f'the {platform} username is over 100 characters')
				kept.append(f'{platform} {value}')
			if len(kept) > SOCIALS_MAX:
				raise ValueError(f'a profile holds at most {SOCIALS_MAX} accounts')
			out[key] = '\n'.join(kept)
			continue
		value = str(data[key] or '').strip()
		if len(value) > PROFILE_MAX.get(key, 40):
			raise ValueError(f'{key.replace("_", " ")} is over {PROFILE_MAX[key]} characters')
		if key == 'status_until' and value:
			try:
				value = datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc).isoformat(timespec='seconds')
			except ValueError:
				raise ValueError('status_until must be an ISO date and time') from None
		if key == 'website' and value:
			value = value if re.match(r'https?://', value) else 'https://' + value
			if not re.fullmatch(r'https?://[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?::\d{1,5})?(?:[/?#]\S*)?', value):
				raise ValueError('the website must be a web address like example.com')
		if key == 'pgp_key' and value:
			pgp_fingerprint(value)
		out[key] = value

	return out


def status_of(row) -> dict:
	'''
	Return a user's status as {emoji, text, until}, or None when it is empty or has run out.

	:param row: User row with the status columns
	'''

	if not (row['status_emoji'] or row['status_text']) or (row['status_until'] and row['status_until'] <= kanban.now()):
		return None

	return {'emoji': row['status_emoji'], 'text': row['status_text'], 'until': row['status_until'] or None}


async def profile(viewer: dict, username: str) -> dict:
	'''
	Return someone's profile as the viewer may see it: their own fields, then only the projects and teams the two share, their open tasks there and their last 20 changes there.

	:param viewer: Signed-in user
	:param username: Whose profile
	'''

	async with kanban.connect() as db:
		row = (await db.execute(f'SELECT id, username, is_admin, created, avatar_at, timezone, timezone_auto, {", ".join(PROFILE)} FROM users WHERE username = ?', ((username or '').lower(),))).fetchone()

	if not row or (row['id'] != viewer['id'] and row['id'] not in {u['id'] for u in await users_visible(viewer)}):
		raise LookupError('no such user')

	async with kanban.connect() as db:
		mine   = await kanban.levels(db)
		theirs = await kanban.levels(db, {'id': row['id'], 'is_admin': row['is_admin']})
		names  = await kanban.paths(db)
		shared = sorted((pid for pid in names if (mine is None or mine.get(pid)) and (theirs is None or theirs.get(pid))), key=lambda pid: names[pid].lower())
		tops   = [pid for pid in shared if not any(names[pid].startswith(names[other] + '/') for other in shared)] # a shared project already covers its sub-projects
		teams_ = [r['name'] for r in await db.execute('SELECT t.name FROM teams t WHERE t.id IN (SELECT team_id FROM team_members WHERE user_id = ?) AND t.id IN (SELECT team_id FROM team_members WHERE user_id = ?) ORDER BY t.name', (row['id'], viewer['id']))]
		events = await kanban.mask_moves(db, [dict(r) for r in await db.execute(f'SELECT e.id, e.task_id, t.title, e.at, e.actor, e.agent, e.field, e.old, e.new FROM task_events e JOIN tasks t ON t.id = e.task_id WHERE e.actor = ? AND t.project_id IN ({kanban.marks(shared or [0])}) ORDER BY e.id DESC LIMIT 20', (row['username'], *(shared or [0])))])

	key   = row['pgp_key']
	tasks = [t for t in await kanban.tasks(statuses=['todo', 'doing'], assignee=row['username']) if t['project_id'] in set(shared)]

	return {
		'id'         : row['id'],
		'username'   : row['username'],
		'created'    : row['created'],
		'avatar_at'  : row['avatar_at'],
		'status'     : status_of(row),
		'location'   : row['location'],
		'website'    : row['website'],
		'timezone'   : row['timezone'] or row['timezone_auto'],
		'socials'    : [dict(zip(('platform', 'value'), line.split(' ', 1))) for line in row['socials'].split('\n') if line],
		'pgp'        : {'fingerprint': pgp_fingerprint(key), 'key': key} if key else None,
		'projects'   : [{'id': pid, 'path': names[pid]} for pid in tops],
		'teams'      : teams_,
		'tasks'      : tasks,
		'activity'   : events
	}


async def password_set(user_id: int) -> bool:
	'''
	Say whether a user has a password (accounts made through GitHub or Google may not).

	:param user_id: User id
	'''

	async with kanban.connect() as db:
		return bool((await db.execute('SELECT password FROM users WHERE id = ?', (user_id,))).fetchone()['password'])


async def reauth(user: dict, password: str, session: str, minutes: int = 10):
	'''
	Raise PermissionError unless the user just proved it is them: their current password, or on an account without one, a sign-in within the last few minutes.

	:param user: User dict
	:param password: Password as typed
	:param session: Raw session token of the request
	:param minutes: How recent a sign-in counts on an account without a password
	'''

	async with kanban.connect() as db:
		row     = (await db.execute('SELECT password FROM users WHERE id = ?', (user['id'],))).fetchone()
		created = (await db.execute('SELECT created FROM sessions WHERE token = ? AND user_id = ?', (digest(session or ''), user['id']))).fetchone()

	if row['password']:
		if not await asyncio.to_thread(password_ok, password or '', row['password']):
			raise PermissionError('current password is wrong')
	elif not created or not created['created'] or datetime.fromisoformat(created['created']) < datetime.now(timezone.utc) - timedelta(minutes=minutes):
		raise PermissionError(f'sign out and sign in again, then do this within {minutes} minutes')


async def ntfy_token_set(user_id: int) -> bool:
	'''
	Say whether a user has stored their own ntfy access token (the token itself is never sent back).

	:param user_id: User id
	'''

	async with kanban.connect() as db:
		return bool((await db.execute('SELECT ntfy_token FROM users WHERE id = ?', (user_id,))).fetchone()['ntfy_token'])


async def users() -> list:
	'''Return every user's id, username, admin flag, created time, picture timestamp and current status.'''

	async with kanban.connect() as db:
		return [{**{k: row[k] for k in ('id', 'username', 'is_admin', 'created', 'avatar_at')}, 'status': status_of(row)} for row in await db.execute('SELECT id, username, is_admin, created, avatar_at, status_emoji, status_text, status_until FROM users ORDER BY username')]


async def users_visible(user: dict) -> list:
	'''
	Return the users someone may see in pickers: everyone for an admin, otherwise themselves and the people they share a project or a team with, so a stranger who signs up cannot list every account.

	:param user: User dict
	'''

	if user['is_admin']:
		return await users()

	seen = [p['id'] for p in await kanban.projects() if p['role']] or [0]
	mark = kanban.marks(seen)

	async with kanban.connect() as db:
		ids = {row[0] for row in await db.execute(f'''
			SELECT user_id FROM team_members WHERE team_id IN (SELECT team_id FROM team_members WHERE user_id = ?)
			UNION SELECT owner_id FROM projects WHERE id IN ({mark})
			UNION SELECT user_id FROM shares WHERE project_id IN ({mark})
			UNION SELECT tm.user_id FROM shares s JOIN team_members tm ON tm.team_id = s.team_id WHERE s.project_id IN ({mark})''', (user['id'], *seen, *seen, *seen))}

	return [u for u in await users() if u['id'] in ids or u['id'] == user['id']]


def valid_password(password: str):
	'''
	Require a password of 8 to PASSWORD_MAX characters.

	:param password: Password
	'''

	if not 8 <= len(password or '') <= PASSWORD_MAX:
		raise ValueError(f'passwords need 8 to {PASSWORD_MAX} characters')


def valid_username(username: str) -> str:
	'''
	Normalize and check a username.

	:param username: Username
	'''

	username = (username or '').strip().lower()

	if not USERNAME_RE.match(username):
		raise ValueError('usernames are 2-32 lowercase letters, digits, dashes or underscores')

	return username
