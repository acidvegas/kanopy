#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/test_mcp.py

import asyncio
import contextlib
import unittest

from datetime import datetime, timedelta, timezone
from pathlib import Path

from kanopy import accounts
from kanopy import kanban
from kanopy import mcp_server

from .base import Base, ToolError


class TestHelpers(Base):
	'''Pure text helpers.'''

	def test_check_item(self):
		'''Checklist items tick by number or unique text, and untick.'''

		desc = '- [ ] one\n- [ ] two\ntext\n* [x] three'
		self.assertEqual(mcp_server.check_item(desc, '2', True), '- [ ] one\n- [x] two\ntext\n* [x] three')
		self.assertEqual(mcp_server.check_item(desc, 'THREE', False), '- [ ] one\n- [ ] two\ntext\n* [ ] three')
		for bad in ('4', '0', 't', 'missing'):
			with self.assertRaises(ValueError, msg=bad):
				mcp_server.check_item(desc, bad, True)


	def test_edit_description(self):
		'''Edits replace text that matches exactly once; append adds a paragraph.'''

		self.assertEqual(mcp_server.edit_description('a b c', [{'old': 'b', 'new': 'B'}, {'old': 'c', 'new': ''}], ''), 'a B ')
		self.assertEqual(mcp_server.edit_description('top\n', [], ' more '), 'top\n\nmore')
		self.assertEqual(mcp_server.edit_description('', [], 'first'), 'first')
		for edits in ([{'old': 'x', 'new': 'y'}], [{'old': 'a', 'new': 'y'}], [{'old': '', 'new': 'y'}]):
			with self.assertRaises(ValueError, msg=edits):
				mcp_server.edit_description('a a', edits, '')


	def test_norm_label(self):
		'''Labels must use an allowed namespace.'''

		self.assertEqual(mcp_server.norm_label(' Host:PI '), ('host:pi', 'host'))
		for bad in ('pi', 'color:red', 'host:pi!'):
			with self.assertRaises(ValueError, msg=bad):
				mcp_server.norm_label(bad)


	async def test_project_id(self):
		'''Projects resolve by id or case-insensitive path.'''

		pid = (await kanban.project_save('AI/Hermes'))['id']
		self.assertEqual(await mcp_server.project_id('ai/hermes/'), pid)
		self.assertEqual(await mcp_server.project_id(str(pid)), pid)
		with self.assertRaises(LookupError):
			await mcp_server.project_id('nope')


class TestProtocol(Base):
	'''JSON-RPC handling.'''

	async def test_initialize(self):
		'''initialize echoes the client protocol and sends the instructions.'''

		r = (await mcp_server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2099-01-01'}}, 'claude'))['result']
		self.assertEqual(r['protocolVersion'], '2099-01-01')
		self.assertEqual(r['instructions'], mcp_server.INSTRUCTIONS)
		r = (await mcp_server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'}, 'claude'))['result']
		self.assertEqual(r['protocolVersion'], mcp_server.PROTOCOL)


	async def test_notifications_and_unknown(self):
		'''Notifications get no reply; unknown methods get -32601; ping is empty.'''

		self.assertIsNone(await mcp_server.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, 'claude'))
		self.assertEqual((await mcp_server.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'bogus'}, 'claude'))['error']['code'], -32601)
		self.assertEqual((await mcp_server.handle({'jsonrpc': '2.0', 'id': 3, 'method': 'ping'}, 'claude'))['result'], {})


	async def test_tool_schemas(self):
		'''Every tool has a description, an object schema and required fields that exist.'''

		tools = (await mcp_server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, 'claude'))['result']['tools']
		self.assertEqual({t['name'] for t in tools}, {t[0] for t in mcp_server.TOOLS})
		for tool in tools:
			schema = tool['inputSchema']
			self.assertTrue(tool['description'])
			self.assertEqual(schema['type'], 'object')
			self.assertFalse(schema['additionalProperties'])
			self.assertTrue(set(schema['required']) <= set(schema['properties']), tool['name'])
			for name, prop in schema['properties'].items():
				self.assertIn('type', prop, f'{tool["name"]}.{name}')
				self.assertTrue(prop.get('description'), f'{tool["name"]}.{name} has no description')


	async def test_tool_names_and_annotations(self):
		'''Every tool is named verb_noun and carries a title and annotations; only the read tools claim to be read-only.'''

		for tool in (await mcp_server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, 'claude'))['result']['tools']:
			self.assertRegex(tool['name'], r'^(list|get|save|update|add|link|manage|delete|restore)_[a-z]+$')
			self.assertEqual(tool['title'], tool['annotations']['title'])
			self.assertEqual(tool['annotations']['readOnlyHint'], tool['name'] in mcp_server.READ_TOOLS, tool['name'])
			self.assertFalse(tool['annotations']['openWorldHint'])
			self.assertEqual(tool['annotations'].get('destructiveHint', False), tool['name'] in ('manage_labels', 'delete_task', 'delete_project'), tool['name'])


	async def test_errors_are_tool_errors(self):
		'''Bad calls come back as isError text, not protocol errors.'''

		with self.assertRaises(ToolError):
			await self.mcp('nope')
		with self.assertRaises(ToolError):
			await self.mcp('get_task', {})
		with self.assertRaises(ToolError):
			await self.mcp('get_task', {'ids': [12_345]})


	async def test_ids_capped(self):
		'''get_task and save_task read or change each id once, and refuse more than MAX_IDS.'''

		t = await self.task(title='once')
		self.assertEqual((await self.mcp('get_task', {'ids': [t['id']] * 500})).count('once'), 1)
		self.assertEqual(len((await self.mcp('save_task', {'ids': [t['id']] * 500, 'priority': 2})).splitlines()), 1)
		for tool in ('get_task', 'save_task'):
			with self.assertRaisesRegex(ToolError, 'at most 50'):
				await self.mcp(tool, {'ids': list(range(1, 52))})


class TestContext(Base):
	'''Session-start briefing.'''

	async def test_deepest_folder_wins(self):
		'''The project whose folder is the deepest one containing cwd is chosen, doing tasks first.'''

		self.act(await self.user('ann'))
		outer = (await kanban.project_save('Code', folder='/src'))['id']
		inner = (await kanban.project_save('Code/app', folder='/src/app'))['id']
		await kanban.task_create({'project_id': outer, 'title': 'outer task'})
		await kanban.task_create({'project_id': inner, 'title': 'todo one', 'priority': 5})
		await kanban.task_create({'project_id': inner, 'title': 'doing one', 'status': 'doing'})
		await kanban.task_create({'project_id': inner, 'title': 'finished', 'status': 'done'})
		text  = await mcp_server.context('/src/app/lib')
		lines = text.splitlines()
		self.assertEqual(lines[0], 'kanopy project for this directory: Code/app (2 open)')
		self.assertIn('doing one', lines[1])
		self.assertIn('todo one', lines[2])
		self.assertNotIn('finished', text)
		self.assertTrue((await mcp_server.context('/src/other')).startswith('kanopy project for this directory: Code (3 open)')) # sub-project tasks included
		self.assertEqual(await mcp_server.context('/elsewhere'), '')
		self.assertEqual(await mcp_server.context('/src/application'), await mcp_server.context('/src/x')) # /src/app is not a parent of /src/application


	async def test_after_commit(self):
		'''After a commit: doing tasks' unchecked items, open items sharing words with the message, the other open tasks once per session, and nothing when none apply.'''

		self.act(await self.user('ann'))
		pid = (await kanban.project_save('Code', folder='/src'))['id']
		sub = (await kanban.project_save('Code/app', folder='/src/app'))['id']
		await kanban.task_create({'project_id': pid, 'title': 'claimed', 'status': 'doing', 'description': '- [x] done step\n- [ ] write the parser'})
		await kanban.task_create({'project_id': sub, 'title': 'unread', 'description': '- [ ] grouped unread counts on topic moves\n- [ ] something else entirely'})
		await kanban.task_create({'project_id': pid, 'title': 'plain'})
		text = await mcp_server.commit_context('/src', 'Fix grouped unread counts when a topic moves', False)
		self.assertIn('#1 claimed (doing):\n    - [ ] write the parser', text)
		self.assertNotIn('done step', text)
		self.assertIn('#2 unread [Code/app]: grouped unread counts on topic moves', text)
		self.assertNotIn('something else', text)
		self.assertNotIn('plain', text)
		self.assertIn('Other open tasks', await mcp_server.commit_context('/src', 'Version 1.0', True))
		self.assertIn('#3 plain', await mcp_server.commit_context('/src', 'Version 1.0', True))
		await kanban.task_update(1, {'status': 'done'})
		self.assertEqual(await mcp_server.commit_context('/src', 'Version 1.0', False), '') # nothing doing, nothing shares words
		self.assertEqual(await mcp_server.commit_context('/elsewhere', 'grouped unread counts', True), '')
		long = '- [ ] ' + 'parser ' * 40
		for i in range(20):
			await kanban.task_create({'project_id': pid, 'title': f'bulk {i}', 'description': '\n'.join([long] * 5)})
		capped = await mcp_server.commit_context('/src', 'x', True)
		self.assertIn('... 7 more tasks (list_tasks)', capped)
		self.assertIn('+2 more items', capped)
		self.assertTrue(all(len(line) < mcp_server.COMMIT_CHARS + 30 for line in capped.splitlines()[1:-1]))


	async def test_folders_are_per_person(self):
		'''Each person on a shared project has their own folder: one person's never matches for another, any role can set theirs, and a project named like the cwd with no folder for you gets a hint.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		pid = (await kanban.project_save('Code/kanopy', folder='~/dev/kanopy'))['id']
		await accounts.share_add(pid, 'viewer', 'bob')
		self.act(bob)
		self.assertEqual(next(p for p in await kanban.projects() if p['id'] == pid)['folder'], '')
		self.assertEqual(await mcp_server.context('~/elsewhere/kanopy'), 'Code/kanopy has no folder for you; if this is it, ask the user, then: update_project project=Code/kanopy folder=~/elsewhere/kanopy')
		self.assertEqual(await mcp_server.context('~/dev/kanopy'), 'Code/kanopy has no folder for you; if this is it, ask the user, then: update_project project=Code/kanopy folder=~/dev/kanopy') # ann's folder is not bob's
		await self.mcp('update_project', {'project': str(pid), 'folder': '~/elsewhere/kanopy'}) # a viewer sets their own
		self.assertTrue((await mcp_server.context('~/elsewhere/kanopy/static')).startswith('kanopy project for this directory: Code/kanopy'))
		with self.assertRaises(ToolError):
			await self.mcp('update_project', {'project': str(pid), 'description': 'x'}) # the rest still needs a manager
		self.assertEqual(await mcp_server.context('~/other'), '')
		self.act(ann)
		self.assertEqual(next(p for p in await kanban.projects() if p['id'] == pid)['folder'], '~/dev/kanopy')
		await kanban.project_save(None, pid, folder='')
		self.assertEqual(next(p for p in await kanban.projects() if p['id'] == pid)['folder'], '')


	async def test_home_folder_from_another_machine(self):
		'''A ~/ folder matches a client's ~/ cwd even when the server's home is different, and still matches an absolute cwd under the server's own home.'''

		self.act(await self.user('ann'))
		pid = (await kanban.project_save('Code/kanopy', folder='~/dev/kanopy'))['id']
		await kanban.task_create({'project_id': pid, 'title': 'one'})
		self.assertTrue((await mcp_server.context('~/dev/kanopy/static')).startswith('kanopy project for this directory: Code/kanopy'))
		self.assertTrue((await mcp_server.context(str(Path.home() / 'dev/kanopy'))).startswith('kanopy project for this directory: Code/kanopy'))
		self.assertEqual(await mcp_server.context('~/dev/other'), '')


	async def test_stale_doing_and_overflow(self):
		'''Doing tasks idle for days are flagged and more than 10 tasks are summarized.'''

		self.act(await self.user('ann'))
		pid = (await kanban.project_save('P', folder='/p'))['id']
		t   = await kanban.task_create({'project_id': pid, 'title': 'stuck', 'status': 'doing'})
		async with kanban.connect() as db:
			await db.execute('UPDATE tasks SET updated = ? WHERE id = ?', ((datetime.now(timezone.utc) - timedelta(days=4)).isoformat(), t['id']))
		for i in range(11):
			await kanban.task_create({'project_id': pid, 'title': f't{i}'})
		text = await mcp_server.context('/p')
		self.assertIn('no update in 4d', text)
		self.assertIn('... 2 more (list_tasks)', text)


	async def test_unread_count(self):
		'''The briefing mentions unread notifications.'''

		ann = await self.user('ann')
		self.act(ann)
		pid = (await kanban.project_save('P', folder='/p'))['id']
		t   = await kanban.task_create({'project_id': pid, 'title': 'x'})
		async with kanban.connect() as db:
			await db.execute("INSERT INTO notifications (user_id, task_id, kind, actor, text, created) VALUES (?, ?, 'mention', 'bob', 'hi', ?)", (ann['id'], t['id'], kanban.now()))
		self.assertIn('1 unread notifications', await mcp_server.context('/p'))


class TestTools(Base):
	'''Tool behaviour.'''

	async def test_create_with_new_project(self):
		'''save_task with a new path creates the project, reusing existing parents whatever their case.'''

		await kanban.project_save('AI')
		out = await self.mcp('save_task', {'project': 'ai/hermes', 'title': 'first', 'add_labels': ['host:pi'], 'priority': 2})
		self.assertRegex(out, r'^#\d+ \[AI/hermes\] first  p2  host:pi$')
		self.assertEqual([p['path'] for p in await kanban.projects() if p['path'].startswith('AI')], ['AI', 'AI/hermes'])


	async def test_failed_create_removes_new_project(self):
		'''If the task cannot be saved, the projects made for it are removed again.'''

		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'project': 'New/Deep', 'title': 'x', 'priority': 9})
		self.assertFalse([p for p in await kanban.projects() if p['path'].startswith('New')])


	async def test_create_needs_project_and_title(self):
		'''Creating requires both project and title, and refuses edit/append.'''

		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'title': 'x'})
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'project': 'Inbox'})
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'project': 'Inbox', 'title': 'x', 'append': 'y'})
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'project': '9999', 'title': 'x'})


	async def test_stale_description_guard(self):
		'''Replacing a description needs a fresh read; edit and append do not.'''

		t = await self.task(description='v1')
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'id': t['id'], 'description': 'v2'})
		await self.mcp('get_task', {'ids': [t['id']]})
		await self.mcp('save_task', {'id': t['id'], 'description': 'v2'})
		await self.mcp('save_task', {'id': t['id'], 'description': 'v3'}) # its own write counts as read
		await kanban.task_update(t['id'], {'description': 'changed in the web UI'})
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'id': t['id'], 'description': 'v4'})
		await self.mcp('save_task', {'id': t['id'], 'append': 'more'}, agent='other')
		self.assertEqual((await kanban.task(t['id']))['description'], 'changed in the web UI\n\nmore')
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'id': t['id'], 'description': 'x'}, agent='third') # per agent
		await self.mcp('get_task', {'ids': [t['id']]}) # two sessions of the same agent both read it
		kanban.SESSION.set('b')
		await self.mcp('get_task', {'ids': [t['id']]})
		await self.mcp('save_task', {'id': t['id'], 'description': 'from b'})
		kanban.SESSION.set(None)
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'id': t['id'], 'description': 'stale from a'}) # per session


	async def test_seen_is_capped(self):
		'''The read record keeps only the newest SEEN_MAX entries.'''

		old, mcp_server.SEEN_MAX = mcp_server.SEEN_MAX, 3
		try:
			mcp_server.SEEN.clear()
			ids = [(await self.task(title=f't{i}'))['id'] for i in range(5)]
			for i in ids:
				await self.mcp('get_task', {'ids': [i]})
			self.assertEqual([k[-1] for k in mcp_server.SEEN], ids[-3:])
		finally:
			mcp_server.SEEN_MAX = old


	async def test_edit_append_check_together(self):
		'''edit, append and check apply in that order in one call.'''

		t = await self.task(description='- [ ] one\n- [ ] two')
		out = await self.mcp('save_task', {'id': t['id'], 'edit': [{'old': 'two', 'new': 'deux'}], 'append': '- [ ] three', 'check': 'three'})
		self.assertIn('☐1/3', out)
		self.assertEqual((await kanban.task(t['id']))['description'], '- [ ] one\n- [ ] deux\n\n- [x] three')


	async def test_labels_policy(self):
		'''type: values must exist; host: values are created but near-duplicates are refused.'''

		t = await self.task()
		await self.mcp('save_task', {'id': t['id'], 'add_labels': ['type:bug', 'host:web-01']})
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'id': t['id'], 'add_labels': ['type:madeup']})
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'id': t['id'], 'add_labels': ['host:web01']})
		await self.mcp('save_task', {'id': t['id'], 'remove_labels': ['type:bug']})
		self.assertEqual((await kanban.task(t['id']))['labels'], ['host:web-01'])


	async def test_assign(self):
		'''assign and unassign take usernames with or without @.'''

		await self.user('ann', admin=True)
		t = await self.task()
		await self.mcp('save_task', {'id': t['id'], 'assign': ['@Ann']})
		self.assertEqual((await kanban.task(t['id']))['assignees'], ['ann'])
		await self.mcp('save_task', {'id': t['id'], 'unassign': ['ann']})
		self.assertEqual((await kanban.task(t['id']))['assignees'], [])


	async def test_done_warns_unticked_and_pushes(self):
		'''Marking done with unticked items says so, and the agent-done push goes out.'''

		me  = await self.user('me', admin=True)
		await accounts.user_update(me, {'ntfy_topic': 'my-topic'})
		self.act(me)
		t   = await self.task(description='- [x] a\n- [ ] b')
		out = await self.mcp('save_task', {'id': t['id'], 'status': 'done', 'comment': 'finished'})
		self.assertIn('1/2 checklist items are unticked', out)
		self.assertEqual(self.pushes[0]['title'], f'claude finished #{t["id"]}')
		self.assertEqual((await kanban.task(t['id']))['comments'][0]['author'], 'claude')
		self.assertEqual(self.pushes[0]['topic'], 'my-topic')


	async def test_bulk_ids(self):
		'''ids applies one update to each task and reports per-task errors.'''

		a, b = await self.task(), await self.task()
		out  = await self.mcp('save_task', {'ids': [a['id'], b['id'], 99_999], 'status': 'doing'})
		lines = out.splitlines()
		self.assertTrue(lines[0].startswith(f'#{a["id"]} ▶'))
		self.assertIn('#99999 error', lines[2])


	async def test_attach_and_read_file(self):
		'''attach stores a text file; get_task file= reads it back, truncated or refused when binary.'''

		t = await self.task()
		await self.mcp('save_task', {'id': t['id'], 'attach': {'name': 'log.txt', 'text': 'line'}})
		fid = (await kanban.task(t['id']))['attachments'][0]['id']
		self.assertEqual(await self.mcp('get_task', {'file': fid}), 'line')
		await kanban.attachment_add(t['id'], 'b.bin', 'application/pdf', b'\x00\xff')
		self.assertIn('is binary', await self.mcp('get_task', {'file': fid + 1}))
		old, mcp_server.MAX_TEXT = mcp_server.MAX_TEXT, 2
		try:
			self.assertTrue((await self.mcp('get_task', {'file': fid})).startswith('li\n... truncated'))
		finally:
			mcp_server.MAX_TEXT = old


	async def test_get_task_render(self):
		'''get_task shows the line, description, relations, files and the last 5 comments.'''

		a, b = await self.task(title='a', description='body'), await self.task(title='b')
		await kanban.link_add(a['id'], 'subtask', b['id'])
		for i in range(7):
			await kanban.comment_add(a['id'], 'ann', f'c{i}')
		out = await self.mcp('get_task', {'ids': [a['id']]})
		self.assertIn('\nbody\n', out)
		self.assertIn(f'subtasks #{b["id"]} b', out)
		self.assertIn('comments (last 5 of 7, comments=true for all):', out)
		self.assertNotIn('c1', out)
		self.assertIn('c6', out)
		full = await self.mcp('get_task', {'ids': [a['id']], 'comments': True})
		self.assertIn('c0', full)
		self.assertIn('\n\n---\n\n', await self.mcp('get_task', {'ids': [a['id'], b['id']]}))


	async def test_list_tasks(self):
		'''list_tasks groups by project and honours every filter.'''

		await self.user('ann', admin=True)
		today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
		a = await self.task('A', 'alpha', priority=4, labels=['host:pi'], due=today, assignees=['ann'])
		await self.task('A/sub', 'beta', status='doing')
		await self.task('B', 'gamma', status='done', description='hidden word')
		out = await self.mcp('list_tasks')
		self.assertEqual([l for l in out.splitlines() if l.startswith('[')], ['[A]', '[A/sub]'])
		self.assertNotIn('gamma', out)
		self.assertIn('gamma', await self.mcp('list_tasks', {'status': 'all'}))
		self.assertIn('word', await self.mcp('list_tasks', {'text': 'word', 'status': 'all'}))
		self.assertIn('    description: hidden word', await self.mcp('list_tasks', {'text': 'word', 'status': 'all'}))
		self.assertEqual((await self.mcp('list_tasks', {'labels': ['host:pi']})).splitlines()[1].split()[0], f'#{a["id"]}')
		self.assertIn('alpha', await self.mcp('list_tasks', {'priority_min': 3}))
		self.assertNotIn('beta', await self.mcp('list_tasks', {'priority_min': 3}))
		self.assertIn('alpha', await self.mcp('list_tasks', {'due': 'today'}))
		self.assertIn('alpha', await self.mcp('list_tasks', {'assignee': 'ann'}))
		self.assertEqual(await self.mcp('list_tasks', {'assignee': 'nobody'}), 'no matching tasks')
		self.assertIn('beta', await self.mcp('list_tasks', {'status': 'doing'}))
		self.assertNotIn('beta', await self.mcp('list_tasks', {'project': 'B', 'status': 'all'}))
		self.assertIn('... 1 more', await self.mcp('list_tasks', {'limit': 1}))
		changed = await self.mcp('list_tasks', {'changed': '1d'})
		self.assertIn('changed:', changed)
		self.assertIn('gamma', changed)
		for bad in ({'changed': 'yesterday'}, {'status': 'later'}):
			with self.assertRaises(ToolError):
				await self.mcp('list_tasks', bad)

	async def test_list_tasks_ready(self):
		'''ready lists todo tasks whose blockers are all done.'''

		free, stuck, blocker = await self.task('A', 'free'), await self.task('A', 'stuck'), await self.task('A', 'blocker')
		await self.task('A', 'busy', status='doing')
		await kanban.link_add(stuck['id'], 'blocked', blocker['id'])

		async def ready():
			return [l.split()[0] for l in (await self.mcp('list_tasks', {'ready': True})).splitlines() if l.startswith('#')]

		self.assertEqual(sorted(await ready()), sorted([f'#{free["id"]}', f'#{blocker["id"]}']))
		await kanban.task_update(blocker['id'], {'status': 'done'})
		self.assertIn(f'#{stuck["id"]}', await ready())


	async def test_list_tasks_team(self):
		'''team= lists tasks on projects shared with that team and their sub-projects, for members only.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		await self.task('Work', 'one')
		await self.task('Work/api', 'two')
		await self.task('Other', 'three')
		await accounts.team_create(ann, 'crew')
		await accounts.team_member_add(ann, (await accounts.teams(ann))[0]['id'], 'bob')
		await accounts.share_add(next(p['id'] for p in await kanban.projects() if p['path'] == 'Work'), 'editor', team='crew')
		self.act(bob)
		out = await self.mcp('list_tasks', {'team': 'CREW'})
		self.assertIn('one', out)
		self.assertIn('two', out)
		self.assertNotIn('three', out)
		self.act(await self.user('cat'))
		with self.assertRaises(ToolError):
			await self.mcp('list_tasks', {'team': 'crew'})


	async def test_files_and_archived_markers(self):
		'''get_task lists files; list_tasks marks archived tasks and file counts.'''

		t = await self.task(status='done')
		await kanban.attachment_add(t['id'], 'a.txt', 'text/plain', b'x')
		self.assertIn('files: #', await self.mcp('get_task', {'ids': [t['id']]}))
		self.assertIn('files:1', await mcp_server.task_line(t['id']))
		async with kanban.connect() as db:
			await db.execute('UPDATE tasks SET archived = 1 WHERE id = ?', (t['id'],))
		self.assertIn('  archived  files:1', await self.mcp('list_tasks', {'status': 'done'}))


	async def test_changed_overflow_and_create_assign(self):
		'''changed lists cap at limit; create can assign.'''

		await self.user('ann', admin=True)
		out = await self.mcp('save_task', {'project': 'Work', 'title': 'a', 'assign': ['ann']})
		self.assertIn('@ann', out)
		await self.task(title='b')
		self.assertIn('... 1 more', await self.mcp('list_tasks', {'changed': '1d', 'limit': 1}))


	async def test_claim_race(self):
		'''Two sessions claiming the same task at once: exactly one gets it, the other is told it is taken.'''

		t    = await self.task()
		read = kanban.task
		results = {}

		async def slow(*args, **kwargs):
			found = await read(*args, **kwargs)
			await asyncio.sleep(0.05) # widen the gap between the check and the write
			return found

		async def claim(session):
			kanban.AGENT.set('claude')
			kanban.SESSION.set(session)
			try:
				results[session] = await self.mcp('save_task', {'id': t['id'], 'status': 'doing'})
			except ToolError as exc:
				results[session] = str(exc)

		kanban.task = slow
		try:
			await asyncio.gather(claim('aaa'), claim('bbb'))
		finally:
			kanban.task = read
		self.assertEqual(sum('already being worked on' in r for r in results.values()), 1)


	async def test_claim_race_across_processes(self):
		'''The stdio MCP and the server each have their own SAVE_LOCK; the database still lets only one of two racing claims through.'''

		t    = await self.task()
		read = kanban.task
		results = {}

		async def slow(*args, **kwargs):
			found = await read(*args, **kwargs)
			await asyncio.sleep(0.05) # both read the task as free before either writes
			return found

		async def claim(session):
			kanban.AGENT.set('claude')
			kanban.SESSION.set(session)
			try:
				results[session] = await self.mcp('save_task', {'id': t['id'], 'status': 'doing'})
			except ToolError as exc:
				results[session] = str(exc)

		lock, mcp_server.SAVE_LOCK = mcp_server.SAVE_LOCK, contextlib.nullcontext() # as if each claim came from a different process
		kanban.task = slow
		try:
			await asyncio.gather(claim('aaa'), claim('bbb'))
		finally:
			kanban.task, mcp_server.SAVE_LOCK = read, lock
		self.assertEqual(sum('already being worked on' in r for r in results.values()), 1)


	async def test_claims(self):
		'''doing claims a task for the session; another session is refused unless it takes over; leaving doing releases it.'''

		await self.user('ann', admin=True)
		t = await self.task()
		kanban.AGENT.set('claude') # set by the /mcp route from X-Agent
		kanban.SESSION.set('aaa')
		self.assertIn('by:claude#aaa', await self.mcp('save_task', {'id': t['id'], 'status': 'doing'}))
		await self.mcp('save_task', {'id': t['id'], 'status': 'doing'}) # the same session again is fine
		kanban.SESSION.set('bbb')
		with self.assertRaises(ToolError) as err:
			await self.mcp('save_task', {'id': t['id'], 'status': 'doing'})
		self.assertIn('already being worked on by claude #aaa', str(err.exception))
		await self.mcp('save_task', {'id': t['id'], 'title': 'renamed'}) # other edits are allowed
		self.assertIn('by:claude#bbb', await self.mcp('save_task', {'id': t['id'], 'status': 'doing', 'take': True}))
		self.assertEqual((await kanban.task(t['id']))['history'][0]['field'], 'claim')
		self.assertIsNone((await kanban.task_update(t['id'], {'status': 'todo'}))['claimed_by'])
		kanban.SESSION.set('ccc')
		self.assertIn('by:claude#ccc', await self.mcp('save_task', {'id': t['id'], 'status': 'doing'})) # released, so anyone can claim it


	async def test_read_only_tools(self):
		'''A read-only token sees and runs only the tools that change nothing.'''

		t     = await self.task()
		tools = {x['name'] for x in (await mcp_server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, 'claude', True))['result']['tools']}
		self.assertEqual(tools, {'list_projects', 'list_tasks', 'get_task', 'list_notifications', 'manage_labels'})

		async def call(name, args):
			return (await mcp_server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}}, 'claude', True))['result']

		self.assertFalse((await call('get_task', {'ids': [t['id']]})).get('isError'))
		self.assertFalse((await call('manage_labels', {})).get('isError'))
		for name, args in (('save_task', {'id': t['id'], 'title': 'x'}), ('add_comment', {'id': t['id'], 'text': 'x'}), ('delete_task', {'task': t['id']}), ('manage_labels', {'create': 'type:x'}), ('list_notifications', {'read': True})):
			self.assertIn('read-only', (await call(name, args))['content'][0]['text'], name)
		self.assertEqual((await kanban.task(t['id']))['title'], 'task')


	async def test_line_format(self):
		'''Compact lines carry status, fields, checks, labels, assignees and relations.'''

		await self.user('ann', admin=True)
		a = await self.task(title='a', status='doing', priority=3, due='2030-01-02', remind_at='2030-01-01T09:00', repeat='weekly', description='- [x] x\n- [ ] y', labels=['host:pi'], assignees=['ann'])
		b = await self.task(title='b')
		await kanban.link_add(a['id'], 'blocked', b['id'])
		self.assertEqual(await mcp_server.task_line(a['id']), f'#{a["id"]} ▶ [Work] a  by:system  p3  due:2030-01-02  remind:2030-01-01T09:00  repeat:weekly  ☐1/2  host:pi  @ann  blocked-by:#{b["id"]}')


	async def test_projects_tools(self):
		'''list_projects shows paths and roles; update_project updates but never creates.'''

		self.act(await self.user('ann'))
		await self.task('A', 'x')
		self.assertIn('A  (id', await self.mcp('list_projects'))
		with self.assertRaises(ToolError):
			await self.mcp('update_project', {'path': 'New'})
		await self.mcp('update_project', {'project': 'A', 'folder': '~/a', 'description': 'desc'})
		self.assertIn('~/a', await self.mcp('list_projects'))
		await self.mcp('update_project', {'project': 'A', 'path': 'Moved/A'})
		self.assertIn('Moved/A', await self.mcp('list_projects'))


	async def test_hidden_links(self):
		'''Links to tasks in projects the user cannot see are left out of task lines.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		secret = await self.task('Private', 'secret')
		shared = await self.task('Team', 'shared')
		await accounts.share_add(shared['project_id'], 'viewer', 'bob')
		await kanban.link_add(shared['id'], 'blocked', secret['id'])
		self.assertIn(f'blocked-by #{secret["id"]} secret', await self.mcp('get_task', {'id': shared['id']})) # relations show once, with titles
		self.act(bob)
		self.assertNotIn('blocked-by', await self.mcp('get_task', {'id': shared['id']}))
		self.assertNotIn('blocked-by', await self.mcp('list_tasks', {'project': 'Team'}))


	async def test_comment_link_labels_inbox(self):
		'''comment, link, labels and inbox tools.'''

		ann = await self.user('ann', admin=True)
		self.act(ann)
		a, b = await self.task(title='a'), await self.task(title='b')
		self.assertEqual(await self.mcp('add_comment', {'id': a['id'], 'text': 'note'}), f'commented on #{a["id"]}')
		self.assertIn(f'related:#{b["id"]}', await self.mcp('link_tasks', {'id': a['id'], 'other': b['id'], 'kind': 'related'}))
		self.assertNotIn('related', await self.mcp('link_tasks', {'id': a['id'], 'other': b['id'], 'kind': 'related', 'remove': True}))
		self.assertIn('type: ', await self.mcp('manage_labels'))
		self.assertIn('madeup', await self.mcp('manage_labels', {'create': 'type:madeup'}))
		self.assertNotIn('madeup', await self.mcp('manage_labels', {'delete': 'type:madeup'}))
		self.assertEqual(await self.mcp('list_notifications'), 'no unread notifications')
		async with kanban.connect() as db:
			await db.execute("INSERT INTO notifications (user_id, task_id, kind, actor, text, created) VALUES (?, ?, 'mention', 'bob', 'bob mentioned you', ?)", (ann['id'], a['id'], kanban.now()))
		self.assertIn('bob mentioned you: a', await self.mcp('list_notifications', {'read': True}))
		self.assertEqual(await self.mcp('list_notifications'), 'no unread notifications')


	async def test_delete_and_restore(self):
		'''delete_task trashes a task, restore_task brings it back, and delete_project removes only empty projects.'''

		t = await self.task('A', 'x')
		self.assertIn('restore_task within 30 days', await self.mcp('delete_task', {'task': t['id']}))
		self.assertIn('x', await self.mcp('restore_task', {'id': t['id']}))
		with self.assertRaises(ToolError):
			await self.mcp('restore_task', {'id': t['id']})
		with self.assertRaises(ToolError):
			await self.mcp('delete_project', {'project': 'A'})
		await kanban.project_save('Empty')
		self.assertEqual(await self.mcp('delete_project', {'project': 'Empty'}), 'deleted Empty')


	async def test_acts_as_token_user(self):
		'''Tools only see what the token's user can see.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		t = await self.task('Ann', 'secret')
		self.act(bob)
		self.assertEqual(await self.mcp('list_tasks', {'status': 'all'}), 'no matching tasks')
		with self.assertRaises(ToolError):
			await self.mcp('get_task', {'ids': [t['id']]})
		with self.assertRaises(ToolError):
			await self.mcp('save_task', {'id': t['id'], 'title': 'pwned'})
		self.act(ann)
		await accounts.share_add(t['project_id'], 'viewer', 'bob')
		self.act(bob)
		self.assertIn('secret', await self.mcp('get_task', {'ids': [t['id']]}))



if __name__ == '__main__':
	unittest.main()
