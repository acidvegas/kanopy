#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/kanban.py

import asyncio
import base64
import calendar
import contextvars
import json
import os
import random
import re
import sqlite3

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import database


DB       = Path(__file__).parent.parent / 'data' / 'kanban.db'
DATABASE = os.environ.get('KANOPY_DATABASE') or str(DB) # a postgresql:// URL, else the SQLite file
BACKUPS  = DB.parent / 'backups'
KEEP     = 3 # backups kept
MAX_FILE = 25 * 1024 * 1024 # bytes per attachment
SAFE_MIME = ('image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif', 'application/pdf', 'text/plain') # attachment types kept as-is; anything else (SVG, HTML...) is stored as application/octet-stream
INVERSE  = {'blocking': 'blocked', 'blocked': 'blocking', 'subtask': 'parenttask', 'parenttask': 'subtask', 'related': 'related', 'duplicates': 'duplicateof', 'duplicateof': 'duplicates', 'precedes': 'follows', 'follows': 'precedes'}
LABEL_RE = re.compile(r'^[a-z]+:[a-z0-9][a-z0-9._-]*$')
LABEL_MAX = 64 # characters in a label name
ADDED     = (('teams', 'webhook_format', "TEXT NOT NULL DEFAULT ''"), ('tasks', 'created_by', "TEXT NOT NULL DEFAULT ''"), ('tasks', 'created_agent', "TEXT NOT NULL DEFAULT ''"), ('notifications', 'comment_id', 'INTEGER')) + tuple(('users', column, "TEXT NOT NULL DEFAULT ''") for column in ('status_emoji', 'status_text', 'status_until', 'location', 'website', 'socials', 'pgp_key')) # columns added after 1.8.2, put on boards made before them
MAX_DEPTH = 16 # project levels from the top, so a runaway path cannot make every permission check slow
LIMITS   = {'project name': 64, 'task title': 200, 'description': 100_000, 'comment': 20_000, 'project description': 10_000, 'folder': 255, 'file name': 255} # most characters each may hold
STATUSES = ('todo', 'doing', 'done')
COLORS   = ('#a78bfa', '#f472b6', '#f87171', '#fb923c', '#fbbf24', '#4ade80', '#2dd4bf', '#22d3ee', '#60a5fa', '#94a3b8')
COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')
DAYS     = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
REPEATS  = {'day': 'daily', 'week': 'weekly', 'month': 'monthly', 'year': 'yearly'} # repeat unit -> word for every 1
CHECK_RE = re.compile(r'^\s*[-*] \[( |x|X)\]', re.M)
ROLES    = {'viewer': 1, 'editor': 2, 'manager': 3} # project share roles; 4 = owner
VIEW, EDIT, MANAGE, OWN = 1, 2, 3, 4
ACTOR    = contextvars.ContextVar('actor', default=None) # signed-in user dict for this request; None = system (full access)
AGENT    = contextvars.ContextVar('agent', default=None) # X-Agent name when the change comes through MCP
SESSION  = contextvars.ContextVar('session', default=None) # MCP session id, telling apart two sessions of the same agent
HISTORY  = 200 # events kept per task
VERSIONS = 10 # earlier descriptions kept per task, as the old value of its newest description events
TRASH_DAYS = 30 # days a deleted task can be restored
TYPES    = {'bug': '#f87171', 'ci': None, 'cleanup': None, 'decommission': None, 'dependency': None, 'deploy': None, 'design': None, 'docs': None, 'event': '#22d3ee', 'feature': None, 'goal': '#22d3ee', 'habit': '#22d3ee', 'hardware': None, 'idea': None, 'learning': '#22d3ee', 'migration': None, 'note': '#22d3ee', 'performance': None, 'purchase': '#22d3ee', 'question': '#22d3ee', 'release': None, 'repo': None, 'research': None, 'review': None, 'security': '#f87171', 'support': None, 'test': None} # global type: labels a fresh install starts with; red flags trouble, cyan is life and thoughts

SCHEMA = '''
CREATE TABLE IF NOT EXISTS users          (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password TEXT NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0, ntfy_topic TEXT NOT NULL DEFAULT '', notify_mention INTEGER NOT NULL DEFAULT 1, notify_assign INTEGER NOT NULL DEFAULT 1, notify_activity INTEGER NOT NULL DEFAULT 1, notify_due INTEGER NOT NULL DEFAULT 1, created TEXT NOT NULL, avatar BLOB, avatar_mime TEXT, avatar_at TEXT, ntfy_url TEXT NOT NULL DEFAULT '', ntfy_token TEXT NOT NULL DEFAULT '', notify_remind INTEGER NOT NULL DEFAULT 1, notify_digest INTEGER NOT NULL DEFAULT 1, notify_agent INTEGER NOT NULL DEFAULT 1, timezone TEXT NOT NULL DEFAULT '', timezone_auto TEXT NOT NULL DEFAULT '', totp_secret TEXT NOT NULL DEFAULT '', totp_pending TEXT NOT NULL DEFAULT '', totp_last INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS projects (
	id          INTEGER PRIMARY KEY,
	parent_id   INTEGER REFERENCES projects(id),
	title       TEXT    NOT NULL,
	description TEXT    NOT NULL DEFAULT '',
	archived    INTEGER NOT NULL DEFAULT 0,
	color       TEXT,
	position    REAL    NOT NULL DEFAULT 0,
	owner_id    INTEGER REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS tasks (
	id          INTEGER PRIMARY KEY,
	project_id  INTEGER NOT NULL REFERENCES projects(id),
	title       TEXT    NOT NULL,
	description TEXT    NOT NULL DEFAULT '',
	status      TEXT    NOT NULL DEFAULT 'todo',
	priority    INTEGER NOT NULL DEFAULT 0,
	due         TEXT,
	remind_at   TEXT,
	position    REAL    NOT NULL DEFAULT 0,
	created     TEXT    NOT NULL,
	updated     TEXT    NOT NULL,
	done_at     TEXT,
	archived    INTEGER NOT NULL DEFAULT 0,
	repeat      TEXT,
	claimed_by  TEXT,
	repeat_day  INTEGER -- day of month a monthly/yearly repeat aims for, so the 31st comes back after a short month
);
CREATE TABLE IF NOT EXISTS attachments    (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, name TEXT NOT NULL, mime TEXT NOT NULL, size INTEGER NOT NULL, data BLOB NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings       (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sent           (kind TEXT NOT NULL, key TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (kind, key));
CREATE TABLE IF NOT EXISTS labels         (id INTEGER PRIMARY KEY, name TEXT NOT NULL, color TEXT, owner_id INTEGER REFERENCES users(id) ON DELETE CASCADE); -- owner_id NULL = global, else that user's personal label
CREATE TABLE IF NOT EXISTS task_labels    (task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, label_id INTEGER NOT NULL REFERENCES labels(id) ON DELETE CASCADE, PRIMARY KEY (task_id, label_id));
CREATE TABLE IF NOT EXISTS comments       (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, author TEXT NOT NULL DEFAULT '', body TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS links          (task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, kind TEXT NOT NULL, other_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, PRIMARY KEY (task_id, kind, other_id));
CREATE TABLE IF NOT EXISTS sessions       (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires TEXT NOT NULL, method TEXT NOT NULL DEFAULT '', created TEXT, seen TEXT, agent TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS tokens         (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL, token TEXT NOT NULL UNIQUE, created TEXT NOT NULL, used TEXT, role TEXT NOT NULL DEFAULT 'owner', projects TEXT NOT NULL DEFAULT '', expires TEXT);
CREATE TABLE IF NOT EXISTS invites        (id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, created_by INTEGER REFERENCES users(id) ON DELETE SET NULL, created TEXT NOT NULL, expires TEXT NOT NULL, used_by INTEGER REFERENCES users(id) ON DELETE SET NULL, used TEXT);
CREATE TABLE IF NOT EXISTS teams          (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, created TEXT NOT NULL, webhook TEXT NOT NULL DEFAULT '', webhook_error TEXT NOT NULL DEFAULT '', webhook_failed TEXT, webhook_format TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS team_members   (team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, owner INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (team_id, user_id));
CREATE TABLE IF NOT EXISTS project_folders (project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, folder TEXT NOT NULL, PRIMARY KEY (project_id, user_id)); -- where each person has a project checked out, for their session briefings
CREATE TABLE IF NOT EXISTS shares         (id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, team_id INTEGER REFERENCES teams(id) ON DELETE CASCADE, role TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_assignees (task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, PRIMARY KEY (task_id, user_id));
CREATE TABLE IF NOT EXISTS task_events    (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, at TEXT NOT NULL, actor TEXT NOT NULL, agent TEXT, field TEXT NOT NULL, old TEXT, new TEXT);
CREATE TABLE IF NOT EXISTS notifications  (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE, kind TEXT NOT NULL, actor TEXT NOT NULL, text TEXT NOT NULL, created TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0, comment_id INTEGER);
CREATE TABLE IF NOT EXISTS trash          (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, project_id INTEGER NOT NULL, title TEXT NOT NULL, deleted TEXT NOT NULL, deleted_by TEXT NOT NULL, data TEXT NOT NULL); -- deleted tasks as JSON snapshots, purged after TRASH_DAYS
CREATE TABLE IF NOT EXISTS passkeys       (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL, credential_id TEXT NOT NULL UNIQUE, public_key BLOB NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL, used TEXT);
CREATE TABLE IF NOT EXISTS recovery_codes (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, code TEXT NOT NULL, used TEXT);
CREATE TABLE IF NOT EXISTS identities     (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, provider TEXT NOT NULL, subject TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, UNIQUE (provider, subject), UNIQUE (user_id, provider)); -- GitHub or Google accounts that sign in as a user
CREATE INDEX IF NOT EXISTS task_events_task ON task_events (task_id, id);
CREATE INDEX IF NOT EXISTS tasks_project ON tasks (project_id);
CREATE INDEX IF NOT EXISTS comments_task ON comments (task_id);
CREATE INDEX IF NOT EXISTS attachments_task ON attachments (task_id);
CREATE INDEX IF NOT EXISTS task_labels_label ON task_labels (label_id);
CREATE INDEX IF NOT EXISTS links_other ON links (other_id);
CREATE INDEX IF NOT EXISTS task_assignees_user ON task_assignees (user_id);
CREATE INDEX IF NOT EXISTS notifications_user ON notifications (user_id, id);
CREATE INDEX IF NOT EXISTS tasks_open ON tasks (archived, status, project_id);
'''


async def activity(project_id: int, before: int = 0, limit: int = 100) -> list:
	'''
	Return the newest task history events across a project and the sub-projects the user can see, with each event's id, task id and title.

	:param project_id: Project id
	:param before: Only events older than this event id (0 for the newest)
	:param limit: Events returned
	'''

	async with connect() as db:
		await require(db, 'projects', project_id)
		await need(db, project_id, VIEW)
		lv     = await levels(db)
		scope  = [pid for pid in await subtree(db, project_id) if lv is None or lv.get(pid)]
		return await mask_moves(db, [dict(r) for r in await db.execute(f'SELECT e.id, e.task_id, t.title, e.at, e.actor, e.agent, e.field, e.old, e.new FROM task_events e JOIN tasks t ON t.id = e.task_id WHERE t.project_id IN ({",".join("?" * len(scope))}) AND (? = 0 OR e.id < ?) ORDER BY e.id DESC LIMIT ?', (*scope, before, before, limit))])


async def apply_fields(db: sqlite3.Connection, task_id: int, data: dict, log: bool = True):
	'''
	Write any task fields present in data inside the caller's transaction.

	:param db: Open database connection
	:param task_id: Task id
	:param data: Any of: title, description, project_id, status, priority, due, remind_at, repeat, labels, assignees (usernames)
	:param log: Record changes in the task history (off while a task is being created)
	'''

	row  = await require(db, 'tasks', task_id)
	async def note(*args):
		if log:
			await record(db, task_id, *args)

	if 'title' in data:
		if not (data['title'] or '').strip():
			raise ValueError('title is required')
		await db.execute('UPDATE tasks SET title = ? WHERE id = ?', (cap(data['title'].strip(), 'task title'), task_id))
		if data['title'].strip() != row['title']:
			await note('title', row['title'], data['title'].strip())

	if 'description' in data:
		await db.execute('UPDATE tasks SET description = ? WHERE id = ?', (cap(data['description'] or '', 'description'), task_id))
		if (data['description'] or '') != row['description']:
			await note('description', row['description'])
			await db.execute("UPDATE task_events SET old = NULL WHERE task_id = ? AND field = 'description' AND old IS NOT NULL AND id NOT IN (SELECT id FROM task_events WHERE task_id = ? AND field = 'description' ORDER BY id DESC LIMIT ?)", (task_id, task_id, VERSIONS))

	if 'project_id' in data:
		await require(db, 'projects', data['project_id'])
		await need(db, data['project_id'], EDIT)
		await db.execute('UPDATE tasks SET project_id = ? WHERE id = ?', (data['project_id'], task_id))
		if int(data['project_id']) != row['project_id']:
			names = await paths(db)
			await note('project', names[row['project_id']], names[int(data['project_id'])])

	if 'assignees' in data:
		pid = data.get('project_id') or row['project_id']
		ids = []
		for name in {n.strip().lower().lstrip('@') for n in data['assignees'] or [] if n.strip()}:
			person = (await db.execute('SELECT id, username, is_admin FROM users WHERE username = ?', (name,))).fetchone()
			lv     = await levels(db, dict(person)) if person else {}
			if lv is not None and lv.get(pid, 0) < VIEW: # one message for both, so it never confirms that a username exists
				raise ValueError(f'{name} is not a user with access to this project; check the name, or share it with them first')
			ids.append(person['id'])
		before = set((await assignees_map(db, task_id)).get(task_id, []))
		after  = {n.strip().lower().lstrip('@') for n in data['assignees'] or [] if n.strip()}
		await db.execute('DELETE FROM task_assignees WHERE task_id = ?', (task_id,))
		await db.executemany('INSERT INTO task_assignees VALUES (?, ?)', [(task_id, uid) for uid in ids])
		for name in sorted(after - before):
			await note('assignee', None, name)
		for name in sorted(before - after):
			await note('assignee', name, None)

	if 'priority' in data:
		if int(data['priority'] or 0) not in range(6):
			raise ValueError('priority must be 0-5')
		await db.execute('UPDATE tasks SET priority = ? WHERE id = ?', (int(data['priority'] or 0), task_id))
		if int(data['priority'] or 0) != row['priority']:
			await note('priority', str(row['priority']), str(int(data['priority'] or 0)))

	for key, fmt, shape in (('due', '%Y-%m-%d', 'YYYY-MM-DD'), ('remind_at', '%Y-%m-%dT%H:%M', 'YYYY-MM-DDTHH:MM')):
		if key in data:
			value = None
			if data[key]:
				try:
					value = datetime.strptime(data[key], fmt).strftime(fmt) # stored zero-padded, so 2027-1-5 becomes 2027-01-05
				except (TypeError, ValueError):
					raise ValueError(f'{key} must look like {shape}') from None
			await db.execute(f'UPDATE tasks SET {key} = ? WHERE id = ?', (value, task_id))
			if value != row[key]:
				await note(key, row[key], value)
				if key == 'due' or not row['due']: # a changed date the repeat follows starts a fresh anchor; resending the same one keeps it
					await db.execute('UPDATE tasks SET repeat_day = NULL WHERE id = ?', (task_id,))

	if 'labels' in data:
		before = {r['name'] for r in await db.execute('SELECT l.name FROM labels l JOIN task_labels tl ON tl.label_id = l.id WHERE tl.task_id = ?', (task_id,))}
		await set_labels(db, task_id, data['labels'] or [])
		after  = {name.strip().lower() for name in data['labels'] or [] if name.strip()}
		for name in sorted(after - before):
			await note('label', None, name)
		for name in sorted(before - after):
			await note('label', name, None)

	if 'repeat' in data:
		spec = valid_repeat(data['repeat'])
		await db.execute('UPDATE tasks SET repeat = ?, repeat_day = NULL WHERE id = ?', (spec, task_id))
		if spec != row['repeat']:
			await note('repeat', row['repeat'], spec)

	if data.get('status') and data['status'] != row['status']:
		await set_status(db, task_id, data['status'], log)

	if data.get('claim') and row['claimed_by'] != claimant(): # taking over a task someone else is working on
		await db.execute('UPDATE tasks SET claimed_by = ? WHERE id = ?', (claimant(), task_id))
		await note('claim', row['claimed_by'], claimant())

	await touch(db, task_id)


async def archive_done(days: int) -> int:
	'''
	Archive tasks that have been done for more than the given number of days; returns how many.

	:param days: Days a task stays on the board after it is done
	'''

	cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec='seconds')

	async with connect() as db:
		return (await db.execute("UPDATE tasks SET archived = 1 WHERE status = 'done' AND archived = 0 AND done_at < ?", (cutoff,))).rowcount


async def assignees_map(db: sqlite3.Connection, task_id: int) -> dict:
	'''
	Return {task id: assignee usernames} for one task, the shape summary() takes.

	:param db: Open database connection
	:param task_id: Task id
	'''

	return {task_id: [row['username'] for row in await db.execute('SELECT u.username FROM task_assignees a JOIN users u ON u.id = a.user_id WHERE a.task_id = ? ORDER BY u.username', (task_id,))]}


async def attachment_add(task_id: int, name: str, mime: str, data: bytes) -> dict:
	'''
	Attach a file to a task.

	:param task_id: Task id
	:param name: File name
	:param mime: MIME type
	:param data: File contents
	'''

	name = cap(Path(name or '').name.strip() or 'file', 'file name')

	if len(data) > MAX_FILE:
		raise ValueError(f'{name} is over {MAX_FILE // 1024 // 1024} MB')

	async with connect() as db:
		await need_task(db, task_id, EDIT)
		await db.execute('INSERT INTO attachments (task_id, name, mime, size, data, created) VALUES (?, ?, ?, ?, ?, ?)', (task_id, name, mime if mime in SAFE_MIME else 'application/octet-stream', len(data), data, now()))
		await record(db, task_id, 'attachment', None, name)
		await touch(db, task_id)

	return await task(task_id)


async def attachment_delete(attachment_id: int) -> dict:
	'''
	Delete an attachment; returns its task.

	:param attachment_id: Attachment id
	'''

	async with connect() as db:
		row = await require(db, 'attachments', attachment_id)
		await need_task(db, row['task_id'], EDIT)
		await db.execute('DELETE FROM attachments WHERE id = ?', (attachment_id,))
		await record(db, row['task_id'], 'attachment', row['name'], None)
		await touch(db, row['task_id'])

	return await task(row['task_id'])


async def attachment_get(attachment_id: int) -> sqlite3.Row:
	'''
	Return an attachment row with its data.

	:param attachment_id: Attachment id
	'''

	async with connect() as db:
		row = await require(db, 'attachments', attachment_id)
		await need_task(db, row['task_id'], VIEW)
		return row


async def backup():
	'''Write today's backup of the database unless it exists, keeping only the newest KEEP backups.'''

	BACKUPS.mkdir(exist_ok=True)
	target = BACKUPS / f'kanban-{datetime.now().strftime("%Y-%m-%d")}.db'

	if database.is_postgres(DATABASE): # PostgreSQL is backed up with its own tools, like pg_dump
		return

	if not target.exists():
		part = target.with_suffix('.part')
		await asyncio.to_thread(copy_file, DATABASE, part) # a page-by-page copy of a big file would hold up every request on the event loop
		part.rename(target)

	for old in sorted(BACKUPS.glob('kanban-*.db'))[:-KEEP]:
		old.unlink()
	for side in BACKUPS.glob('kanban-*.db-*'): # -shm/-wal files left when a backup was opened; backups are never written to
		side.unlink()


def copy_file(source: str, dest: Path):
	'''
	Copy an SQLite database to a new file with SQLite's online backup. Blocking, so it runs in a worker thread.

	:param source: Database file
	:param dest: New file
	'''

	src, dst = sqlite3.connect(source), sqlite3.connect(dest)

	with dst:
		src.backup(dst)

	dst.close()
	src.close()


async def bulk(ids: list, data: dict) -> int:
	'''
	Apply one change to many tasks in a single transaction; returns how many changed.

	:param ids: Task ids
	:param data: One or more of: status, project_id, add_label, remove_label, delete (true)
	'''

	if not ids:
		raise ValueError('no tasks selected')

	ids = [int(task_id) for task_id in ids]

	async with connect() as db:
		lv    = await levels(db)
		found = await task_rows(db, ids)
		for row in found.values():
			allowed(lv, row['project_id'], EDIT)
		for task_id in ids:
			row = found[task_id]
			if data.get('delete'):
				await trash(db, task_id)
				continue
			fields = {key: data[key] for key in ('status', 'project_id') if data.get(key)}
			if data.get('add_label') or data.get('remove_label'):
				have = [r['name'] for r in await db.execute('SELECT l.name FROM labels l JOIN task_labels tl ON tl.label_id = l.id WHERE tl.task_id = ?', (row['id'],))]
				gone = (data.get('remove_label') or '').strip().lower()
				fields['labels'] = [l for l in have if l != gone] + ([valid_label(data['add_label'])] if data.get('add_label') else [])
			if fields:
				await apply_fields(db, task_id, fields)

	return len(ids)


def taken(row) -> str:
	'''
	Explain that a task is claimed by someone else and how to proceed.

	:param row: Task row or dict with id, claimed_by and updated
	'''

	return f'#{row["id"]} is already being worked on by {row["claimed_by"]} (last change {row["updated"][:16]}); pick another task, or ask the user before taking it over with take=true'


def claimant() -> str:
	'''Name whoever is acting right now for a task's claim: the agent with its user and session, else the user.'''

	actor = ACTOR.get()
	name  = AGENT.get()

	if name and actor:
		name += f' ({actor["username"]})'

	name = name or (actor['username'] if actor else 'system')

	return name + (f' #{SESSION.get()}' if SESSION.get() else '')


async def comment_add(task_id: int, author: str, body: str) -> dict:
	'''
	Add a comment to a task.

	:param task_id: Task id
	:param author: Comment author tag
	:param body: Markdown comment body
	'''

	cap(body, 'comment')

	if not body.strip():
		raise ValueError('comment is empty')

	async with connect() as db:
		await need_task(db, task_id, EDIT)
		await db.execute('INSERT INTO comments (task_id, author, body, created) VALUES (?, ?, ?, ?)', (task_id, author, body.strip(), now()))
		await record(db, task_id, 'comment')
		await touch(db, task_id)

	return await task(task_id)


def connect(target: str = None) -> database.Connection:
	'''
	Open the database (SQLite or PostgreSQL) with foreign keys enforced and rows readable by name.

	:param target: Database path or URL, default DATABASE
	'''

	return database.Connection(target or DATABASE)


async def export(project_id: int = None) -> dict:
	'''
	Return a project and everything under it, or everything the signed-in user can see, as plain data: projects, then tasks with their comments, links, attachment details and history.

	:param project_id: Project id, or None for everything visible
	'''

	if project_id:
		async with connect() as db:
			await require(db, 'projects', project_id)
			await need(db, project_id, VIEW)
			inside = await subtree(db, project_id)

	keys  = ('id', 'parent_id', 'path', 'title', 'description', 'color', 'folder', 'archived', 'position')
	shown = [{key: p[key] for key in keys} for p in await projects() if p['role'] and (not project_id or p['id'] in inside)] # role 0 parents are shown in the tree only, not shared

	if not shown:
		return {'projects': shown, 'tasks': []}

	async with connect() as db: # task() for each, but every side table read once for all of them
		lv    = await levels(db)
		names = await paths(db)
		rows  = (await db.execute(f'SELECT * FROM tasks WHERE project_id IN ({marks(shown)}) ORDER BY id', [p['id'] for p in shown])).fetchall()
		got   = [row['id'] for row in rows]
		by    = {key: {} for key in ('tags', 'people', 'attachments', 'links', 'comments', 'history')}

		async def each(key: str, sql: str, keep):
			for at in range(0, len(got), 900):
				part = got[at:at + 900]
				for r in await db.execute(sql.format(marks(part)), part):
					if (value := keep(r)) is not None:
						by[key].setdefault(r['task_id'], []).append(value)

		await each('tags',        'SELECT tl.task_id, l.name FROM labels l JOIN task_labels tl ON tl.label_id = l.id WHERE tl.task_id IN ({}) ORDER BY l.name', lambda r: r['name'])
		await each('people',      'SELECT a.task_id, u.username FROM task_assignees a JOIN users u ON u.id = a.user_id WHERE a.task_id IN ({}) ORDER BY u.username', lambda r: r['username'])
		await each('attachments', 'SELECT task_id, id, name, mime, size, created FROM attachments WHERE task_id IN ({}) ORDER BY id', lambda r: {k: r[k] for k in ('id', 'name', 'mime', 'size', 'created')})
		await each('links',       'SELECT k.task_id, k.kind, t.id, t.title, t.status, t.project_id FROM links k JOIN tasks t ON t.id = k.other_id WHERE k.task_id IN ({}) ORDER BY k.kind, t.id', lambda r: {k: r[k] for k in ('kind', 'id', 'title', 'status')} if lv is None or lv.get(r['project_id']) else None)
		await each('comments',    'SELECT task_id, id, author, body, created FROM comments WHERE task_id IN ({}) ORDER BY id', lambda r: {k: r[k] for k in ('id', 'author', 'body', 'created')})
		await each('history',     'SELECT task_id, id, at, actor, agent, field, old, new FROM task_events WHERE task_id IN ({}) ORDER BY id DESC', lambda r: {k: r[k] for k in ('id', 'at', 'actor', 'agent', 'field', 'old', 'new')})
		await mask_moves(db, [e for events in by['history'].values() for e in events], (lv, names))

	out = []
	for row in rows:
		tid  = row['id']
		data = summary(row, names, {tid: by['tags'].get(tid, [])}, {}, {tid: len(by['attachments'][tid])} if tid in by['attachments'] else {}, {tid: by['people'].get(tid, [])})
		data['description'] = row['description']
		data['created']     = row['created']
		data['attachments'] = by['attachments'].get(tid, [])
		data['links']       = by['links'].get(tid, [])
		data['comments']    = by['comments'].get(tid, [])
		data['history']     = by['history'].get(tid, [])
		out.append(data)

	return {'projects': shown, 'tasks': out}


async def export_stats() -> dict:
	'''Count what an export of everything the signed-in user can see holds.'''

	ids  = [p['id'] for p in await projects() if p['role']]
	seen = f'SELECT id FROM tasks WHERE project_id IN ({marks(ids)})'

	if not ids:
		return {'projects': 0, 'tasks': 0, 'done': 0, 'comments': 0, 'events': 0, 'attachments': 0}

	async with connect() as db:
		one = lambda sql: db.execute(sql, ids)
		tasks, done = (await one(f"SELECT COUNT(*), COALESCE(SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END), 0) FROM tasks WHERE project_id IN ({marks(ids)})")).fetchone()
		return {'projects': len(ids), 'tasks': tasks, 'done': done, 'comments': (await one(f'SELECT COUNT(*) FROM comments WHERE task_id IN ({seen})')).fetchone()[0], 'events': (await one(f'SELECT COUNT(*) FROM task_events WHERE task_id IN ({seen})')).fetchone()[0], 'attachments': (await one(f'SELECT COUNT(*) FROM attachments WHERE task_id IN ({seen})')).fetchone()[0]}


async def init(target: str = None):
	'''
	Create the database, and on a fresh one add an Inbox project and the default type: labels. Everything kanopy writes from here on is readable only by its own user,
	and an SQLite folder made by an older start is tightened to match: the database holds password hashes, two-factor secrets and tokens.

	:param target: Database path or URL, default DATABASE
	'''

	target = target or DATABASE
	os.umask(0o077)

	if not database.is_postgres(target):
		folder = Path(target).parent
		folder.mkdir(exist_ok=True)
		for path in (folder, *folder.rglob('*')):
			path.chmod(0o700 if path.is_dir() else 0o600)

	async with connect(target) as db:
		if not db.postgres:
			await db.execute('PRAGMA journal_mode = WAL')
		await db.executescript(database.schema(SCHEMA, db.postgres))
		fresh = set()
		for table, column, kind in ADDED:
			if column not in await database.columns(db, table):
				await db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {database.schema(kind, db.postgres)}')
				fresh.add(column)
		if 'created_by' in fresh: # tasks made before creators were stored take theirs from the first entry in their history, where it is still kept
			await db.execute("UPDATE tasks SET created_by = COALESCE((SELECT e.actor FROM task_events e WHERE e.task_id = tasks.id AND e.field = 'created' ORDER BY e.id LIMIT 1), ''), created_agent = COALESCE((SELECT e.agent FROM task_events e WHERE e.task_id = tasks.id AND e.field = 'created' ORDER BY e.id LIMIT 1), '')")
		if 'folder' in await database.columns(db, 'projects'): # before 1.8.9 a project had one folder for everyone; it becomes its owner's, or the admins' on a project with no owner
			admins = [row['id'] for row in await db.execute('SELECT id FROM users WHERE is_admin = 1')]
			for row in (await db.execute("SELECT id, folder FROM projects WHERE folder != ''")).fetchall():
				owner = await root_owner(db, row['id'])
				for user_id in [owner] if owner else admins:
					await db.execute('INSERT INTO project_folders (project_id, user_id, folder) VALUES (?, ?, ?) ON CONFLICT DO NOTHING', (row['id'], user_id, row['folder']))
			await db.execute('ALTER TABLE projects DROP COLUMN folder')
		for row in (await db.execute("SELECT id, project_id FROM tasks WHERE created_by = ''")).fetchall(): # tasks from before creators were kept, with nothing in their history either, fall under the project's owner
			owner = await root_owner(db, row['project_id']) or (await db.execute('SELECT MIN(id) FROM users WHERE is_admin = 1')).fetchone()[0]
			if owner:
				await db.execute('UPDATE tasks SET created_by = (SELECT username FROM users WHERE id = ?) WHERE id = ?', (owner, row['id']))
		real   = {row['username'] for row in await db.execute('SELECT username FROM users')}
		admins = [row['username'] for row in await db.execute('SELECT username FROM users WHERE is_admin = 1 ORDER BY id')]
		for row in (await db.execute("SELECT c.id, c.author, t.project_id, (SELECT e.actor FROM task_events e WHERE e.task_id = c.task_id AND e.field = 'comment' AND e.at = c.created AND e.agent = c.author LIMIT 1) AS actor, (SELECT 1 FROM task_events e WHERE e.task_id = c.task_id AND e.field = 'comment' AND e.at = c.created LIMIT 1) AS logged FROM comments c JOIN tasks t ON t.id = c.task_id WHERE c.author NOT LIKE '% (%'")).fetchall():
			if row['author'] in real or (row['logged'] and not row['actor']): # a person's own comment, or one by an account since deleted
				continue
			owner  = await root_owner(db, row['project_id']) # older versions let agents comment as just "claude": the person is the one whose token wrote it, or the project's owner
			person = row['actor'] if row['actor'] not in (None, '', 'system') else (await db.execute('SELECT username FROM users WHERE id = ?', (owner,))).fetchone()['username'] if owner else admins[0] if admins else None
			if person:
				await db.execute('UPDATE comments SET author = ? WHERE id = ?', (f'{row["author"]} ({person})', row['id']))
		await db.execute('CREATE UNIQUE INDEX IF NOT EXISTS labels_name ON labels (name, COALESCE(owner_id, 0))')
		if not (await db.execute('SELECT 1 FROM projects')).fetchone():
			await db.execute("INSERT INTO projects (title) VALUES ('Inbox')")
			await db.executemany('INSERT INTO labels (name, color) VALUES (?, ?)', [('type:' + t, c) for t, c in TYPES.items()])


def cap(text: str, what: str) -> str:
	'''
	Return text, or raise ValueError when it is longer than LIMITS allows.

	:param text: Text to check
	:param what: Its key in LIMITS, also named in the error
	'''

	if len(text) > LIMITS[what]:
		raise ValueError(f'{what} is over {LIMITS[what]:,} characters')

	return text


async def absorb(db: sqlite3.Connection, label_id: int, name: str):
	'''
	Fold every personal label with this name into a global label, so no personal label shadows it.

	:param db: Open database connection
	:param label_id: Global label id
	:param name: Its name
	'''

	ids = [r['id'] for r in await db.execute('SELECT id FROM labels WHERE name = ? AND owner_id IS NOT NULL', (name,))]

	for old in ids:
		await db.execute('INSERT OR IGNORE INTO task_labels SELECT task_id, ? FROM task_labels WHERE label_id = ?', (label_id, old))
		await db.execute('DELETE FROM labels WHERE id = ?', (old,))


async def label_create(name: str, color: str = None, glob: bool = False):
	'''
	Create a personal label, or a global one (admin only); without a color it takes its namespace's color.

	:param name: Label like host:pi
	:param color: #rrggbb or None
	:param glob: Make it global
	'''

	name = valid_label(name)

	if color and not COLOR_RE.match(color):
		raise ValueError('color must look like #rrggbb')

	if glob:
		need_admin()

	owner = None if glob else me()

	async with connect() as db:
		row = await label_find(db, name)
		if row and (row['owner_id'] is None or not glob):
			raise ValueError(f'label {name} already exists')
		cur = await db.execute('INSERT INTO labels (name, color, owner_id) VALUES (?, COALESCE(?, (SELECT color FROM labels WHERE name LIKE ? AND color IS NOT NULL AND (owner_id IS NULL OR owner_id IS ?) LIMIT 1)), ?)', (name, color or None, name.split(':')[0] + ':%', me(), owner))
		if glob:
			await absorb(db, cur.lastrowid, name)


async def label_delete(name: str):
	'''
	Delete a label and remove it from every task; global labels are admin only.

	:param name: Label name
	'''

	async with connect() as db:
		row = await label_owned(db, name)
		await db.execute('DELETE FROM labels WHERE id = ?', (row['id'],))


async def label_find(db: sqlite3.Connection, name: str) -> sqlite3.Row:
	'''
	Return the label with this name that the signed-in user can use: the global one, else their own.

	:param db: Open database connection
	:param name: Label name
	'''

	return (await db.execute('SELECT * FROM labels WHERE name = ? AND (owner_id IS NULL OR owner_id IS ?) ORDER BY owner_id IS NOT NULL LIMIT 1', (name.strip().lower(), me()))).fetchone()


async def label_owned(db: sqlite3.Connection, name: str) -> sqlite3.Row:
	'''
	Return a label the signed-in user may change: their own, or a global one if they are an admin.

	:param db: Open database connection
	:param name: Label name
	'''

	row = await label_find(db, name)

	if not row:
		raise LookupError(f'label {name} not found')

	if row['owner_id'] is None:
		need_admin()

	return row


async def label_update(name: str, new_name: str = None, color: str = None):
	'''
	Recolor and/or rename a label. Renaming onto an existing label merges them.

	:param name: Current label name
	:param new_name: New name, or an existing label to merge into
	:param color: #rrggbb, or an empty string to clear
	'''

	async with connect() as db:
		row = await label_owned(db, name)

		if color is not None:
			if color and not COLOR_RE.match(color):
				raise ValueError('color must look like #rrggbb')
			await db.execute('UPDATE labels SET color = ? WHERE id = ?', (color.lower() or None, row['id']))

		if new_name and valid_label(new_name) != row['name']:
			new_name = valid_label(new_name)
			if row['owner_id'] is None:
				target = (await db.execute('SELECT id FROM labels WHERE name = ? AND owner_id IS NULL', (new_name,))).fetchone()
			else:
				target = await label_find(db, new_name)
			if target:
				await db.execute('INSERT OR IGNORE INTO task_labels SELECT task_id, ? FROM task_labels WHERE label_id = ?', (target['id'], row['id']))
				await db.execute('DELETE FROM labels WHERE id = ?', (row['id'],))
			else:
				await db.execute('UPDATE labels SET name = ? WHERE id = ?', (new_name, row['id']))
			if row['owner_id'] is None:
				await absorb(db, target['id'] if target else row['id'], new_name)


async def labels() -> list:
	'''Return the global labels and the signed-in user's own, with color, scope and the number of tasks using each that the user can see.'''

	async with connect() as db:
		where, params = await visible_where(db, None, 't.project_id')
		out = {row['id']: {'name': row['name'], 'color': row['color'], 'global': row['owner_id'] is None, 'count': 0} for row in await db.execute('SELECT id, name, color, owner_id FROM labels WHERE owner_id IS NULL OR owner_id IS ? ORDER BY name', (me(),))}
		if where is not None:
			for label_id, count in await db.execute(('SELECT tl.label_id, COUNT(*) FROM task_labels tl JOIN tasks t ON t.id = tl.task_id WHERE ' + ' AND '.join(where) if where else 'SELECT label_id, COUNT(*) FROM task_labels') + ' GROUP BY 1', params):
				if label_id in out:
					out[label_id]['count'] = count

	return list(out.values())


async def link_add(task_id: int, kind: str, other_id: int) -> dict:
	'''
	Link two tasks, storing both directions.

	:param task_id: Task id
	:param kind: Relation kind from INVERSE
	:param other_id: The other task id
	'''

	if kind not in INVERSE:
		raise ValueError(f'kind must be one of: {", ".join(INVERSE)}')

	if task_id == other_id:
		raise ValueError('cannot link a task to itself')

	async with connect() as db:
		await need_task(db, task_id, EDIT)
		await need_task(db, other_id, EDIT) # the link and its history land on the other task too
		if (await db.execute('INSERT OR IGNORE INTO links VALUES (?, ?, ?)', (task_id, kind, other_id))).rowcount:
			await record(db, task_id, 'link', None, f'{kind}:{other_id}')
		if (await db.execute('INSERT OR IGNORE INTO links VALUES (?, ?, ?)', (other_id, INVERSE[kind], task_id))).rowcount:
			await record(db, other_id, 'link', None, f'{INVERSE[kind]}:{task_id}')
		await touch(db, task_id)

	return await task(task_id)


async def link_remove(task_id: int, kind: str, other_id: int) -> dict:
	'''
	Remove a link between two tasks in both directions.

	:param task_id: Task id
	:param kind: Relation kind
	:param other_id: The other task id
	'''

	async with connect() as db:
		await need_task(db, task_id, EDIT)
		await need_task(db, other_id, EDIT)
		if (await db.execute('DELETE FROM links WHERE task_id = ? AND kind = ? AND other_id = ?', (task_id, kind, other_id))).rowcount:
			await record(db, task_id, 'link', f'{kind}:{other_id}', None)
		if (await db.execute('DELETE FROM links WHERE task_id = ? AND kind = ? AND other_id = ?', (other_id, INVERSE.get(kind, kind), task_id))).rowcount:
			await record(db, other_id, 'link', f'{INVERSE.get(kind, kind)}:{task_id}', None)
		await touch(db, task_id)

	return await task(task_id)


async def levels(db: sqlite3.Connection, user: dict = None) -> dict:
	'''
	Return project id -> access level (1 viewer, 2 editor, 3 manager, 4 owner) for a user, or None when they can see everything (admin or system). Ownership and shares carry down to sub-projects.

	:param db: Open database connection
	:param user: User dict; defaults to the signed-in user
	'''

	user = user or ACTOR.get()

	if user is None: # the system itself; admins see only their own and shared projects, like everyone, so people's private boards stay private
		return None

	rows   = (await db.execute('SELECT id, parent_id, owner_id FROM projects')).fetchall()
	parent = {row['id']: row['parent_id'] for row in rows}
	board  = user['is_admin'] or user.get('token_admin') # admins own the board's ownerless projects (the first Inbox, ones made by the system), never other people's
	direct = {row['id']: OWN for row in rows if not row['parent_id'] and (row['owner_id'] == user['id'] or (board and row['owner_id'] is None))} # only a top-level project's owner owns its tree; whoever made a sub-project inside it does not # an admin's limited token starts from everything

	for row in await db.execute('SELECT project_id, role FROM shares WHERE user_id = ? OR team_id IN (SELECT team_id FROM team_members WHERE user_id = ?)', (user['id'], user['id'])):
		direct[row['project_id']] = max(direct.get(row['project_id'], 0), ROLES[row['role']])

	scope = user.get('token_projects') # a limited API token reaches only these projects and what is under them
	cap   = user.get('token_level', OWN)
	memo  = {None: (0, not scope)} # project id -> (best role on it or above, inside the token's scope), each worked out once from its parent's

	for pid in parent:
		chain, node = [], pid
		while node not in memo:
			chain.append(node)
			node = parent[node]
		level, inside = memo[node]
		for node in reversed(chain):
			level, inside = max(level, direct.get(node, 0)), inside or node in scope
			memo[node]    = (level, inside)

	return {pid: min(memo[pid][0], cap) for pid in parent if memo[pid][0] and memo[pid][1]}


def marks(values) -> str:
	'''
	Return "?, ?, ..." with one placeholder per value.

	:param values: Values to bind
	'''

	return ', '.join('?' * len(values))


async def mask_moves(db: sqlite3.Connection, events: list, known: tuple = None) -> list:
	'''
	Hide the paths of projects the signed-in user cannot see in "moved" history events, so a task's history never names someone's private project.

	:param db: Open database connection
	:param events: History event dicts with field, old and new
	:param known: (levels(), paths()) when the caller already read them
	'''

	lv, names = known or (await levels(db), None)

	if lv is None:
		return events

	names = names or await paths(db)
	seen  = {names[pid] for pid, level in lv.items() if level}

	for e in events:
		if e['field'] == 'project':
			e['old'], e['new'] = (value if value is None or value in seen else 'a private project' for value in (e['old'], e['new']))

	return events


def me() -> int:
	'''Return the signed-in user's id, or None for the system.'''

	user = ACTOR.get()

	return user['id'] if user else None


async def need(db: sqlite3.Connection, project_id: int, level: int):
	'''
	Raise PermissionError unless the signed-in user has at least this level on a project.

	:param db: Open database connection
	:param project_id: Project id
	:param level: VIEW, EDIT, MANAGE or OWN
	'''

	allowed(await levels(db), project_id, level)


def allowed(lv: dict, project_id: int, level: int):
	'''
	Raise PermissionError unless levels() already read give at least this level on a project; for checking many rows against one read.

	:param lv: Result of levels()
	:param project_id: Project id
	:param level: VIEW, EDIT, MANAGE or OWN
	'''

	if lv is not None and lv.get(project_id, 0) < level:
		raise PermissionError('you do not have access to that project' if not lv.get(project_id) else 'your role on this project does not allow that')


def need_admin():
	'''Raise PermissionError unless the signed-in user is an admin (or the system itself, with no user).'''

	user = ACTOR.get()

	if user is not None and not user['is_admin']:
		raise PermissionError('admin only')


def need_root():
	'''Raise PermissionError when a limited API token tries to make a top-level project, which would sit outside its projects.'''

	user = ACTOR.get()

	if user and 'token_level' in user:
		raise PermissionError('this API token is limited to certain projects and cannot make top-level ones')


async def need_task(db: sqlite3.Connection, task_id: int, level: int) -> sqlite3.Row:
	'''
	Return a task row after checking the signed-in user's level on its project.

	:param db: Open database connection
	:param task_id: Task id
	:param level: VIEW, EDIT, MANAGE or OWN
	'''

	row = await require(db, 'tasks', task_id)
	await need(db, row['project_id'], level)

	return row


async def next_position(db: sqlite3.Connection, parent_id: int) -> float:
	'''
	Return a position that puts a new project after its siblings.

	:param db: Open database connection
	:param parent_id: Parent project id, or None for top-level
	'''

	return (await db.execute('SELECT COALESCE(MAX(position), 0) + 1 FROM projects WHERE parent_id IS ?', (parent_id,))).fetchone()[0]


def now() -> str:
	'''Return the current UTC time as an ISO string.'''

	return datetime.now(timezone.utc).isoformat(timespec='seconds')


async def subtree(db: sqlite3.Connection, project_id: int) -> set:
	'''
	Return a project's id and the ids of every project under it, by parent links (two people's projects can share a path).

	:param db: Open database connection
	:param project_id: Project id
	'''

	kids = {}
	for row in await db.execute('SELECT id, parent_id FROM projects'):
		kids.setdefault(row['parent_id'], []).append(row['id'])

	out, todo = set(), [project_id]
	while todo:
		pid = todo.pop()
		out.add(pid)
		todo.extend(kids.get(pid, []))

	return out


async def root_owner(db: sqlite3.Connection, project_id: int):
	'''
	Return the owner id of a project's top-level ancestor, whose ownership carries down the whole tree.

	:param db: Open database connection
	:param project_id: Project id
	'''

	row = (await db.execute('SELECT parent_id, owner_id FROM projects WHERE id = ?', (project_id,))).fetchone()
	while row['parent_id']:
		row = (await db.execute('SELECT parent_id, owner_id FROM projects WHERE id = ?', (row['parent_id'],))).fetchone()

	return row['owner_id']


async def need_move(db: sqlite3.Connection, project_id: int, parent_id: int):
	'''
	Raise PermissionError when a move would put a project under a different owner's tree and the signed-in user does not own it, so a manager cannot take a project by moving it under their own.
	A move to the top level keeps the project with its tree's owner, so it never changes hands.

	:param db: Open database connection
	:param project_id: Project being moved
	:param parent_id: New parent project id, or None for top-level
	'''

	if parent_id and await root_owner(db, parent_id) != await root_owner(db, project_id):
		await need(db, project_id, OWN)


async def need_depth(db: sqlite3.Connection, parent_id: int, project_id: int):
	'''
	Raise ValueError when a project moved under a parent, with everything under it, would sit more than MAX_DEPTH levels deep.

	:param db: Open database connection
	:param parent_id: New parent project id, or None for top-level
	:param project_id: Project being moved
	'''

	parent = {row['id']: row['parent_id'] for row in await db.execute('SELECT id, parent_id FROM projects')}
	kids   = {}
	for pid, up in parent.items():
		kids.setdefault(up, []).append(pid)

	depth, node = 0, parent_id
	while node:
		depth, node = depth + 1, parent[node]

	todo = [(project_id, depth + 1)]
	while todo:
		pid, level = todo.pop()
		if level > MAX_DEPTH:
			raise ValueError(f'projects nest at most {MAX_DEPTH} levels deep')
		todo.extend((kid, level + 1) for kid in kids.get(pid, []))


async def top_project(db: sqlite3.Connection, title: str):
	'''
	Find the top-level project a name means for the signed-in user: their own first, then an ownerless one, then (for non-admins) one shared with them. Other people's private top-level projects never match, so everyone has their own names.

	:param db: Open database connection
	:param title: Top-level project name
	'''

	mine = me()
	lv   = await levels(db)
	rows = [row for row in await db.execute('SELECT id, owner_id FROM projects WHERE title = ? AND parent_id IS NULL', (title,)) if lv is None or lv.get(row['id'])]
	rank = lambda row: 0 if row['owner_id'] == mine else 1 if row['owner_id'] is None else 2
	rows = [row for row in rows if rank(row) < 2 or lv is not None] # an admin reaches others' projects by id, not by name

	return min(rows, key=rank) if rows else None


async def paths(db: sqlite3.Connection) -> dict:
	'''
	Return a mapping of project id to its full slash path.

	:param db: Open database connection
	'''

	rows = {row['id']: row for row in await db.execute('SELECT id, parent_id, title FROM projects')}
	out  = {}

	def path(pid: int) -> str:
		if pid not in out:
			row = rows[pid]
			out[pid] = (path(row['parent_id']) + '/' if row['parent_id'] else '') + row['title']
		return out[pid]

	for pid in rows:
		path(pid)

	return out


async def pick_color(db: sqlite3.Connection, parent_id: int) -> str:
	'''
	Pick a random color for a new sub-project, avoiding its parent's and siblings' colors when possible. Top-level projects get none.

	:param db: Open database connection
	:param parent_id: Parent project id, or None for a top-level project
	'''

	if not parent_id:
		return None

	used    = {row['color'] for row in await db.execute('SELECT color FROM projects WHERE parent_id = ? OR id = ?', (parent_id, parent_id))}
	choices = [color for color in COLORS if color not in used] or list(COLORS)

	return random.choice(choices)


async def project_delete(project_id: int):
	'''
	Delete a project that has no tasks and no sub-projects.

	:param project_id: Project id
	'''

	async with connect() as db:
		await require(db, 'projects', project_id)
		await need(db, project_id, OWN)
		if (await db.execute('SELECT 1 FROM tasks WHERE project_id = ?', (project_id,))).fetchone():
			raise ValueError('project still has tasks')
		if (await db.execute('SELECT 1 FROM projects WHERE parent_id = ?', (project_id,))).fetchone():
			raise ValueError('project still has sub-projects')
		await db.execute('DELETE FROM projects WHERE id = ?', (project_id,))


async def project_order(parent_id: int, ids: list):
	'''
	Put projects under one parent in the given order, moving any that came from elsewhere.

	:param parent_id: New parent project id, or None for top-level
	:param ids: Every child project id under that parent, top to bottom
	'''

	async with connect() as db:
		await db.execute('BEGIN IMMEDIATE') # the loop check and the move happen under one write lock
		if parent_id:
			await require(db, 'projects', parent_id)
			await need(db, parent_id, MANAGE)

		lv = await levels(db)
		for pos, pid in enumerate(ids):
			row = await require(db, 'projects', pid)
			if lv is not None and not lv.get(pid):
				raise LookupError(f'project {pid} not found') # the same as a missing one, so its title and existence stay private
			if lv is not None and lv.get(pid, 0) < MANAGE:
				if row['parent_id'] != parent_id:
					raise PermissionError(f'you cannot move {row["title"]}')
				continue
			ancestor = parent_id
			while ancestor:
				if ancestor == pid:
					raise ValueError('cannot move a project into itself')
				ancestor = (await db.execute('SELECT parent_id FROM projects WHERE id = ?', (ancestor,))).fetchone()['parent_id']
			owner = row['owner_id']
			if row['parent_id'] != parent_id:
				await need_move(db, pid, parent_id)
				await need_depth(db, parent_id, pid)
				if not parent_id:
					need_root()
					owner = await root_owner(db, pid) # a sub-project moved to the top stays with its tree's owner
			if row['parent_id'] != parent_id and (await db.execute('SELECT 1 FROM projects WHERE title = ? AND parent_id IS ? AND id != ?' + ('' if parent_id else ' AND owner_id IS ?'), (row['title'], parent_id, pid) + (() if parent_id else (owner,)))).fetchone(): # top-level names are unique per owner
				raise ValueError(f'a project named {row["title"]} already exists there')
			await db.execute('UPDATE projects SET parent_id = ?, position = ?, owner_id = ? WHERE id = ?', (parent_id, pos, owner, pid))


async def project_save(path: str, project_id: int = None, description: str = None, archived: bool = None, color: str = None, folder: str = None) -> dict:
	'''
	Create a project by path, or rename/move an existing one to a new path. Missing parents are created.

	:param path: Slash path like Code/AI/hermes
	:param project_id: Existing project to rename/move, or None to create
	:param description: New description
	:param archived: New archived state
	:param color: Sidebar color as #rrggbb, or an empty string to clear it
	:param folder: Where the signed-in user has the project checked out (~/code/...), or an empty string to clear it; each person has their own
	'''

	parts = [part.strip() for part in (path or '').split('/') if part.strip()]

	for part in parts:
		cap(part, 'project name')

	if len(parts) > MAX_DEPTH:
		raise ValueError(f'projects nest at most {MAX_DEPTH} levels deep')

	actor = ACTOR.get()
	owner = actor['id'] if actor else None

	async with connect() as db:
		await db.execute('BEGIN IMMEDIATE') # the loop check and the move happen under one write lock
		if project_id:
			await require(db, 'projects', project_id)
			await need(db, project_id, MANAGE if parts or description is not None or archived is not None or color is not None else VIEW) # anyone who can see a project can set their own folder for it

		if parts:
			parent = None
			for part in parts[:-1]:
				row = (await db.execute('SELECT id FROM projects WHERE title = ? AND parent_id = ?', (part, parent))).fetchone() if parent else await top_project(db, part)
				if not row:
					await need(db, parent, MANAGE) if parent else need_root()
				parent = row['id'] if row else (await db.execute('INSERT INTO projects (title, parent_id, color, position, owner_id) VALUES (?, ?, ?, ?, ?)', (part, parent, await pick_color(db, parent), await next_position(db, parent), owner))).lastrowid

			if parent:
				clash = (await db.execute('SELECT id FROM projects WHERE title = ? AND parent_id = ?', (parts[-1], parent))).fetchone()
			elif project_id: # renaming or moving to the top: the name must be free among its owner's projects
				owner_of = await root_owner(db, project_id) # a sub-project moved to the top stays with its tree's owner
				clash    = (await db.execute('SELECT id FROM projects WHERE title = ? AND parent_id IS NULL AND owner_id IS ? AND id != ?', (parts[-1], owner_of, project_id))).fetchone() # IS ? also works on PostgreSQL (IS NOT DISTINCT FROM)
			else:
				clash = await top_project(db, parts[-1])
			if clash and clash['id'] != project_id:
				raise ValueError('a project with that path already exists')

			if project_id:
				ancestor = parent
				while ancestor:
					if ancestor == project_id:
						raise ValueError('cannot move a project into itself')
					ancestor = (await db.execute('SELECT parent_id FROM projects WHERE id = ?', (ancestor,))).fetchone()['parent_id']
				if parent != (await db.execute('SELECT parent_id FROM projects WHERE id = ?', (project_id,))).fetchone()['parent_id']:
					await need(db, parent, MANAGE) if parent else need_root()
					await need_move(db, project_id, parent)
					await need_depth(db, parent, project_id)
				if parent:
					await db.execute('UPDATE projects SET title = ?, parent_id = ? WHERE id = ?', (parts[-1], parent, project_id))
				else:
					await db.execute('UPDATE projects SET title = ?, parent_id = NULL, owner_id = ? WHERE id = ?', (parts[-1], await root_owner(db, project_id), project_id))
			else:
				await need(db, parent, MANAGE) if parent else need_root()
				project_id = (await db.execute('INSERT INTO projects (title, parent_id, color, position, owner_id) VALUES (?, ?, ?, ?, ?)', (parts[-1], parent, await pick_color(db, parent), await next_position(db, parent), owner))).lastrowid
		elif not project_id:
			raise ValueError('path is required')

		if description is not None:
			await db.execute('UPDATE projects SET description = ? WHERE id = ?', (cap(description.strip(), 'project description'), project_id))

		if archived is not None:
			await db.execute('UPDATE projects SET archived = ? WHERE id = ?', (int(archived), project_id))

		if color is not None:
			if color and not COLOR_RE.match(color):
				raise ValueError('color must look like #rrggbb')
			await db.execute('UPDATE projects SET color = ? WHERE id = ?', (color.lower() or None, project_id))

		if folder is not None:
			folder = folder.strip().rstrip('/')
			if folder and folder[0] not in '~/':
				raise ValueError('folder must be an absolute path or start with ~')
			if not actor:
				raise ValueError('a folder belongs to a person; sign in to set one')
			if folder:
				await db.execute('INSERT INTO project_folders (project_id, user_id, folder) VALUES (?, ?, ?) ON CONFLICT (project_id, user_id) DO UPDATE SET folder = excluded.folder', (project_id, actor['id'], cap(folder, 'folder')))
			else:
				await db.execute('DELETE FROM project_folders WHERE project_id = ? AND user_id = ?', (project_id, actor['id']))

	return {'id': project_id}


async def projects() -> list:
	'''
	Return the projects the signed-in user can see with path, open (todo + doing) task count, role (1 viewer .. 4 owner; 0 = a parent shown only for the tree) and the user's own folder for it, in tree order (siblings by position, then title).
	'''

	async with connect() as db:
		names  = await paths(db)
		lv     = await levels(db)
		counts = dict((await db.execute("SELECT project_id, COUNT(*) FROM tasks WHERE status != 'done' AND archived = 0 GROUP BY project_id")).fetchall())
		actor  = ACTOR.get()
		mine   = dict((await db.execute('SELECT project_id, folder FROM project_folders WHERE user_id = ?', (actor['id'],))).fetchall()) if actor else {}
		rows   = [dict(row, path=names[row['id']], open=counts.get(row['id'], 0), role=OWN if lv is None else lv.get(row['id'], 0), folder=mine.get(row['id'], '')) for row in await db.execute('SELECT * FROM projects')] # folder: the signed-in user's own

	if lv is not None:
		parent = {row['id']: row['parent_id'] for row in rows}
		keep   = set()
		for pid in lv:
			while pid and pid not in keep:
				keep.add(pid)
				pid = parent[pid]
		rows = [row if row['role'] else dict(row, open=0, description='', folder='', owner_id=None) for row in rows if row['id'] in keep] # a parent shown only for the tree gives away nothing but its name

	kids = {}
	for row in rows:
		kids.setdefault(row['parent_id'], []).append(row)

	out = []
	def walk(parent):
		for row in sorted(kids.get(parent, []), key=lambda r: (r['position'], r['title'].lower())):
			out.append(row)
			walk(row['id'])
	walk(None)

	return out


async def record(db: sqlite3.Connection, task_id: int, field: str, old: str = None, new: str = None):
	'''
	Add an event to a task's history as the signed-in user (and MCP agent), keeping only the newest HISTORY events.

	:param db: Open database connection
	:param task_id: Task id
	:param field: What changed: created, restored, title, description, status, priority, due, remind_at, repeat, next (the repeat's new copy), project, label, assignee, link, attachment, comment
	:param old: Value before, or None
	:param new: Value after, or None
	'''

	actor = ACTOR.get()

	await db.execute('INSERT INTO task_events (task_id, at, actor, agent, field, old, new) VALUES (?, ?, ?, ?, ?, ?, ?)', (task_id, now(), actor['username'] if actor else 'system', AGENT.get(), field, old, new))
	await db.execute('DELETE FROM task_events WHERE task_id = ? AND id NOT IN (SELECT id FROM task_events WHERE task_id = ? ORDER BY id DESC LIMIT ?)', (task_id, task_id, HISTORY))


async def reorder(status: str, ids: list):
	'''
	Put tasks into a status column in the given order.

	:param status: Target status column
	:param ids: The visible task ids in that column, top to bottom; cards not listed (filtered out, other projects) and view-only cards already in the column keep their place
	'''

	if status not in STATUSES:
		raise ValueError(f'status must be one of: {", ".join(STATUSES)}')

	ids = [int(task_id) for task_id in ids]

	async with connect() as db:
		rows  = {}
		lv    = await levels(db)
		found = await task_rows(db, ids)
		for task_id in ids:
			row = found[task_id]
			allowed(lv, row['project_id'], VIEW)
			if row['status'] == status and lv is not None and lv.get(row['project_id'], 0) < EDIT:
				continue # a view-only card stays where it is
			allowed(lv, row['project_id'], EDIT)
			rows[task_id] = row
		column = [row['id'] for row in await db.execute('SELECT id FROM tasks WHERE status = ? AND archived = 0 ORDER BY position, id', (status,))]
		queue  = [task_id for task_id in ids if task_id in rows]
		order  = []
		last   = 0
		for task_id in column:
			if task_id in rows:
				order.append(queue.pop(0))
				last = len(order)
			else:
				order.append(task_id)
		order[last:last] = queue # cards new to this column go right after the last visible one

		for task_id, row in rows.items():
			if row['status'] != status:
				await set_status(db, task_id, status) # moves the card to the bottom, so positions are written after
				await touch(db, task_id)
		now_at = dict((await db.execute('SELECT id, position FROM tasks WHERE status = ? AND archived = 0', (status,))).fetchall())
		await db.executemany('UPDATE tasks SET position = ? WHERE id = ?', [(pos, task_id) for pos, task_id in enumerate(order) if now_at.get(task_id) != pos]) # only the cards that moved


async def repeat_dates(start: str, end: str) -> dict:
	'''
	Return task id -> upcoming dates (YYYY-MM-DD) between start and end for every open repeating task the user can see, projected from its due date (or reminder) and never before tomorrow.

	:param start: First day, YYYY-MM-DD
	:param end: Last day, YYYY-MM-DD
	'''

	try:
		start, end = date.fromisoformat(start), date.fromisoformat(end)
	except ValueError:
		raise ValueError('from and to must look like YYYY-MM-DD') from None

	if (end - start).days > 62:
		raise ValueError('ask for at most 62 days')

	today = datetime.now(ZoneInfo((await setting_values()).get('timezone') or 'UTC')).date()

	if abs((start - today).days) > 5 * 366 or abs((end - today).days) > 5 * 366:
		raise ValueError('ask for dates within 5 years of today')

	async with connect() as db:
		lv   = await levels(db)
		rows = [r for r in await db.execute("SELECT id, project_id, due, remind_at, repeat, repeat_day FROM tasks WHERE repeat IS NOT NULL AND status != 'done' AND archived = 0 AND COALESCE(due, remind_at) IS NOT NULL") if lv is None or lv.get(r['project_id'])]

	out = {}
	for r in rows:
		base = date.fromisoformat((r['due'] or r['remind_at'])[:10])
		day  = max(base, today, start - timedelta(days=1)) # an overdue task's next copy comes after today, and nothing before the window is needed
		while (day := repeat_next(r['repeat'], base, day, r['repeat_day'])) <= end:
			if day >= start:
				out.setdefault(r['id'], []).append(day.isoformat())

	return out


def repeat_next(spec: str, base: date, today: date, anchor: int = None) -> date:
	'''
	Return the next date of a repeat rule after base, never today or earlier.

	:param spec: Repeat rule from valid_repeat
	:param base: Date the finished occurrence was due
	:param today: Today's local date
	:param anchor: Day of month monthly/yearly repeats aim for (default base's day), clamped to short months
	'''

	if set(spec.split(',')) <= {d[:3] for d in DAYS}:
		day = max(base, today) + timedelta(days=1)
		while DAYS[day.weekday()][:3] not in spec.split(','):
			day += timedelta(days=1)
		return day

	unit = next(u for u, word in REPEATS.items() if spec == word or spec.endswith(f' {u}s'))
	n    = 1 if spec in REPEATS.values() else int(spec.split()[1])
	gone = (today - base).days // (n * (7 if unit == 'week' else 1)) if unit in ('day', 'week') else ((today.year - base.year) * 12 + today.month - base.month) // (n * (12 if unit == 'year' else 1))
	k    = max(1, gone) # jump close to today instead of counting every step from base

	while True:
		if unit in ('day', 'week'):
			day = base + timedelta(days=k * n * (7 if unit == 'week' else 1))
		else:
			months = base.month - 1 + k * n * (12 if unit == 'year' else 1)
			year   = base.year + months // 12
			day    = date(year, months % 12 + 1, min(anchor or base.day, calendar.monthrange(year, months % 12 + 1)[1])) # aims for the anchor day, so the 31st comes back after February
		if day > today:
			return day
		k += 1


async def repeat_spawn(db: sqlite3.Connection, task_id: int):
	'''
	When a repeating task is done, make its next occurrence: a todo copy with checklist unticked, the same labels and assignees, and due/reminder moved to the next date. The rule moves to the copy.

	:param db: Open database connection
	:param task_id: The task just marked done
	'''

	row = (await db.execute('SELECT * FROM tasks WHERE id = ?', (task_id,))).fetchone()

	if not row['repeat']:
		return

	today  = datetime.now(ZoneInfo((await setting_values()).get('timezone') or 'UTC')).date()
	base   = date.fromisoformat((row['due'] or row['remind_at'] or today.isoformat())[:10])
	anchor = row['repeat_day'] or base.day # kept across copies, so a shortened month does not stick
	shift  = repeat_next(row['repeat'], base, today, anchor) - base
	moved  = lambda value: (datetime.fromisoformat(value) + shift).isoformat()[:len(value)] if value else None
	stamp  = now()

	new_id = (await db.execute('INSERT INTO tasks (project_id, title, description, priority, due, remind_at, repeat, repeat_day, created, updated, created_by, created_agent) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', (row['project_id'], row['title'], re.sub(r'^(\s*[-*] )\[[xX]\]', r'\1[ ]', row['description'], flags=re.M), row['priority'], moved(row['due']), moved(row['remind_at']), row['repeat'], anchor, stamp, stamp, row['created_by'], row['created_agent']))).lastrowid # the next copy keeps who first made it
	await set_status(db, new_id, 'todo', False)
	await db.execute('INSERT INTO task_labels SELECT ?, label_id FROM task_labels WHERE task_id = ?', (new_id, task_id))
	await db.execute('INSERT INTO task_assignees SELECT ?, user_id FROM task_assignees WHERE task_id = ?', (new_id, task_id))
	await db.executemany('INSERT INTO links VALUES (?, ?, ?)', [(new_id, 'follows', task_id), (task_id, 'precedes', new_id)])
	await db.execute('UPDATE tasks SET repeat = NULL WHERE id = ?', (task_id,))
	await record(db, new_id, 'created', None, row['title'])
	await record(db, task_id, 'next', None, str(new_id))


async def require(db: sqlite3.Connection, table: str, row_id: int) -> sqlite3.Row:
	'''
	Return a row by id or raise LookupError.

	:param db: Open database connection
	:param table: Table name
	:param row_id: Row id
	'''

	row = (await db.execute(f'SELECT * FROM {table} WHERE id = ?', (row_id,))).fetchone()

	if not row:
		raise LookupError(f'{table[:-1]} {row_id} not found')

	return row


async def task_rows(db: sqlite3.Connection, ids: list) -> dict:
	'''
	Return task rows by id for many ids in a few queries, raising LookupError for any that is missing.

	:param db: Open database connection
	:param ids: Task ids
	'''

	ids   = [int(task_id) for task_id in ids]
	found = {}

	for at in range(0, len(ids), 900):
		part = ids[at:at + 900]
		found.update({row['id']: row for row in await db.execute(f'SELECT * FROM tasks WHERE id IN ({marks(part)})', part)})

	for task_id in ids:
		if task_id not in found:
			raise LookupError(f'task {task_id} not found')

	return found


async def search(query: str, project: int = None, statuses: list = None, label: str = None, priority: int = 0, due: str = '', fields: list = None, sort: str = 'updated', assignee: str = None, limit: int = None) -> list:
	'''
	Find tasks whose chosen fields contain every word of the query (case-insensitive), narrowed by filters. An empty query lists every task the filters allow.

	:param query: Search words
	:param project: Project id; its sub-projects are included
	:param statuses: Statuses to include, default all
	:param label: Label every result must have
	:param priority: Minimum priority
	:param due: overdue, today, week, any (has a due date), none (no due date), or empty for no filter
	:param fields: Any of title, description, comments; default all three
	:param sort: updated, created, priority, due or id
	:param assignee: Username every result must be assigned to
	:param limit: Return only the first this many, after sorting, as (results, total matches)
	'''

	words  = [w.lower() for w in query.split() if w.strip()]
	fields = [f for f in (fields or ('title', 'description', 'comments')) if f in ('title', 'description', 'comments')] or ['title', 'description', 'comments']

	if due not in ('', 'overdue', 'today', 'week', 'any', 'none'):
		raise ValueError('due must be overdue, today, week, any or none')

	if sort not in ('updated', 'created', 'priority', 'due', 'id'):
		raise ValueError('sort must be updated, created, priority, due or id')

	if not words and not (project or statuses or label or priority or due or assignee):
		return ([], 0) if limit else []

	local = datetime.now(ZoneInfo((await setting_values()).get('timezone') or 'UTC'))
	today = local.strftime('%Y-%m-%d')
	week  = (local + timedelta(days=7)).strftime('%Y-%m-%d')
	day   = "SUBSTR(COALESCE(due, ''), 1, 10)"

	async with connect() as db:
		names         = await paths(db)
		where, params = await visible_where(db, project, 't.project_id')
		if where is None:
			return ([], 0) if limit else []
		if statuses:
			where.append(f't.status IN ({marks(statuses)})')
			params += list(statuses)
		if label:
			where.append('EXISTS (SELECT 1 FROM task_labels tl JOIN labels l ON l.id = tl.label_id WHERE tl.task_id = t.id AND l.name = ?)')
			params.append(label)
		if assignee:
			where.append('EXISTS (SELECT 1 FROM task_assignees a JOIN users u ON u.id = a.user_id WHERE a.task_id = t.id AND u.username = ?)')
			params.append(assignee)
		if priority:
			where.append('t.priority >= ?')
			params.append(int(priority))
		if due:
			where.append({'overdue': f"{day} != '' AND {day} < ? AND t.status != 'done'", 'today': f'{day} = ?', 'week': f'{day} >= ? AND {day} <= ?', 'any': f"{day} != ''", 'none': f"{day} = ''"}[due])
			params += {'overdue': [today], 'today': [today], 'week': [today, week]}.get(due, [])
		for word in words:
			pattern = '%' + word.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
			fold    = '' if word.isascii() and not db.postgres else 'LOWER' # SQLite's LIKE already ignores case for A-Z, and skipping the Python LOWER makes it about 9x faster; PostgreSQL's LIKE does not
			parts   = [f"{fold}(t.{f}) LIKE ? ESCAPE '\\'" for f in ('title', 'description') if f in fields]
			if 'comments' in fields:
				parts.append(f"EXISTS (SELECT 1 FROM comments c WHERE c.task_id = t.id AND {fold}(c.body) LIKE ? ESCAPE '\\')")
			where.append('(' + ' OR '.join(parts) + ')')
			params += [pattern] * len(parts)
		cond  = (' WHERE ' + ' AND '.join(where)) if where else ''
		rows  = (await db.execute(f'SELECT t.id, t.project_id, t.title, t.description, t.status, t.priority, t.due, t.created, t.updated, t.archived FROM tasks t{cond}', params)).fetchall()
		if sort == 'priority':
			rows.sort(key=lambda r: -r['priority'])
		elif sort == 'due':
			rows.sort(key=lambda r: (not (r['due'] or '')[:10], (r['due'] or '')[:10]))
		elif sort == 'id':
			rows.sort(key=lambda r: r['id'], reverse=True)
		else:
			rows.sort(key=lambda r: r[sort], reverse=True)
			rows.sort(key=lambda r: r['status'] == 'done')
		total = len(rows)
		rows  = rows[:limit] if limit else rows # labels, people and snippets only for the results returned
		ids   = [r['id'] for r in rows]
		tags, people, notes = {}, {}, {}
		for chunk in range(0, len(ids), 900):
			part = ids[chunk:chunk + 900]
			for row in await db.execute(f'SELECT tl.task_id, l.name FROM task_labels tl JOIN labels l ON l.id = tl.label_id WHERE tl.task_id IN ({marks(part)}) ORDER BY l.name', part):
				tags.setdefault(row['task_id'], []).append(row['name'])
			for row in await db.execute(f'SELECT a.task_id, u.username FROM task_assignees a JOIN users u ON u.id = a.user_id WHERE a.task_id IN ({marks(part)}) ORDER BY u.username', part):
				people.setdefault(row['task_id'], []).append(row['username'])
			if words and 'comments' in fields:
				for row in await db.execute(f'SELECT task_id, body FROM comments WHERE task_id IN ({marks(part)}) ORDER BY id', part):
					notes.setdefault(row['task_id'], []).append(row['body'])

	out = []
	for row in rows:
		d     = (row['due'] or '')[:10]
		texts = [('title', row['title'])] * ('title' in fields) + [('description', row['description'])] * ('description' in fields) + [('comment', n) for n in notes.get(row['id'], [])]
		where, snippet = 'title', ''
		if words and not ('title' in fields and any(w in row['title'].lower() for w in words)):
			for kind, text in texts[1 if 'title' in fields else 0:]:
				hit = next((line.strip() for line in text.split('\n') if any(w in line.lower() for w in words)), None)
				if hit:
					where, snippet = kind, hit[:220]
					break
		out.append({'id': row['id'], 'title': row['title'], 'project': names[row['project_id']], 'project_id': row['project_id'], 'status': row['status'], 'priority': row['priority'], 'due': d or None, 'labels': tags.get(row['id'], []), 'assignees': people.get(row['id'], []), 'archived': row['archived'], 'where': where, 'snippet': snippet, 'created': row['created'], 'updated': row['updated']})

	return (out, total) if limit else out


async def set_labels(db: sqlite3.Connection, task_id: int, names: list):
	'''
	Replace a task's labels; names already on the task keep their label, others resolve to a global label, then the user's own, else a new personal one.

	:param db: Open database connection
	:param task_id: Task id
	:param names: Label names like host:pi
	'''

	names = sorted({name.strip().lower() for name in names if name.strip()})

	on   = (await db.execute('SELECT l.id, l.name FROM labels l JOIN task_labels tl ON tl.label_id = l.id WHERE tl.task_id = ?', (task_id,))).fetchall()
	have = {r['name'] for r in on if r['name'] in names} # a label already on the task stays, whoever owns it

	for name in names:
		if name not in have: # names made before a rule changed stay usable on the tasks that have them
			valid_label(name)

	for r in on:
		if r['name'] not in names:
			await db.execute('DELETE FROM task_labels WHERE task_id = ? AND label_id = ?', (task_id, r['id']))

	for name in names:
		if name in have:
			continue
		row = await label_find(db, name)
		if not row:
			await db.execute('INSERT INTO labels (name, color, owner_id) VALUES (?, (SELECT color FROM labels WHERE name LIKE ? AND color IS NOT NULL AND (owner_id IS NULL OR owner_id IS ?) LIMIT 1), ?)', (name, name.split(':')[0] + ':%', me(), me()))
			row = await label_find(db, name)
		await db.execute('INSERT INTO task_labels VALUES (?, ?)', (task_id, row['id']))


async def set_status(db: sqlite3.Connection, task_id: int, status: str, log: bool = True):
	'''
	Change a task's status, moving it to the bottom of the new column and tracking done_at.

	:param db: Open database connection
	:param task_id: Task id
	:param status: New status
	:param log: Record the change in the task history
	'''

	if status not in STATUSES:
		raise ValueError(f'status must be one of: {", ".join(STATUSES)}')

	old = (await db.execute('SELECT status FROM tasks WHERE id = ?', (task_id,))).fetchone()['status']
	if log and old != status:
		await record(db, task_id, 'status', old, status)

	bottom = (await db.execute('SELECT COALESCE(MAX(position), 0) + 1 FROM tasks WHERE status = ?', (status,))).fetchone()[0]
	await db.execute('UPDATE tasks SET status = ?, position = ?, done_at = ?, archived = 0, claimed_by = ? WHERE id = ?', (status, bottom, now() if status == 'done' else None, claimant() if status == 'doing' else None, task_id))

	if status == 'done' and old != 'done':
		await repeat_spawn(db, task_id)


async def setting_values() -> dict:
	'''Return every stored setting as a dict.'''

	async with connect() as db:
		return dict((await db.execute('SELECT key, value FROM settings')).fetchall())


async def settings_save(values: dict):
	'''
	Store settings; a value of None deletes the key.

	:param values: Setting key to string value
	'''

	async with connect() as db:
		for key, value in values.items():
			if value is None:
				await db.execute('DELETE FROM settings WHERE key = ?', (key,))
			else:
				await db.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value', (key, str(value)))


async def revision() -> int:
	'''Return the board's change counter, which every write bumps so open pages know to reload.'''

	async with connect() as db:
		row = (await db.execute("SELECT value FROM settings WHERE key = 'revision'")).fetchone()

	return int(row['value']) if row else 0


async def revision_bump() -> int:
	'''Count one change to the board; returns the new revision.'''

	async with connect() as db:
		row = (await db.execute("INSERT INTO settings (key, value) VALUES ('revision', '1') ON CONFLICT (key) DO UPDATE SET value = CAST(CAST(settings.value AS INTEGER) + 1 AS TEXT) RETURNING value")).fetchone()

	return int(row['value'])


def summary(row: sqlite3.Row, names: dict, tags: dict, notes: dict, files: dict, people: dict, talkers: dict = None) -> dict:
	'''
	Build the card-sized view of a task.

	:param row: Task row
	:param names: Project id to path mapping
	:param tags: Task id to label list mapping
	:param notes: Task id to comment count mapping
	:param files: Task id to attachment count mapping
	:param people: Task id to assignee usernames mapping
	:param talkers: Task id to commenter usernames, most recent first; with it the card lists everyone involved
	'''

	checks = CHECK_RE.findall(row['description'])
	data   = {key: row[key] for key in ('id', 'project_id', 'title', 'status', 'priority', 'due', 'remind_at', 'repeat', 'position', 'done_at', 'updated', 'archived', 'claimed_by')}

	data = dict(data, project=names[row['project_id']], labels=tags.get(row['id'], []), checks=[sum(c != ' ' for c in checks), len(checks)], comments=notes.get(row['id'], 0), files=files.get(row['id'], 0), assignees=people.get(row['id'], []), created_by=row['created_by'], created_agent=row['created_agent'])

	if talkers is not None: # who made it, who has it, then who commented, newest first: the first 10 people on the card
		data['people'] = list(dict.fromkeys(name for name in [row['created_by'], *data['assignees'], *talkers.get(row['id'], [])] if name and name != 'system'))[:10]

	return data


async def task(task_id: int) -> dict:
	'''
	Return a task with its description, labels, links and comments.

	:param task_id: Task id
	'''

	async with connect() as db:
		lv    = await levels(db)
		row   = await require(db, 'tasks', task_id)
		allowed(lv, row['project_id'], VIEW)
		names = await paths(db)
		tags  = [r['name'] for r in await db.execute('SELECT l.name FROM labels l JOIN task_labels tl ON tl.label_id = l.id WHERE tl.task_id = ? ORDER BY l.name', (task_id,))]
		files = dict((await db.execute('SELECT task_id, COUNT(*) FROM attachments WHERE task_id = ? GROUP BY task_id', (task_id,))).fetchall())
		data  = summary(row, names, {task_id: tags}, {}, files, await assignees_map(db, task_id))
		data['role']        = OWN if lv is None else lv.get(row['project_id'], 0)
		data['description'] = row['description']
		data['created']     = row['created']
		data['attachments'] = [dict(r) for r in await db.execute('SELECT id, name, mime, size, created FROM attachments WHERE task_id = ? ORDER BY id', (task_id,))]
		data['links']       = [{k: r[k] for k in ('kind', 'id', 'title', 'status')} for r in await db.execute('SELECT k.kind, t.id, t.title, t.status, t.project_id FROM links k JOIN tasks t ON t.id = k.other_id WHERE k.task_id = ? ORDER BY k.kind, t.id', (task_id,)) if lv is None or lv.get(r['project_id'])] # hide tasks the user cannot see
		data['comments']    = [dict(r) for r in await db.execute('SELECT id, author, body, created FROM comments WHERE task_id = ? ORDER BY id', (task_id,))]
		data['history']     = await mask_moves(db, [dict(r) for r in await db.execute('SELECT id, at, actor, agent, field, old, new FROM task_events WHERE task_id = ? ORDER BY id DESC', (task_id,))], (lv, names))

	return data


async def task_create(data: dict) -> dict:
	'''
	Create a task.

	:param data: Fields: project_id, title, and optionally description, status, priority, due, remind_at, labels
	'''

	title = (data.get('title') or '').strip()

	if not title:
		raise ValueError('title is required')

	cap(title, 'task title')

	async with connect() as db:
		await require(db, 'projects', data.get('project_id'))
		await need(db, data['project_id'], EDIT)
		stamp   = now()
		actor   = ACTOR.get()
		task_id = (await db.execute('INSERT INTO tasks (project_id, title, created, updated, created_by, created_agent) VALUES (?, ?, ?, ?, ?, ?)', (data['project_id'], title, stamp, stamp, actor['username'] if actor else 'system', AGENT.get() or ''))).lastrowid
		await apply_fields(db, task_id, {key: value for key, value in data.items() if key not in ('project_id', 'title', 'status')}, False)
		await set_status(db, task_id, data.get('status') or 'todo', False) # after the fields, so a task made done with a repeat rule spawns its next copy
		await record(db, task_id, 'created', None, title)

	return await task(task_id)


async def task_delete(task_id: int):
	'''
	Move a task to the trash with its comments, labels, links and attachments.

	:param task_id: Task id
	'''

	async with connect() as db:
		await need_task(db, task_id, EDIT)
		await trash(db, task_id)


async def task_update(task_id: int, data: dict, claiming: bool = False) -> dict:
	'''
	Update any task fields that are present in data.

	:param task_id: Task id
	:param data: Any of: title, description, project_id, status, priority, due, remind_at, labels, assignees
	:param claiming: Refuse when someone else already has the task in doing, checked under the write lock so two processes (the stdio MCP and the server) can never both claim it; claim=True in data takes it over
	'''

	async with connect() as db:
		if claiming:
			await db.execute('BEGIN IMMEDIATE')
		row = await need_task(db, task_id, EDIT)
		if claiming and row['status'] == 'doing' and row['claimed_by'] and row['claimed_by'] != claimant() and not data.get('claim'):
			raise ValueError(taken(row))
		await apply_fields(db, task_id, data)

	return await task(task_id)


async def done_count(project_id: int = None) -> int:
	'''
	Count the visible, unarchived done tasks, for all projects or one project subtree.

	:param project_id: Project id, or None for every visible project
	'''

	async with connect() as db:
		where, params = await visible_where(db, project_id)
		if where is None:
			return 0
		return (await db.execute('SELECT COUNT(*) FROM tasks WHERE ' + ' AND '.join(where + ["archived = 0", "status = 'done'"]), params)).fetchone()[0]

async def tasks(project_id: int = None, archived: bool = False, statuses: list = None, ids: list = None, labels: list = None, assignee: str = None, priority_min: int = 0, due_before: str = None, updated_since: str = None, scheduled: bool = False, brief: bool = False, done_limit: int = None) -> list:
	'''
	Return card summaries for the tasks the user can see, filtered in SQL.

	:param project_id: Project id, its sub-projects included; None for every project
	:param archived: Include archived tasks
	:param statuses: Only these statuses
	:param ids: Only these task ids
	:param labels: Must have every one of these labels
	:param assignee: Must be assigned to this username
	:param priority_min: Minimum priority
	:param due_before: Due before this YYYY-MM-DD
	:param updated_since: Changed at or after this ISO time
	:param scheduled: Only tasks with a due date, a reminder, or in doing (what notifications look at)
	:param brief: Return only id, project, title, status, priority and updated, for sorting or suggestions before loading whole cards
	:param done_limit: Keep every open task but only this many of the most recently finished
	'''

	async with connect() as db:
		names         = await paths(db)
		where, params = await visible_where(db, project_id)

		if where is None:
			return []
		if not archived:
			where.append('archived = 0')
		if statuses:
			where.append(f'status IN ({marks(statuses)})')
			params += list(statuses)
		if ids is not None:
			if not ids:
				return []
			where.append(f'id IN ({marks(ids)})')
			params += [int(i) for i in ids]
		if priority_min:
			where.append('priority >= ?')
			params.append(int(priority_min))
		if due_before:
			where.append('due IS NOT NULL AND SUBSTR(due, 1, 10) < ?')
			params.append(due_before)
		if updated_since:
			where.append('updated >= ?')
			params.append(updated_since)
		if scheduled:
			where.append("(due IS NOT NULL OR remind_at IS NOT NULL OR status = 'doing')")
		if done_limit is not None:
			base = ' AND '.join(where + ["status = 'done'"])
			where.append(f"(status != 'done' OR id IN (SELECT id FROM tasks WHERE {base} ORDER BY done_at DESC, id DESC LIMIT ?))")
			params += params + [int(done_limit)]
		for name in labels or []:
			where.append('EXISTS (SELECT 1 FROM task_labels tl JOIN labels l ON l.id = tl.label_id WHERE tl.task_id = tasks.id AND l.name = ?)')
			params.append(name)
		if assignee:
			where.append('EXISTS (SELECT 1 FROM task_assignees a JOIN users u ON u.id = a.user_id WHERE a.task_id = tasks.id AND u.username = ?)')
			params.append(assignee)

		cond  = (' WHERE ' + ' AND '.join(where)) if where else ''
		if brief:
			return [dict(r, project=names[r['project_id']]) for r in await db.execute(f'SELECT id, project_id, title, status, priority, updated FROM tasks{cond}', params)]
		rows   = (await db.execute(f'SELECT * FROM tasks{cond} ORDER BY position, id', params)).fetchall()
		got    = [row['id'] for row in rows]
		chunks = [(f' AND {{}} IN ({marks(part)})', part) for part in (got[at:at + 900] for at in range(0, len(got), 900))] if where else [('', [])] # the ids already read, so the filter runs once; no filter at all reads the side tables whole
		tags, notes, files, people, talkers = {}, {}, {}, {}, {}
		for chose, part in chunks:
			for row in await db.execute('SELECT task_id, author FROM comments WHERE 1 = 1' + chose.format('task_id') + ' ORDER BY id DESC', part):
				talkers.setdefault(row['task_id'], []).append(re.sub(r'^.+ \((.+)\)$', r'\1', row['author'])) # an agent comments as "claude (ann)": the person is ann
			for row in await db.execute('SELECT tl.task_id, l.name FROM task_labels tl JOIN labels l ON l.id = tl.label_id WHERE 1 = 1' + chose.format('tl.task_id') + ' ORDER BY l.name', part):
				tags.setdefault(row['task_id'], []).append(row['name'])
			notes.update((await db.execute('SELECT task_id, COUNT(*) FROM comments WHERE 1 = 1' + chose.format('task_id') + ' GROUP BY task_id', part)).fetchall())
			files.update((await db.execute('SELECT task_id, COUNT(*) FROM attachments WHERE 1 = 1' + chose.format('task_id') + ' GROUP BY task_id', part)).fetchall())
			for row in await db.execute('SELECT a.task_id, u.username FROM task_assignees a JOIN users u ON u.id = a.user_id WHERE 1 = 1' + chose.format('a.task_id') + ' ORDER BY u.username', part):
				people.setdefault(row['task_id'], []).append(row['username'])

		seen = {} # project id -> user ids who can see it: its owner (the admins when it has none), shared users and team members, here or on a parent
		tree = {row['id']: row for row in await db.execute('SELECT id, parent_id, owner_id FROM projects')}
		admins = {row['id'] for row in await db.execute('SELECT id FROM users WHERE is_admin = 1')}
		share = {}
		for row in await db.execute('SELECT s.project_id, s.user_id, m.user_id AS member FROM shares s LEFT JOIN team_members m ON m.team_id = s.team_id'):
			share.setdefault(row['project_id'], set()).add(row['user_id'] or row['member'])
		for pid in {row['project_id'] for row in rows}:
			node, who = pid, set()
			while node:
				who |= share.get(node, set())
				if not tree[node]['parent_id']:
					who |= {tree[node]['owner_id']} if tree[node]['owner_id'] else admins
				node = tree[node]['parent_id']
			seen[pid] = len(who - {None})

	return [dict(card, people=[]) if seen.get(card['project_id'], 0) < 2 else card for card in (summary(row, names, tags, notes, files, people, talkers) for row in rows)] # faces only where more than one person can see the project


async def touch(db: sqlite3.Connection, task_id: int):
	'''
	Bump a task's updated time.

	:param db: Open database connection
	:param task_id: Task id
	'''

	await db.execute('UPDATE tasks SET updated = ? WHERE id = ?', (now(), task_id))


async def trash(db: sqlite3.Connection, task_id: int):
	'''
	Snapshot a task and everything attached to it into the trash, then delete it, inside the caller's transaction.

	:param db: Open database connection
	:param task_id: Task id
	'''

	row   = await require(db, 'tasks', task_id)
	actor = ACTOR.get()
	rows  = lambda sql: db.execute(sql, (task_id,))
	data  = {
		'task'        : dict(row),
		'labels'      : [r['name'] for r in await db.execute('SELECT l.name FROM labels l JOIN task_labels tl ON tl.label_id = l.id WHERE tl.task_id = ?', (task_id,))],
		'assignees'   : (await assignees_map(db, task_id)).get(task_id, []),
		'comments'    : [dict(r) for r in await rows('SELECT author, body, created FROM comments WHERE task_id = ? ORDER BY id')],
		'attachments' : [dict(r, data=base64.b64encode(r['data']).decode()) for r in await rows('SELECT name, mime, size, data, created FROM attachments WHERE task_id = ? ORDER BY id')],
		'links'       : [dict(r) for r in await rows('SELECT l.kind, l.other_id, t.created AS other_created FROM links l JOIN tasks t ON t.id = l.other_id WHERE l.task_id = ?')], # created tells the original apart from a later task that reused its id
		'events'      : [dict(r) for r in await rows('SELECT at, actor, agent, field, old, new FROM task_events WHERE task_id = ? ORDER BY id')]
	}

	await db.execute('INSERT INTO trash (task_id, project_id, title, deleted, deleted_by, data) VALUES (?, ?, ?, ?, ?, ?)', (task_id, row['project_id'], row['title'], now(), (actor['username'] if actor else 'system') + (f' ({AGENT.get()})' if AGENT.get() else ''), json.dumps(data)))
	await db.execute('DELETE FROM tasks WHERE id = ?', (task_id,))


async def trash_list() -> list:
	'''Return the trashed tasks the signed-in user could restore (editor or better on their project), newest first.'''

	async with connect() as db:
		lv    = await levels(db)
		names = await paths(db)
		rows  = (await db.execute('SELECT id, task_id, project_id, title, deleted, deleted_by FROM trash ORDER BY id DESC')).fetchall()

	return [dict(r, project=names.get(r['project_id'], 'a deleted project')) for r in rows if lv is None or lv.get(r['project_id'], 0) >= EDIT]


async def trash_purge(days: int = TRASH_DAYS) -> int:
	'''
	Permanently delete trash older than the given number of days; returns how many.

	:param days: Days a deleted task stays restorable
	'''

	cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec='seconds')

	async with connect() as db:
		return (await db.execute('DELETE FROM trash WHERE deleted < ?', (cutoff,))).rowcount


async def trash_restore(trash_id: int) -> dict:
	'''
	Bring a trashed task back into its project, under its old id when that is still free. Links come back only to the same tasks, if they still exist.

	:param trash_id: Trash entry id
	'''

	async with connect() as db:
		entry = await require(db, 'trash', trash_id)
		if not (await db.execute('SELECT 1 FROM projects WHERE id = ?', (entry['project_id'],))).fetchone():
			raise LookupError('its project was deleted')
		await need(db, entry['project_id'], EDIT)
		data = json.loads(entry['data'])
		cols = set(await database.columns(db, 'tasks'))
		row  = {k: v for k, v in data['task'].items() if k in cols and not (k == 'id' and (await db.execute('SELECT 1 FROM tasks WHERE id = ?', (v,))).fetchone())}
		new  = (await db.execute(f'INSERT INTO tasks ({", ".join(row)}) VALUES ({", ".join("?" * len(row))})', tuple(row.values()))).lastrowid
		await set_labels(db, new, data['labels'])
		await db.executemany('INSERT INTO task_assignees SELECT ?, id FROM users WHERE username = ?', [(new, name) for name in data['assignees']])
		await db.executemany('INSERT INTO comments (task_id, author, body, created) VALUES (?, ?, ?, ?)', [(new, c['author'], c['body'], c['created']) for c in data['comments']])
		await db.executemany('INSERT INTO attachments (task_id, name, mime, size, data, created) VALUES (?, ?, ?, ?, ?, ?)', [(new, a['name'], a['mime'], a['size'], base64.b64decode(a['data']), a['created']) for a in data['attachments']])
		for link in data['links']:
			other = (await db.execute('SELECT created FROM tasks WHERE id = ?', (link['other_id'],))).fetchone()
			if other and link['other_id'] != new and link.get('other_created', other['created']) == other['created']: # SQLite reuses ids, so skip a different task that took the old one
				await db.execute('INSERT OR IGNORE INTO links VALUES (?, ?, ?)', (new, link['kind'], link['other_id']))
				await db.execute('INSERT OR IGNORE INTO links VALUES (?, ?, ?)', (link['other_id'], INVERSE[link['kind']], new))
		await db.executemany('INSERT INTO task_events (task_id, at, actor, agent, field, old, new) VALUES (?, ?, ?, ?, ?, ?, ?)', [(new, e['at'], e['actor'], e['agent'], e['field'], e['old'], e['new']) for e in data['events']])
		await record(db, new, 'restored')
		await db.execute('DELETE FROM trash WHERE id = ?', (trash_id,))

	return await task(new)


def valid_label(name: str) -> str:
	'''
	Normalize a label name and check it looks like namespace:value.

	:param name: Label name
	'''

	name = (name or '').strip().lower()

	if not LABEL_RE.match(name):
		raise ValueError(f'label "{name}" must look like namespace:value')

	if len(name) > LABEL_MAX:
		raise ValueError(f'label names are at most {LABEL_MAX} characters')

	return name


def valid_repeat(text: str) -> str:
	'''
	Normalize a repeat rule; returns None for no repeat. Takes daily/weekly/monthly/yearly, "every 2 weeks" or "2 weeks", "weekdays", or day names like "mon wed fri".

	:param text: Rule as typed
	'''

	text = (text or '').strip().lower().removeprefix('every ').strip()

	if not text:
		return None

	if text in REPEATS:
		return REPEATS[text]

	if text in REPEATS.values():
		return text

	if text == 'weekdays':
		return 'mon,tue,wed,thu,fri'

	if m := re.fullmatch(r'(\d+)\s*(day|week|month|year)s?', text):
		if not 1 <= int(m[1]) <= 365:
			raise ValueError('repeat every 1-365')
		return REPEATS[m[2]] if int(m[1]) == 1 else f'every {int(m[1])} {m[2]}s'

	words = [w for w in re.split(r'[\s,]+', text) if w]
	if all(len(w) >= 3 and any(d.startswith(w) for d in DAYS) for w in words):
		return ','.join(d[:3] for d in DAYS if any(d.startswith(w) for w in words))

	raise ValueError('repeat must be daily, weekly, monthly, yearly, every N days/weeks/months/years, weekdays, or days like mon,wed,fri')


async def visible_where(db: database.Connection, project_id: int = None, column: str = 'project_id') -> tuple:
	'''
	Return (conditions, params) limiting a task query to the projects the user can see, optionally one project and its sub-projects; conditions is None when nothing can match.

	:param db: Open database connection
	:param project_id: Project id, or None for every visible project
	:param column: Column holding the task's project id
	'''

	lv      = await levels(db)
	allowed = None if lv is None else set(lv)

	if project_id:
		await require(db, 'projects', project_id)
		await need(db, project_id, VIEW)
		scope   = await subtree(db, project_id)
		allowed = scope if allowed is None else allowed & scope

	if allowed is None:
		return [], []

	if not allowed:
		return None, []

	return [f'{column} IN ({marks(allowed)})'], sorted(allowed)
