#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/mcp_server.py

import asyncio
import re

from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__
from . import accounts
from . import kanban
from . import notify


AGENTS       = Path(__file__).parent.parent / 'agents'
INSTRUCTIONS = next(p for p in (AGENTS / 'instructions.txt', AGENTS / 'instructions.example.txt') if p.exists()).read_text().strip() # your own instructions.txt wins
NAMESPACES   = {'host': True, 'type': False} # namespace -> new values allowed without create
OPEN_METHODS = ('initialize', 'notifications/initialized', 'ping', 'tools/list') # work without a token: the handshake and the public tool list, so directories can check the server
READ_TOOLS   = ('list_projects', 'list_tasks', 'get_task') # tools that never change anything
READ_LISTED  = READ_TOOLS + ('list_notifications', 'manage_labels') # also listed for read-only tokens: they read unless asked to change something
MAX_TEXT     = 20_000 # characters of an attachment returned to an agent
COMMIT_CHARS      = 100 # an item in the after-commit note is cut to this
COMMIT_DOING      = 5   # doing tasks whose unchecked items the after-commit note lists
COMMIT_ITEMS      = 8   # unchecked items listed per doing task
COMMIT_MATCHES    = 5   # open items sharing words with the commit message
COMMIT_TASKS      = 15  # other open tasks in the once-per-session list
COMMIT_TASK_ITEMS = 3   # unchecked items per task in that list
STOPWORDS         = frozenset('that this with from into when then than they them their there these those have been were will would could should about after before over under also only just each some more most other such what which while your does done make made like adds added fixes fixed update updated change changed'.split()) # too common to mean two texts are about the same thing
MAX_IDS      = 50 # task ids one get_task or save_task call takes, so one call cannot make the server render or change a million tasks
PROTOCOL     = '2025-06-18'
SEEN         = {} # (user id, agent, session, task id) -> hash of the description that agent last read or wrote, for the stale-write check
SEEN_MAX     = 50_000 # past this the oldest reads are forgotten (that agent just has to read the task again)
SAVE_LOCK    = asyncio.Lock() # serializes save_task's read-check-write on existing tasks
REL_NAMES    = (('blocking', 'blocks'), ('blocked', 'blocked-by'), ('parenttask', 'parent'), ('subtask', 'subtasks'), ('related', 'related'), ('precedes', 'precedes'), ('follows', 'follows'), ('duplicateof', 'duplicate-of'), ('duplicates', 'duplicates'))

STR  = {'type': 'string'}
INT  = {'type': 'integer'}
BOOL = {'type': 'boolean'}
LIST = {'type': 'array', 'items': STR}

READ   = {'readOnlyHint': True, 'openWorldHint': False}
WRITE  = {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False, 'openWorldHint': False}
TOOLS  = [ # (name, description, properties, required, annotations)
	('list_projects', 'List every project you can see as a tree, one per line: path, id, open-task count, archived, your role when you are not the owner, and your local folder for it. Read-only. Use it to find a project path or id for list_tasks, save_task or update_project; list_tasks lists the tasks themselves.', {}, [], {**READ, 'title': 'List projects', 'idempotentHint': True}),
	('update_project', 'Update an existing project; only the fields given change. path renames it or moves it (with its sub-projects) under another parent; folder sets where you have it checked out, which your session briefing matches (each person has their own, and any role can set it); archived archives or unarchives it. Other fields need manager access. Returns the new path and id. There is no create_project (save_task with a new path makes one); delete_project removes an empty one.', {
		'project'     : {**STR, 'description': 'path or id of the project to update'},
		'path'        : {**STR, 'description': 'new path, like AI/hermes'},
		'description' : {**STR, 'description': 'one line'},
		'folder'      : {**STR, 'description': 'local repo dir, like ~/dev/git/x; "" clears'},
		'archived'    : {**BOOL, 'description': 'true archives, false unarchives'}
	}, ['project'], {**WRITE, 'title': 'Update a project', 'idempotentHint': True}),
	('list_tasks', 'Search and filter tasks. Read-only. Returns one compact line per task (id, status, title, priority, due, labels, assignees, relations) under [project] headers, open tasks by default, sorted by project then priority; up to limit lines, then "... N more". All filters combine with AND. Use get_task for a task\'s full description and comments, and list_notifications for what changed for you.', {
		'project'      : {**STR, 'description': 'path or id, includes sub-projects'},
		'labels'       : {**LIST, 'description': 'must have all'},
		'text'         : {**STR, 'description': 'all words in title, description or comments; shows the matching line'},
		'status'       : {**STR, 'description': 'open (default), todo, doing, done, all'},
		'priority_min' : {**INT, 'description': '1-5'},
		'due_before'   : {**STR, 'description': 'YYYY-MM-DD'},
		'due'          : {**STR, 'description': 'overdue, today, week, any, none'},
		'assignee'     : {**STR, 'description': 'username or me'},
		'team'         : {**STR, 'description': 'projects shared with this team'},
		'ready'        : {**BOOL, 'description': 'only todo tasks with no unfinished blockers'},
		'changed'      : {**STR, 'description': 'since YYYY-MM-DD or Nd; newest first, any status'},
		'limit'        : {**INT, 'description': 'default 50'}
	}, [], {**READ, 'title': 'List tasks', 'idempotentHint': True}),
	('get_task', 'Read full tasks by id. Read-only. For each id: its line, the whole markdown description, relations, attached files and the last 5 comments. Read a task here before replacing its description with save_task. file= returns one attachment\'s text instead (up to 20,000 characters). Find ids with list_tasks.', {
		'ids'      : {'type': 'array', 'items': INT, 'maxItems': MAX_IDS, 'description': f'task ids to read, up to {MAX_IDS}; needed unless file is given'},
		'file'     : {**INT, 'description': 'attachment id, from a task\'s files: line'},
		'comments' : {**BOOL, 'description': 'true shows every comment instead of the last 5'}
	}, [], {**READ, 'title': 'Read tasks', 'idempotentHint': True}),
	('save_task', 'Create a task (give project and title) or update one (give id, or ids to make the same change to several); only the fields given change, every change is kept in the task history, and the task line is returned. A project path that does not exist yet is created with the task. status=doing claims the task for your session and is refused while another session holds it (take=true takes over); done on a repeating task creates its next copy. description replaces the whole text and needs a get_task read first; edit, append and check change part of it. Use add_comment for a note with no other change, delete_task to remove a task.', {
		'id'            : {**INT, 'description': 'task to update; omit to create'},
		'ids'           : {'type': 'array', 'items': INT, 'maxItems': MAX_IDS, 'description': f'apply the same update to each, up to {MAX_IDS}'},
		'project'       : {**STR, 'description': 'path or id; moves on update; a new path creates the project'},
		'title'         : {**STR, 'description': 'needed to create'},
		'description'   : {**STR, 'description': 'markdown, replaces it all; steps as "- [ ] "; prefer edit/append on an existing task'},
		'edit'          : {'type': 'array', 'items': {'type': 'object', 'properties': {'old': STR, 'new': STR}, 'required': ['old', 'new']}, 'description': 'replace exact text in the description; each old must match once'},
		'append'        : {**STR, 'description': 'markdown added to the end of the description'},
		'add_labels'    : {**LIST, 'description': 'like host:pi'},
		'remove_labels' : {**LIST, 'description': 'labels to take off'},
		'assign'        : {**LIST, 'description': 'usernames'},
		'unassign'      : {**LIST, 'description': 'usernames'},
		'priority'      : {**INT, 'description': '1-5, 0 clears'},
		'due'           : {**STR, 'description': 'YYYY-MM-DD, "" clears'},
		'remind_at'     : {**STR, 'description': 'YYYY-MM-DDTHH:MM local, "" clears'},
		'repeat'        : {**STR, 'description': 'daily, weekly, monthly, yearly, every N days/weeks/months/years, weekdays, or mon,wed,fri; done makes the next copy; "" stops'},
		'status'        : {**STR, 'description': 'todo, doing or done'},
		'take'          : {**BOOL, 'description': 'with status=doing: take over another session\'s claim, only when the user says so or it is clearly abandoned'},
		'check'         : {**STR, 'description': 'tick checklist item by number or unique text'},
		'checked'       : {**BOOL, 'description': 'false unticks'},
		'comment'       : {**STR, 'description': 'markdown note added with the change'},
		'attach'        : {'type': 'object', 'properties': {'name': STR, 'text': STR}, 'required': ['name', 'text'], 'description': 'text file to attach'}
	}, [], {**WRITE, 'title': 'Create or update tasks'}),
	('add_comment', 'Add a markdown note to the end of a task\'s comments, signed with your agent name; earlier comments are never changed. @username in the text notifies that user. Needs editor access to the task. Returns "commented on #id". For a note that goes with a status or field change, use comment= on save_task instead.', {
		'id'   : {**INT, 'description': 'task id'},
		'text' : {**STR, 'description': 'markdown, not empty'}
	}, ['id', 'text'], {**WRITE, 'title': 'Comment on a task'}),
	('link_tasks', 'Relate two tasks, read as "id is <kind> other": blocked means id waits on other, blocking means id holds other up. The matching relation is added to the other task too (blocked <-> blocking, subtask <-> parenttask, precedes <-> follows, duplicateof <-> duplicates, related both ways). Adding one that exists changes nothing; remove=true deletes the pair. Needs editor access to both tasks. Returns id\'s task line with its relations.', {
		'id'     : {**INT, 'description': 'task the relation is read from'},
		'other'  : {**INT, 'description': 'the other task'},
		'kind'   : {**STR, 'description': 'id is <kind> other: blocked, blocking, subtask, parenttask, related, precedes, follows, duplicateof, duplicates; the same kind when removing'},
		'remove' : {**BOOL, 'description': 'true removes the relation instead of adding it'}
	}, ['id', 'other', 'kind'], {**WRITE, 'title': 'Link two tasks', 'idempotentHint': True}),
	('manage_labels', 'List the labels you can use, global ones and your own, as one line per namespace (host:, type:). With create or delete it changes them first, then lists: create adds a global label (admin only, and only when the user asks); delete removes one of your labels from every task, which cannot be undone (global labels: admin only). Read-only without those. Put labels on tasks with save_task add_labels.', {
		'create' : {**STR, 'description': 'namespace:value, like type:research'},
		'delete' : {**STR, 'description': 'label name, like host:old-box'}
	}, [], {**WRITE, 'title': 'List or manage labels', 'destructiveHint': True}),
	('list_notifications', 'List your unread notifications (mentions, assignments, activity on your tasks), newest first, one line each with its time and task title. Read-only unless read=true, which marks all of them read after listing them; that cannot be undone. Use list_tasks changed= for every recent change on a project.', {
		'read' : {**BOOL, 'description': 'true marks every notification read after listing; default false'}
	}, [], {**WRITE, 'title': 'List notifications', 'idempotentHint': True}),
	('delete_task', 'Move a task to the trash; confirm with the user first. restore_task brings it back for 30 days, then it is gone for good. Returns the deleted task. To keep a task but get it out of the way, set save_task status=done instead.', {
		'task' : {**INT, 'description': 'task id'}
	}, ['task'], {**WRITE, 'title': 'Delete a task', 'destructiveHint': True}),
	('delete_project', 'Delete a project that has no tasks and no sub-projects; confirm with the user first. It cannot be undone and needs ownership. Returns the deleted path. To keep a project but hide it, use update_project archived=true instead.', {
		'project' : {**STR, 'description': 'path or id of an empty project'}
	}, ['project'], {**WRITE, 'title': 'Delete a project', 'destructiveHint': True}),
	('restore_task', 'Bring a task deleted in the last 30 days back from the trash into its project, with its comments, files and links; it gets a new id if its old one was taken. Returns the task line.', {
		'id' : {**INT, 'description': 'id the task had when it was deleted'}
	}, ['id'], {**WRITE, 'title': 'Restore a task'})
]


async def extras(task_id: int, args: dict, agent: str):
	'''
	Add args['comment'] (with notifications) and args['attach'] to a task, when given.

	:param task_id: Task id
	:param args: Tool arguments
	:param agent: Agent tag used as comment author
	'''

	if text := (args.get('comment') or '').strip():
		task = await kanban.comment_add(task_id, agent, text)
		await notify.task_event(task, task, text)

	if file := args.get('attach'):
		await kanban.attachment_add(task_id, file['name'], 'text/plain', file['text'].encode())


async def call(name: str, args: dict, agent: str) -> str:
	'''
	Run a tool and return its text output.

	:param name: Tool name
	:param args: Tool arguments
	:param agent: Agent tag used as comment author
	'''

	if name == 'list_projects':
		rows = await kanban.projects()
		roles = {0: ', no access', 1: ', viewer', 2: ', editor', 3: ', manager', 4: ''}
		return '\n'.join(f'{p["path"]}  (id {p["id"]}, {p["open"]} open{", archived" if p["archived"] else ""}{roles[p["role"]]}){"  " + p["folder"] if p["folder"] else ""}' for p in rows)

	if name == 'update_project':
		if not args.get('project'):
			raise ValueError('new projects are made by save_task with the new path as project, so none is ever empty; then set its folder and description here')
		pid   = await project_id(args['project'])
		saved = await kanban.project_save(args.get('path'), pid, args.get('description'), args.get('archived'), folder=args.get('folder'))
		return f'updated {await project_path(saved["id"])} (id {saved["id"]})'

	if name == 'list_tasks':
		return await list_tasks(args)

	if name == 'get_task':
		if args.get('file'):
			return await read_file(int(args['file']))
		if not (args.get('ids') or args.get('id')):
			raise ValueError('give ids or file')
		return '\n\n---\n\n'.join([await get_task(i, agent, bool(args.get('comments'))) for i in id_list(args.get('ids') or [args['id']])])

	if name == 'save_task':
		return await save_task(args, agent)

	if name == 'add_comment':
		if not str(args.get('text') or '').strip():
			raise ValueError('text is empty')
		await extras(int(args['id']), {'comment': args.get('text', '')}, agent)
		return f'commented on #{args["id"]}'

	if name == 'link_tasks':
		action = kanban.link_remove if args.get('remove') else kanban.link_add
		await action(int(args['id']), args['kind'], int(args['other']))
		return await task_line(int(args['id']))

	if name == 'manage_labels':
		return await labels(args)

	if name == 'list_notifications':
		return await inbox(args)

	if name == 'restore_task':
		entry = next((r for r in await kanban.trash_list() if r['task_id'] == int(args['id'])), None)
		if not entry:
			raise LookupError(f'#{args["id"]} is not in the trash')
		task = await kanban.trash_restore(entry['id'])
		return await task_line(task['id']) + ('' if task['id'] == entry['task_id'] else f'\nrestored as #{task["id"]}, #{entry["task_id"]} was taken')

	if name == 'delete_task':
		task = await kanban.task(int(args['task']))
		await kanban.task_delete(task['id'])
		await notify.webhook('deleted', None, task)
		return f'deleted #{task["id"]} {task["title"]} (restore_task within {kanban.TRASH_DAYS} days)'

	if name == 'delete_project':
		pid  = await project_id(args['project'])
		path = await project_path(pid)
		await kanban.project_delete(pid)
		return f'deleted {path}'

	raise LookupError(f'unknown tool {name}')


def id_list(ids: list) -> list:
	'''
	Return task ids as integers, each once and in order, refusing more than MAX_IDS.

	:param ids: Task ids from the tool arguments
	'''

	ids = list(dict.fromkeys(int(i) for i in ids))

	if len(ids) > MAX_IDS:
		raise ValueError(f'give at most {MAX_IDS} ids at once')

	return ids


def check_item(description: str, item: str, checked: bool) -> str:
	'''
	Tick or untick one checklist item in a markdown description.

	:param description: Markdown description
	:param item: 1-based item number or unique text fragment
	:param checked: New state
	'''

	lines = description.split('\n')
	items = [i for i, line in enumerate(lines) if re.match(r'^\s*[-*] \[( |x|X)\] ', line)]

	if item.strip().isdigit():
		num = int(item)
		if not 1 <= num <= len(items):
			raise ValueError(f'checklist has {len(items)} items')
		hits = [items[num - 1]]
	else:
		hits = [i for i in items if item.lower() in lines[i].lower()]
		if len(hits) != 1:
			raise ValueError(f'"{item}" matches {len(hits)} checklist items, use the item number')

	lines[hits[0]] = re.sub(r'\[( |x|X)\]', '[x]' if checked else '[ ]', lines[hits[0]], count=1)

	return '\n'.join(lines)


async def context(cwd: str) -> str:
	'''
	Session-start briefing for an agent: the project whose folder (the user's own) is the deepest one containing cwd, and its doing and open tasks.
	With no match, a project named like the cwd that has no folder for this user gets a one-line hint to set it.

	:param cwd: Agent's working directory, absolute or ~/... (clients send ~ so a kanopy on another machine, with another home, still matches ~/ folders)
	'''

	here = Path(cwd)
	rows = await kanban.projects()
	proj = folder_project(rows, here)

	if not proj:
		named = [p for p in rows if p.get('role') and not p['folder'] and p['title'].lower() == here.name.lower()]
		return f'{named[0]["path"]} has no folder for you; if this is it, ask the user, then: update_project project={named[0]["path"]} folder={cwd}' if len(named) == 1 else ''

	open_ = sorted(await kanban.tasks(proj['id'], statuses=['todo', 'doing']), key=lambda t: (t['status'] != 'doing', -t['priority'], t['id']))

	async with kanban.connect() as db:
		rels = await links_map(db, [t['id'] for t in open_[:10]])

	now   = datetime.now(timezone.utc)
	idle  = lambda t: (now - datetime.fromisoformat(t['updated'])).days if t['status'] == 'doing' else 0 # days a doing task has gone without an update
	lines = [f'kanopy project for this directory: {proj["path"]} ({len(open_)} open)']
	if (user := kanban.ACTOR.get()) and (unread := (await accounts.notifications(user))['unread']):
		lines.append(f'{unread} unread notifications (list_notifications)')
	lines += [line(t, rels.get(t['id'], {}), project=t['project'] != proj['path']) + (f'  (doing, no update in {idle(t)}d: still being worked on?)' if idle(t) else '') for t in open_[:10]]

	if len(open_) > 10:
		lines.append(f'... {len(open_) - 10} more (list_tasks)')

	return '\n'.join(lines)


def folder_project(rows: list, here: Path) -> dict:
	'''
	Return the project whose folder (the user's own) is the deepest one containing a directory, or None.

	:param rows: Projects from kanban.projects()
	:param here: Directory, absolute or ~/...
	'''

	best = None

	for p in rows:
		if not p['folder'] or p.get('role') == 0: # role 0: ancestor shown only for the tree
			continue
		path = Path(p['folder'])
		hit  = any(c == f or f in c.parents for c, f in ((here, path), (here.expanduser(), path.expanduser()))) # as written, then with ~ expanded here
		if hit and (not best or len(path.parts) > len(best[1].parts)):
			best = (p, path)

	return best[0] if best else None


def words(text: str) -> set:
	'''
	Return the meaningful words of a text: 4 or more letters or digits, lowercased, common words left out.

	:param text: Text
	'''

	return {w for w in re.findall(r'[a-z0-9]{4,}', text.lower()) if w not in STOPWORDS}


def unchecked(description: str) -> list:
	'''
	Return the text of a description's unticked checklist items.

	:param description: Markdown description
	'''

	return [re.sub(r'^\s*[-*] \[ \]\s*', '', line).strip() for line in description.split('\n') if re.match(r'^\s*[-*] \[ \] ', line)]


async def commit_context(cwd: str, message: str, first: bool) -> str:
	'''
	What an agent should see right after a commit, so work that finishes a checklist item gets ticked: the unchecked items of tasks in doing, the open items that share
	words with the commit message, and on the session's first commit a short list of every open task's items. Empty when nothing is relevant.

	:param cwd: Repository directory, absolute or ~/...
	:param message: Commit message
	:param first: First commit of the agent's session
	'''

	proj = folder_project(await kanban.projects(), Path(cwd))

	if not proj:
		return ''

	open_ = sorted(await kanban.tasks(proj['id'], statuses=['todo', 'doing']), key=lambda t: (t['status'] != 'doing', -t['priority'], t['id']))

	async with kanban.connect() as db:
		items = {row['id']: unchecked(row['description']) for row in await db.execute(f'SELECT id, description FROM tasks WHERE id IN ({kanban.marks([t["id"] for t in open_] or [0])})', [t['id'] for t in open_] or [0])}

	cut   = lambda text: text if len(text) <= COMMIT_CHARS else text[:COMMIT_CHARS - 1] + '…'
	name  = lambda t: f'#{t["id"]} {t["title"]}' + (f' [{t["project"]}]' if t['project'] != proj['path'] else '') # sub-project tasks say where they live
	more  = lambda shown, total: [f'    +{total - shown} more items'] if total > shown else []
	doing = [t for t in open_ if t['status'] == 'doing'][:COMMIT_DOING]
	said  = {t['id'] for t in doing}
	out   = []

	for t in doing:
		if items[t['id']]:
			out += [f'  {name(t)} (doing):'] + [f'    - [ ] {cut(i)}' for i in items[t['id']][:COMMIT_ITEMS]] + more(COMMIT_ITEMS, len(items[t['id']]))

	want = words(message)
	hits = sorted(((len(want & words(i)), t, i) for t in open_ if t['id'] not in said for i in items[t['id']]), key=lambda hit: -hit[0])

	if hits := [hit for hit in hits if hit[0] >= 2][:COMMIT_MATCHES]:
		out += ['  Unchecked items that share words with this commit:'] + [f'    - {name(t)}: {cut(i)}' for _, t, i in hits]

	if first and (rest := [t for t in open_ if t['id'] not in said]):
		out.append('  Other open tasks (shown once per session):')
		for t in rest[:COMMIT_TASKS]:
			out += [f'    {name(t)}'] + [f'      - [ ] {cut(i)}' for i in items[t['id']][:COMMIT_TASK_ITEMS]] + [f'  {line}' for line in more(COMMIT_TASK_ITEMS, len(items[t['id']]))]
		if len(rest) > COMMIT_TASKS:
			out.append(f'    ... {len(rest) - COMMIT_TASKS} more tasks (list_tasks)')

	if not out:
		return ''

	return '\n'.join([f'kanopy, after this commit in {proj["path"]}:'] + out + ['If this commit finishes any of these, tick it (save_task check=) and put the short hash in a comment. Ignore this if none apply.'])


def edit_description(description: str, edits: list, append: str) -> str:
	'''
	Apply exact-text replacements, then an append, to a markdown description.

	:param description: Markdown description
	:param edits: List of {old, new}; each old must appear exactly once
	:param append: Markdown added to the end, or empty
	'''

	for change in edits:
		if not change.get('old'):
			raise ValueError('edit old is empty')
		if (hits := description.count(change['old'])) != 1:
			raise ValueError(f'edit old "{change["old"][:60]}" matches {hits} times in the description, it must match once; get_task to see the text')
		description = description.replace(change['old'], change['new'])

	if append := (append or '').strip():
		description = (description.rstrip() + '\n\n' if description.strip() else '') + append

	return description


async def get_task(task_id: int, agent: str, all_comments: bool = False) -> str:
	'''
	Render a full task: line with who made it, description, relations and comments.

	:param task_id: Task id
	:param agent: Agent tag, remembered as having read this description
	:param all_comments: Every comment instead of the last 5
	'''

	t   = await kanban.task(task_id)
	out = [line(t, {}) + (f'  by {t["created_by"]}' + (f' ({t["created_agent"]})' if t['created_agent'] else '') if t['created_by'] not in ('', 'system') else '')] # relations are listed below with their titles
	seen(task_id, agent, t['description'])

	if t['description'].strip():
		out += ['', t['description'].strip()]

	rels = {kind: label for kind, label in REL_NAMES}
	for link in t['links']:
		out.append(f'\n{rels.get(link["kind"], link["kind"])} #{link["id"]} {link["title"]}')

	if t['attachments']:
		out.append('\nfiles: ' + ', '.join(f'#{a["id"]} {a["name"]} ({a["size"] // 1024 or 1} KB)' for a in t['attachments']))

	if t['comments']:
		shown = t['comments'] if all_comments else t['comments'][-5:]
		out.append('\ncomments:' if len(shown) == len(t['comments']) else f'\ncomments (last {len(shown)} of {len(t["comments"])}, comments=true for all):')
		out += [f'- {c["created"][:10]} [{c["author"]}] {c["body"]}' for c in shown]

	return '\n'.join(out)


async def handle(msg: dict, agent: str, read_only: bool = False, anonymous: bool = False) -> dict:
	'''
	Answer one MCP JSON-RPC message; returns None for notifications.

	:param msg: Decoded JSON-RPC request
	:param agent: Agent tag from the X-Agent header
	:param read_only: The token may only read: write tools are hidden and refused
	:param anonymous: No token (only the handshake and tool list reach here): the board's own instructions are left out
	'''

	method = msg.get('method', '')
	rid    = msg.get('id')

	if rid is None:
		return None

	if method == 'initialize':
		result = {'protocolVersion': (msg.get('params') or {}).get('protocolVersion') or PROTOCOL, 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'kanopy', 'version': __version__}}
		if not anonymous:
			result['instructions'] = INSTRUCTIONS
	elif method == 'ping':
		result = {}
	elif method == 'tools/list':
		result = {'tools': [{'name': n, 'title': a['title'], 'description': d, 'inputSchema': {'type': 'object', 'properties': p, 'required': r, 'additionalProperties': False}, 'annotations': a} for n, d, p, r, a in TOOLS if not read_only or n in READ_LISTED]} # an editor token keeps update_project: it can set its own folder, and the server refuses the rest
	elif method == 'tools/call':
		params = msg.get('params') or {}
		try:
			if not isinstance(params, dict) or not isinstance(params.get('arguments') or {}, dict):
				raise TypeError('params and arguments must be objects')
			if read_only and not reads_only(params.get('name'), params.get('arguments') or {}):
				raise PermissionError('this API token is read-only')
			result = {'content': [{'type': 'text', 'text': await call(params.get('name'), params.get('arguments') or {}, agent)}]}
		except (LookupError, PermissionError, ValueError, TypeError, AttributeError) as exc: # AttributeError: a value of the wrong type, like a number in a list of labels
			result = {'content': [{'type': 'text', 'text': f'error: {exc}'}], 'isError': True}
	else:
		return {'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32601, 'message': f'method not found: {method}'}}

	return {'jsonrpc': '2.0', 'id': rid, 'result': result}


async def inbox(args: dict) -> str:
	'''
	List the agent user's unread notifications, optionally marking them read.

	:param args: Tool arguments with optional read
	'''

	user = kanban.ACTOR.get()
	rows = [n for n in (await accounts.notifications(user))['notifications'] if not n['read']]

	if args.get('read'):
		await accounts.notifications_read(user)

	return '\n'.join(f'- {n["created"][:16]} {n["text"]}' + (f': {n["title"]}' if n['title'] else '') for n in rows) or 'no unread notifications'


async def labels(args: dict) -> str:
	'''
	Create or delete a label if asked, then list labels grouped by namespace.

	:param args: Tool arguments with optional create / delete
	'''

	if args.get('create'):
		await kanban.label_create(norm_label(args['create'])[0], glob=True)

	if args.get('delete'):
		await kanban.label_delete(args['delete'])

	groups = {}
	for label in await kanban.labels():
		ns, _, value = label['name'].partition(':')
		groups.setdefault(ns, []).append(value)

	return '\n'.join(f'{ns}: {", ".join(values)}' for ns, values in sorted(groups.items()))


def line(t: dict, rels: dict, project: bool = True) -> str:
	'''
	Render a task summary as one compact line.

	:param t: Task summary from kanban.tasks / kanban.task
	:param rels: Kind -> other task ids
	:param project: Include the [project] prefix
	'''

	out = f'#{t["id"]} ' + {'doing': '▶ ', 'done': '✓ '}.get(t['status'], '') + (f'[{t["project"]}] ' if project else '') + t['title']

	if t['status'] == 'doing' and t.get('claimed_by'):
		out += f'  by:{t["claimed_by"].replace(" ", "")}'

	if t['archived']:
		out += '  archived'
	if t['files']:
		out += f'  files:{t["files"]}'

	if t['priority']:
		out += f'  p{t["priority"]}'
	if t['due']:
		out += f'  due:{t["due"][:10]}'
	if t['remind_at']:
		out += f'  remind:{t["remind_at"][:16]}'
	if t['repeat']:
		out += f'  repeat:{t["repeat"].replace(" ", "-")}'
	if t['checks'][1]:
		out += f'  ☐{t["checks"][0]}/{t["checks"][1]}'
	if t['labels']:
		out += '  ' + ','.join(t['labels'])
	if t['assignees']:
		out += '  ' + ' '.join(f'@{a}' for a in t['assignees'])

	for kind, label in REL_NAMES:
		if rels.get(kind):
			out += f'  {label}:' + ','.join(f'#{i}' for i in rels[kind])

	return out


async def links_map(db, ids: list) -> dict:
	'''
	Return task id -> {kind: [other ids]} for the links of the given tasks, leaving out tasks the user cannot see.

	:param db: Open database connection
	:param ids: Task ids
	'''

	out = {}
	lv  = await kanban.levels(db)

	for row in await db.execute(f'SELECT k.task_id, k.kind, k.other_id, t.project_id FROM links k JOIN tasks t ON t.id = k.other_id WHERE k.task_id IN ({kanban.marks(ids)}) ORDER BY k.other_id', list(ids)) if ids else ():
		if lv is None or lv.get(row['project_id']):
			out.setdefault(row['task_id'], {}).setdefault(row['kind'], []).append(row['other_id'])

	return out


async def list_tasks(args: dict) -> str:
	'''
	Filter tasks and render them as compact lines.

	:param args: Tool arguments
	'''

	changed = (args.get('changed') or '').strip()
	status  = args.get('status') or ('all' if changed else 'open')
	cutoff  = None

	if changed:
		days = re.fullmatch(r'(\d+)d', changed)
		if not days and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', changed):
			raise ValueError('changed takes YYYY-MM-DD or a day count like 2d')
		cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days[1]))).isoformat() if days else changed

	if status not in ('open', 'todo', 'doing', 'done', 'all'):
		raise ValueError('status must be open, todo, doing, done or all')

	want  = [norm_label(l)[0] for l in args.get('labels') or []]
	text  = (args.get('text') or '').strip()
	due   = args.get('due') or ''
	pid   = await project_id(args['project']) if args.get('project') else None
	hits  = {r['id']: r for r in await kanban.search(text, project=pid, due=due)} if text or due else None
	found = lambda t: f'\n    {hits[t["id"]]["where"]}: {hits[t["id"]]["snippet"]}' if text and hits[t['id']]['snippet'] else '' # the line that matched, when it was not the title
	who   = (args.get('assignee') or '').strip().lower().lstrip('@')
	who   = kanban.ACTOR.get()['username'] if who == 'me' and kanban.ACTOR.get() else who
	out   = await kanban.tasks(pid, archived=bool(text) or status in ('done', 'all'), statuses={'open': ['todo', 'doing'], 'all': None}.get(status, [status]), ids=list(hits) if hits is not None else None, labels=want, assignee=who or None, priority_min=args.get('priority_min') or 0, due_before=args.get('due_before'), updated_since=cutoff, brief=True)

	if args.get('team'):
		scope = await team_projects(args['team'])
		out   = [t for t in out if t['project_id'] in scope]

	if args.get('ready'): # what an agent can start now
		async with kanban.connect() as db:
			stuck = {row[0] for row in await db.execute("SELECT l.task_id FROM links l JOIN tasks o ON o.id = l.other_id WHERE l.kind = 'blocked' AND o.status != 'done'")}
		out = [t for t in out if t['status'] == 'todo' and t['id'] not in stuck]

	if not out:
		return 'no matching tasks'

	out.sort(key=lambda t: (t['project'].lower(), t['status'] == 'done', -t['priority'], t['id']))
	limit = args.get('limit') or 50

	if cutoff: # newest first, one flat list
		out.sort(key=lambda t: t['updated'], reverse=True)

	more = len(out) - limit
	full = {t['id']: t for t in await kanban.tasks(ids=[t['id'] for t in out[:limit]], archived=True)} # whole cards only for the lines shown
	out  = [full[t['id']] for t in out[:limit]]

	if cutoff:
		async with kanban.connect() as db:
			rels = await links_map(db, [t['id'] for t in out])
		lines = [line(t, rels.get(t['id'], {})) + f'  changed:{t["updated"][:10]}' + (found(t) if hits else '') for t in out]
		if more > 0:
			lines.append(f'... {more} more (raise limit)')
		return '\n'.join(lines)

	async with kanban.connect() as db:
		rels = await links_map(db, [t['id'] for t in out])

	lines, group = [], None
	for t in out:
		if t['project'] != group:
			group = t['project']
			lines.append(f'[{group}]')
		lines.append(line(t, rels.get(t['id'], {}), project=False) + (found(t) if hits else ''))

	if more > 0:
		lines.append(f'... {more} more (raise limit)')

	return '\n'.join(lines)


async def team_projects(name: str) -> set:
	'''
	Return the ids of the projects shared with one of the user's teams (admins: any team) and everything under them.

	:param name: Team name, any case
	'''

	team = next((t for t in await accounts.teams(kanban.ACTOR.get()) if t['name'].lower() == name.strip().lower()), None)

	if not team:
		raise LookupError(f'no team named {name.strip()} that you are in')

	async with kanban.connect() as db:
		return set().union(*([await kanban.subtree(db, pid) for pid in team['projects']]))


def norm_label(name: str) -> tuple:
	'''
	Normalize a label and check its namespace; returns (name, namespace).

	:param name: Label like host:pi
	'''

	name = name.strip().lower()
	ns, _, value = name.partition(':')
	allowed = ', '.join(f'{n}:' for n in NAMESPACES)

	if not value:
		raise ValueError(f'label "{name}" needs a namespace: {allowed}')

	if ns not in NAMESPACES:
		raise ValueError(f'unknown namespace "{ns}:" in "{name}", allowed: {allowed}')

	if not kanban.LABEL_RE.match(name):
		raise ValueError(f'label "{name}" has invalid characters')

	return name, ns


async def project_id(ref) -> int:
	'''
	Resolve a project path (case-insensitive) or id to an id.

	:param ref: Path like AI/hermes or a numeric id
	'''

	ref   = str(ref).strip().strip('/')
	every = {p['id']: p for p in await kanban.projects()}
	hits  = [p for p in every.values() if str(p['id']) == ref or p['path'].lower() == ref.lower()]

	def owner(p: dict) -> int:
		while p['parent_id']:
			p = every[p['parent_id']]
		return p['owner_id'] # whoever owns the top of its tree

	if hits: # two people can have the same path: an id wins, then their own, then an ownerless one, then a shared one
		return min(hits, key=lambda p: (str(p['id']) != ref, 0 if owner(p) == kanban.me() else 1 if owner(p) is None else 2))['id']

	raise LookupError(f'project "{ref}" not found (list_projects shows paths)')


async def project_path(pid: int) -> str:
	'''
	Return a project's path.

	:param pid: Project id
	'''

	async with kanban.connect() as db:
		return (await kanban.paths(db))[pid]


def reads_only(name: str, args: dict) -> bool:
	'''
	Say whether a tool call changes nothing, so a read-only token may make it.

	:param name: Tool name
	:param args: Tool arguments
	'''

	return name in READ_TOOLS or (name == 'list_notifications' and not args.get('read')) or (name == 'manage_labels' and not args.get('create') and not args.get('delete'))


async def read_file(file_id: int) -> str:
	'''
	Return an attachment's text, capped at MAX_TEXT characters.

	:param file_id: Attachment id
	'''

	row  = await kanban.attachment_get(file_id)
	data = bytes(row['data'])

	try:
		text = data.decode()
	except UnicodeDecodeError:
		text = '\x00'

	if '\x00' in text:
		return f'{row["name"]} is binary ({row["mime"]}, {row["size"] // 1024 or 1} KB); open it in the web UI'

	if len(text) > MAX_TEXT:
		return text[:MAX_TEXT] + f'\n... truncated, {len(text) // 1024} KB total'

	return text


async def save_task(args: dict, agent: str) -> str:
	'''
	Create or update a task from tool arguments; pushes an ntfy note when an agent marks a task done.

	:param args: Tool arguments
	:param agent: Agent tag
	'''

	if args.get('ids'):
		out = []
		for task_id in id_list(args['ids']):
			try:
				out.append(await save_task({**args, 'id': task_id, 'ids': None}, agent))
			except (LookupError, PermissionError, ValueError, TypeError, AttributeError) as exc:
				out.append(f'#{task_id} error: {exc}')
		return '\n'.join(out)

	fields = {key: args[key] for key in ('title', 'description', 'priority', 'due', 'remind_at', 'repeat', 'status') if key in args}

	new_path = None
	if args.get('project'):
		try:
			fields['project_id'] = await project_id(args['project'])
		except LookupError:
			if str(args['project']).strip().isdigit():
				raise
			new_path = str(args['project']).strip().strip('/') # created together with the task, so no project is ever empty

	add    = [norm_label(l)[0] for l in args.get('add_labels') or []]
	remove = {norm_label(l)[0] for l in args.get('remove_labels') or []}
	await validate_labels(add)

	assign   = [n.strip().lower().lstrip('@') for n in args.get('assign') or []]
	unassign = {n.strip().lower().lstrip('@') for n in args.get('unassign') or []}

	if args.get('id'):
		async with SAVE_LOCK: # the claim and stale-description checks and the write happen as one step, so two agents never both claim a task
			t = await kanban.task(int(args['id']))
			if args.get('status') == 'doing' and t['status'] == 'doing' and t['claimed_by'] and t['claimed_by'] != kanban.claimant():
				if not args.get('take'):
					raise ValueError(kanban.taken(t))
				fields['claim'] = True
			elif args.get('status') == 'doing' and t['status'] == 'doing' and not t['claimed_by']:
				fields['claim'] = True
			if 'description' in args and SEEN.get(seen_key(t['id'], agent)) != hash(t['description']): # never read (or read before a restart) counts as stale
				raise ValueError(f'#{t["id"]} description changed since you last read it, or you have not read it; get_task it first and make your edit on that text')
			if add or remove:
				fields['labels'] = [l for l in t['labels'] if l not in remove] + add
			if assign or unassign:
				fields['assignees'] = [a for a in t['assignees'] if a not in unassign] + assign
			if args.get('edit') or args.get('append'):
				fields['description'] = edit_description(fields.get('description', t['description']), args.get('edit') or [], args.get('append'))
			if args.get('check'):
				fields['description'] = check_item(fields.get('description', t['description']), str(args['check']), args.get('checked', True))
			saved = await with_project(fields, new_path, lambda: kanban.task_update(t['id'], fields, args.get('status') == 'doing'))
		seen(t['id'], agent, saved['description'])
		await notify.task_event(t, saved)
		out = await task_line(saved)
		if saved['status'] == 'done' and t['status'] != 'done':
			await notify.agent_done(saved, agent)
			boxes = kanban.CHECK_RE.findall(saved['description'])
			if open_ := sum(c == ' ' for c in boxes):
				out += f'\n{open_}/{len(boxes)} checklist items are unticked: tick the finished ones (check=) and comment why the rest were skipped'
		await extras(t['id'], args, agent)
		return out

	if not (fields.get('project_id') or new_path) or not (fields.get('title') or '').strip():
		raise ValueError('project and title are required to create a task')

	if args.get('edit') or args.get('append'):
		raise ValueError('edit and append change an existing task; give id, or use description to create')

	fields['labels'] = add
	if assign:
		fields['assignees'] = assign
	created = await with_project(fields, new_path, lambda: kanban.task_create(fields))
	seen(created['id'], agent, created['description'])
	await notify.task_event(None, created)
	await extras(created['id'], args, agent)

	return await task_line(created['id'] if args.get('attach') else created) # an attachment changes the files count on the line


async def with_project(fields: dict, new_path: str, write):
	'''
	Run a task write, first creating the project at new_path (if any) and removing it again if the write fails.

	:param fields: Task fields; project_id is set to the new project
	:param new_path: Path of a project that does not exist yet, or None
	:param write: Callable returning the awaitable that saves the task
	'''

	if not new_path:
		return await write()

	known  = {p['path'].lower(): p['path'] for p in await kanban.projects()}
	parts  = [part.strip() for part in new_path.split('/') if part.strip()]
	path   = '/'.join(known.get('/'.join(parts[:i + 1]).lower(), part).split('/')[-1] for i, part in enumerate(parts)) # reuse existing parents whatever their case
	before = {p['id'] for p in await kanban.projects()}

	fields['project_id'] = (await kanban.project_save(path))['id']

	try:
		return await write()
	except Exception:
		for pid in sorted({p['id'] for p in await kanban.projects()} - before, reverse=True): # children were created after their parents
			await kanban.project_delete(pid)
		raise


def seen(task_id: int, agent: str, description: str):
	'''
	Remember the description an agent has read or written.

	:param task_id: Task id
	:param agent: Agent tag
	:param description: Description text
	'''

	key = seen_key(task_id, agent)
	SEEN.pop(key, None) # re-inserted at the end, so the oldest reads are the first to go
	SEEN[key] = hash(description)
	while len(SEEN) > SEEN_MAX:
		SEEN.pop(next(iter(SEEN), None), None)


def seen_key(task_id: int, agent: str) -> tuple:
	'''
	Key for SEEN: the token's user, the agent name, its MCP session and the task, so two sessions of one agent each need their own fresh read.

	:param task_id: Task id
	:param agent: Agent tag
	'''

	user = kanban.ACTOR.get()

	return (user['id'] if user else 0, agent, kanban.SESSION.get(), task_id)


async def task_line(task) -> str:
	'''
	Render one task as a compact line.

	:param task: Task id, or the task already loaded by kanban.task
	'''

	t = task if isinstance(task, dict) else await kanban.task(task)

	async with kanban.connect() as db:
		rels = (await links_map(db, [t['id']])).get(t['id'], {})

	return line(t, rels)


async def validate_labels(names: list):
	'''
	Enforce the label policy: type: values must already exist; new host: values must not squash-match an existing one.

	:param names: Normalized label names
	'''

	if not names:
		return

	async with kanban.connect() as db:
		existing = {r['name'] for r in await db.execute('SELECT name FROM labels WHERE owner_id IS NULL OR owner_id IS ?', (kanban.me(),))}

	squash = lambda s: re.sub(r'[-_. ]', '', s)

	for name in names:
		if name in existing:
			continue
		ns = name.split(':')[0]
		same_ns = sorted(e for e in existing if e.startswith(ns + ':'))
		if not NAMESPACES[ns]:
			raise ValueError(f'{name} does not exist; type: values are fixed (existing: {", ".join(same_ns)}); manage_labels create= only when the user asks')
		clash = [e for e in same_ns if squash(e) == squash(name)]
		if clash:
			raise ValueError(f'{name} looks like existing {clash[0]}, use that')
