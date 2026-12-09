#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/test_kanban.py

import os
import unittest

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from kanopy import accounts
from kanopy import database
from kanopy import kanban

from .base import Base, POSTGRES


class TestAttachments(Base):
	'''File attachments.'''

	async def test_add_get_delete(self):
		'''An attachment round-trips its bytes and is logged in history.'''

		t = await self.task()
		t = await kanban.attachment_add(t['id'], 'notes.txt', 'text/plain', b'hello')
		row = await kanban.attachment_get(t['attachments'][0]['id'])
		self.assertEqual(bytes(row['data']), b'hello')
		self.assertEqual(row['mime'], 'text/plain')
		t = await kanban.attachment_delete(row['id'])
		self.assertEqual(t['attachments'], [])
		self.assertEqual([h['field'] for h in t['history']][:2], ['attachment', 'attachment'])


	async def test_unsafe_mime_is_neutered(self):
		'''HTML, SVG and other active types are stored as application/octet-stream.'''

		t = await self.task()
		for mime in ('text/html', 'image/svg+xml', 'application/javascript'):
			t = await kanban.attachment_add(t['id'], 'x', mime, b'<script>')
		self.assertEqual({a['mime'] for a in t['attachments']}, {'application/octet-stream'})


	async def test_name_is_stripped_to_basename(self):
		'''A path in the file name is reduced to its last part.'''

		t = await kanban.attachment_add((await self.task())['id'], '../../etc/passwd', 'text/plain', b'x')
		self.assertEqual(t['attachments'][0]['name'], 'passwd')


	async def test_size_limit(self):
		'''Files over MAX_FILE are refused.'''

		old, kanban.MAX_FILE = kanban.MAX_FILE, 4
		try:
			with self.assertRaises(ValueError):
				await kanban.attachment_add((await self.task())['id'], 'big', 'text/plain', b'12345')
		finally:
			kanban.MAX_FILE = old


class TestBackup(Base):
	'''Daily database backups.'''

	@unittest.skipIf(POSTGRES, 'PostgreSQL is backed up with its own tools')
	async def test_backup_written_and_pruned(self):
		'''Today's backup is written once and only the newest KEEP are kept.'''

		kanban.BACKUPS.mkdir()
		for day in range(1, 5):
			(kanban.BACKUPS / f'kanban-2000-01-0{day}.db').write_bytes(b'')
		(kanban.BACKUPS / 'kanban-2000-01-01.db-wal').write_bytes(b'')
		await kanban.backup()
		names = sorted(p.name for p in kanban.BACKUPS.iterdir())
		self.assertEqual(len(names), kanban.KEEP)
		self.assertIn(f'kanban-{datetime.now().strftime("%Y-%m-%d")}.db', names)
		self.assertFalse(any('-wal' in n for n in names))


class TestBulkAndReorder(Base):
	'''Bulk changes and column ordering.'''

	async def test_bulk_status_labels_delete(self):
		'''Bulk moves, labels and trashes many tasks in one go.'''

		a, b = await self.task(title='a'), await self.task(title='b')
		self.assertEqual(await kanban.bulk([a['id'], b['id']], {'status': 'doing', 'add_label': 'host:pi'}), 2)
		self.assertEqual({(await kanban.task(i))['status'] for i in (a['id'], b['id'])}, {'doing'})
		self.assertEqual((await kanban.task(a['id']))['labels'], ['host:pi'])
		await kanban.bulk([a['id']], {'remove_label': 'host:pi'})
		self.assertEqual((await kanban.task(a['id']))['labels'], [])
		await kanban.bulk([a['id'], b['id']], {'delete': True})
		self.assertEqual(len(await kanban.trash_list()), 2)
		with self.assertRaises(ValueError):
			await kanban.bulk([], {'status': 'done'})


	async def test_done_limit(self):
		'''done_limit keeps every open task and only the newest finished ones.'''

		open_ = await self.task(title='open')
		done  = [await self.task(title=f'd{i}') for i in range(3)]
		for i, t in enumerate(done):
			await kanban.task_update(t['id'], {'status': 'done'})
			async with kanban.connect() as db:
				await db.execute('UPDATE tasks SET done_at = ? WHERE id = ?', (f'2030-01-0{i + 1}', t['id']))
		got = {t['id'] for t in await kanban.tasks(done_limit=2)}
		self.assertEqual(got, {open_['id'], done[2]['id'], done[1]['id']})
		self.assertEqual(len(await kanban.tasks(done_limit=0)), 1)


	async def test_reorder(self):
		'''Reorder sets column order and moves cards into the column.'''

		a, b, c = ([await self.task(title=n) for n in 'abc'])
		await kanban.reorder('doing', [c['id'], a['id']])
		doing = [t['id'] for t in await kanban.tasks() if t['status'] == 'doing']
		self.assertEqual(doing, [c['id'], a['id']])
		self.assertEqual((await kanban.task(b['id']))['status'], 'todo')
		with self.assertRaises(ValueError):
			await kanban.reorder('nope', [a['id']])


	async def test_reorder_within_column_keeps_hidden_cards(self):
		'''Cards not in the visible list (filtered out, other projects) keep their slot.'''

		a, b, c = ([await self.task(title=n, status='doing') for n in 'abc'])
		await kanban.reorder('doing', [c['id'], a['id']])
		self.assertEqual([t['id'] for t in await kanban.tasks() if t['status'] == 'doing'], [c['id'], b['id'], a['id']])


	async def test_reorder_around_view_only_cards(self):
		'''View-only cards in a column stay put instead of blocking the reorder, and cannot be dragged to another column.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		v = await self.task('Seen', 'v')
		a, b = await self.task('Shared', 'a'), await self.task('Shared', 'b')
		await accounts.share_add(v['project_id'], 'viewer', 'bob')
		await accounts.share_add(a['project_id'], 'editor', 'bob')
		self.act(bob)
		await kanban.reorder('todo', [b['id'], v['id'], a['id']])
		self.assertEqual([t['id'] for t in await kanban.tasks() if t['status'] == 'todo'], [v['id'], b['id'], a['id']])
		with self.assertRaises(PermissionError):
			await kanban.reorder('doing', [v['id']])


	async def test_reorder_into_filled_column(self):
		'''A card dropped at the top of a column that already has cards stays at the top.'''

		a, b = ([await self.task(title=n, status='doing') for n in 'ab'])
		c = await self.task(title='c')
		await kanban.reorder('doing', [c['id'], a['id'], b['id']])
		self.assertEqual([t['id'] for t in await kanban.tasks() if t['status'] == 'doing'], [c['id'], a['id'], b['id']])


class TestHistory(Base):
	'''Task history and project activity.'''

	async def test_moves_hide_private_projects(self):
		'''A task moved out of a private project does not name that project to people who cannot see it.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		t = await self.task('Secret', 'x')
		shared = (await kanban.project_save('Shared'))['id']
		await accounts.share_add(shared, 'editor', 'bob')
		await kanban.task_update(t['id'], {'project_id': shared})

		async def move():
			return next(e for e in (await kanban.task(t['id']))['history'] if e['field'] == 'project')

		self.assertEqual(((await move())['old'], (await move())['new']), ('Secret', 'Shared'))
		self.act(bob)
		self.assertEqual(((await move())['old'], (await move())['new']), ('a private project', 'Shared'))
		self.assertEqual(next(e for e in await kanban.activity(shared) if e['field'] == 'project')['old'], 'a private project')


	async def test_changes_are_recorded_with_actor_and_agent(self):
		'''Each field change is an event naming the user and the MCP agent.'''

		u = await self.user('ann', admin=True)
		self.act(u)
		kanban.AGENT.set('claude')
		t = await self.task()
		await kanban.task_update(t['id'], {'title': 'renamed', 'priority': 3, 'due': '2030-01-02', 'status': 'doing'})
		fields = {h['field'] for h in (await kanban.task(t['id']))['history']}
		self.assertTrue({'created', 'title', 'priority', 'due', 'status'} <= fields)
		self.assertEqual({(h['actor'], h['agent']) for h in (await kanban.task(t['id']))['history']}, {('ann', 'claude')})


	async def test_unchanged_values_are_not_recorded(self):
		'''Saving a field with its current value adds no event.'''

		t = await self.task(priority=2)
		before = len((await kanban.task(t['id']))['history'])
		await kanban.task_update(t['id'], {'priority': 2, 'title': 'task'})
		self.assertEqual(len((await kanban.task(t['id']))['history']), before)


	async def test_description_versions(self):
		'''Each description change keeps the text it replaced, for the newest VERSIONS changes only.'''

		old, kanban.VERSIONS = kanban.VERSIONS, 2
		try:
			t = await self.task(description='v0')
			for v in range(1, 5):
				await kanban.task_update(t['id'], {'description': f'v{v}'})
			await kanban.task_update(t['id'], {'title': 'renamed'})
			olds = [h['old'] for h in (await kanban.task(t['id']))['history'] if h['field'] == 'description']
			self.assertEqual(olds, ['v3', 'v2', None, None])
			self.assertTrue(all(h['id'] for h in (await kanban.task(t['id']))['history']))
		finally:
			kanban.VERSIONS = old


	async def test_history_is_capped(self):
		'''Only the newest HISTORY events are kept per task.'''

		old, kanban.HISTORY = kanban.HISTORY, 3
		try:
			t = await self.task()
			for p in range(1, 6):
				await kanban.task_update(t['id'], {'priority': p})
			hist = (await kanban.task(t['id']))['history']
			self.assertEqual(len(hist), 3)
			self.assertEqual(hist[0]['new'], '5')
		finally:
			kanban.HISTORY = old


	async def test_activity_covers_subprojects_and_pages(self):
		'''Project activity includes sub-projects and pages with before.'''

		a = await self.task('Work', 'a')
		b = await self.task('Work/sub', 'b')
		await self.task('Other', 'c')
		pid    = next(p['id'] for p in await kanban.projects() if p['path'] == 'Work')
		events = await kanban.activity(pid)
		self.assertEqual({e['task_id'] for e in events}, {a['id'], b['id']})
		older = await kanban.activity(pid, before=events[0]['id'])
		self.assertEqual(len(older), len(events) - 1)


class TestLabels(Base):
	'''Global and personal labels.'''

	async def test_new_label_on_task_is_personal(self):
		'''A label typed onto a task by a user becomes that user's personal label.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		await self.task(labels=['host:pi'])
		self.assertEqual([(l['name'], l['global']) for l in await kanban.labels() if l['name'] == 'host:pi'], [('host:pi', False)])
		self.act(bob)
		self.assertNotIn('host:pi', [l['name'] for l in await kanban.labels()])


	async def test_label_length(self):
		'''Label names over LABEL_MAX characters are refused on tasks and on rename.'''

		await self.task(labels=['host:' + 'x' * 59])
		with self.assertRaises(ValueError):
			await self.task(labels=['host:' + 'x' * 60])
		with self.assertRaises(ValueError):
			kanban.valid_label('host:' + 'y' * 60)


	async def test_global_label_absorbs_personal(self):
		'''Creating a global label folds same-named personal labels into it.'''

		ann = await self.user('ann')
		self.act(ann)
		t = await self.task(labels=['host:pi'])
		self.act(None)
		await kanban.label_create('host:pi', glob=True)
		self.act(ann)
		self.assertEqual([(l['name'], l['global'], l['count']) for l in await kanban.labels() if l['name'] == 'host:pi'], [('host:pi', True, 1)])
		self.assertEqual((await kanban.task(t['id']))['labels'], ['host:pi'])


	async def test_global_needs_admin(self):
		'''Only admins create, rename or delete global labels.'''

		self.act(await self.user('ann'))
		with self.assertRaises(PermissionError):
			await kanban.label_create('type:new', glob=True)
		with self.assertRaises(PermissionError):
			await kanban.label_delete('type:bug')
		with self.assertRaises(PermissionError):
			await kanban.label_update('type:bug', color='#000000')


	async def test_rename_merges_and_recolor(self):
		'''Renaming onto an existing label merges the tasks; colors must be #rrggbb.'''

		t1 = await self.task(labels=['host:a'])
		t2 = await self.task(labels=['host:b'])
		await kanban.label_update('host:a', new_name='host:b')
		self.assertEqual((await kanban.task(t1['id']))['labels'], ['host:b'])
		self.assertEqual((await kanban.task(t2['id']))['labels'], ['host:b'])
		await kanban.label_update('host:b', color='#ABCDEF')
		self.assertEqual(next(l['color'] for l in await kanban.labels() if l['name'] == 'host:b'), '#abcdef')
		with self.assertRaises(ValueError):
			await kanban.label_update('host:b', color='red')


	async def test_personal_rename_and_errors(self):
		'''A personal label renames in place; unknown labels and bad colors are refused.'''

		self.act(await self.user('ann'))
		t = await self.task(labels=['host:old'])
		await kanban.label_update('host:old', new_name='host:new')
		self.assertEqual((await kanban.task(t['id']))['labels'], ['host:new'])
		with self.assertRaises(LookupError):
			await kanban.label_update('host:ghost', color='#000000')
		with self.assertRaises(ValueError):
			await kanban.label_create('host:x', color='nope')


	async def test_delete_removes_from_tasks(self):
		'''Deleting a label removes it from every task.'''

		t = await self.task(labels=['host:pi'])
		await kanban.label_delete('host:pi')
		self.assertEqual((await kanban.task(t['id']))['labels'], [])


	def test_invalid_names(self):
		'''Labels must look like namespace:value.'''

		for bad in ('nocolon', 'Host:PI!', ':x', 'host:'):
			with self.assertRaises(ValueError):
				kanban.valid_label(bad)
		self.assertEqual(kanban.valid_label(' Host:Pi '), 'host:pi')


	async def test_duplicate_create(self):
		'''Creating an existing label fails.'''

		with self.assertRaises(ValueError):
			await kanban.label_create('type:bug')


	async def test_fresh_install_types(self):
		'''A fresh database has the default type: labels as globals.'''

		names = {l['name'] for l in await kanban.labels() if l['global']}
		self.assertEqual(names, {'type:' + t for t in kanban.TYPES})


class TestLinks(Base):
	'''Task relations.'''

	async def test_link_both_directions(self):
		'''A link is stored with its inverse on the other task, and removed from both.'''

		a, b = await self.task(title='a'), await self.task(title='b')
		await kanban.link_add(a['id'], 'blocked', b['id'])
		self.assertEqual([(l['kind'], l['id']) for l in (await kanban.task(a['id']))['links']], [('blocked', b['id'])])
		self.assertEqual([(l['kind'], l['id']) for l in (await kanban.task(b['id']))['links']], [('blocking', a['id'])])
		await kanban.link_remove(b['id'], 'blocking', a['id'])
		self.assertEqual((await kanban.task(a['id']))['links'], [])
		self.assertEqual((await kanban.task(b['id']))['links'], [])


	def test_every_kind_has_an_inverse(self):
		'''INVERSE is symmetric.'''

		for kind, inverse in kanban.INVERSE.items():
			self.assertEqual(kanban.INVERSE[inverse], kind)


	async def test_bad_links(self):
		'''Self links and unknown kinds are refused.'''

		a, b = await self.task(), await self.task()
		with self.assertRaises(ValueError):
			await kanban.link_add(a['id'], 'blocked', a['id'])
		with self.assertRaises(ValueError):
			await kanban.link_add(a['id'], 'likes', b['id'])


	async def test_hidden_links(self):
		'''Links to tasks in projects the user cannot see are hidden.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		mine = await self.task('Ann', 'mine')
		self.act(bob)
		theirs = await self.task('Bob', 'theirs')
		self.act(None)
		await kanban.link_add(theirs['id'], 'related', mine['id'])
		self.act(bob)
		self.assertEqual((await kanban.task(theirs['id']))['links'], [])


	async def test_links_need_edit_on_both(self):
		'''A viewer cannot add or remove links on a task they can only see.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		seen = await self.task('Ann', 'seen')
		await accounts.share_add(seen['project_id'], 'viewer', 'bob')
		self.act(bob)
		mine = await self.task('Bob', 'mine')
		with self.assertRaises(PermissionError):
			await kanban.link_add(mine['id'], 'blocking', seen['id'])
		self.act(None)
		await kanban.link_add(mine['id'], 'blocking', seen['id'])
		self.act(bob)
		with self.assertRaises(PermissionError):
			await kanban.link_remove(mine['id'], 'blocking', seen['id'])


class TestPermissions(Base):
	'''Ownership, shares, teams and roles.'''

	async def asyncSetUp(self):
		'''Ann owns Ann/sub with a task; Bob starts with no access.'''

		await super().asyncSetUp()
		self.ann, self.bob = await self.user('ann'), await self.user('bob')
		self.act(self.ann)
		self.t   = await self.task('Ann/sub', 'secret')
		self.pid = next(p['id'] for p in await kanban.projects() if p['path'] == 'Ann')
		self.sub = next(p['id'] for p in await kanban.projects() if p['path'] == 'Ann/sub')


	@unittest.skipIf(POSTGRES, 'file permissions are an SQLite matter')
	@unittest.skipIf(os.name == 'nt', 'Windows has no Unix permission bits')
	async def test_owner_only_files(self):
		'''The data folder, database and backups are readable only by kanopy's own user.'''

		await kanban.backup()
		folder = Path(kanban.DATABASE).parent
		for path in (folder, Path(kanban.DATABASE), *kanban.BACKUPS.iterdir()):
			self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600, path)


	async def test_length_caps(self):
		'''Project names, titles, descriptions, comments, folders and file names over their limit are refused, and nothing is written.'''

		for call in (lambda: kanban.project_save('Ann/' + 'p' * 65), lambda: kanban.project_save('Ann', self.pid, description='d' * 10_001), lambda: kanban.project_save('Ann', self.pid, folder='~/' + 'f' * 254),
			lambda: kanban.task_create({'project_id': self.pid, 'title': 't' * 201}), lambda: kanban.task_update(self.t['id'], {'description': 'd' * 100_001}),
			lambda: kanban.comment_add(self.t['id'], 'ann', 'c' * 20_001), lambda: kanban.attachment_add(self.t['id'], 'n' * 256, 'text/plain', b'x')):
			with self.assertRaisesRegex(ValueError, 'characters'):
				await call()
		await kanban.project_save('Ann/' + 'p' * 64)
		self.assertIn('Ann/' + 'p' * 64, [p['path'] for p in await kanban.projects()])
		self.assertNotIn('d' * 100, (await kanban.task(self.t['id']))['description'])


	async def test_export(self):
		'''Export holds only what the user can see: a shared sub-project without its parent, its tasks with comments, and no links to hidden tasks.'''

		hidden = await self.task('Ann', 'parent task')
		await kanban.link_add(self.t['id'], 'blocked', hidden['id'])
		await kanban.comment_add(self.t['id'], 'ann', 'note')
		await accounts.share_add(self.sub, 'viewer', 'bob')
		self.assertEqual(len((await kanban.export())['tasks']), 2)
		self.act(self.bob)
		data = await kanban.export()
		self.assertEqual([p['path'] for p in data['projects']], ['Ann/sub'])
		self.assertEqual([(t['title'], t['comments'][0]['body'], t['links']) for t in data['tasks']], [('secret', 'note', [])])
		self.assertEqual((await kanban.export(self.sub))['projects'][0]['id'], self.sub)
		with self.assertRaises(PermissionError):
			await kanban.export(self.pid)
		stats = await kanban.export_stats()
		self.assertEqual((stats['projects'], stats['tasks'], stats['comments']), (1, 1, 1))


	async def test_no_access(self):
		'''A user sees nothing of a project not shared with them.'''

		self.act(self.bob)
		self.assertEqual(await kanban.projects(), [])
		self.assertEqual(await kanban.tasks(), [])
		self.assertEqual(await kanban.search('secret'), [])
		with self.assertRaises(PermissionError):
			await kanban.task(self.t['id'])
		with self.assertRaises(PermissionError):
			await kanban.tasks(self.pid)


	async def test_viewer(self):
		'''A viewer reads but cannot change tasks.'''

		await accounts.share_add(self.pid, 'viewer', 'bob')
		self.act(self.bob)
		self.assertEqual((await kanban.task(self.t['id']))['title'], 'secret')
		for write in (lambda: kanban.task_update(self.t['id'], {'title': 'x'}), lambda: kanban.comment_add(self.t['id'], 'bob', 'hi'), lambda: kanban.task_delete(self.t['id']), lambda: kanban.task_create({'project_id': self.sub, 'title': 'x'})):
			with self.assertRaises(PermissionError):
				await write()


	async def test_share_inherits_to_subprojects(self):
		'''A share on a parent covers its sub-projects.'''

		await accounts.share_add(self.pid, 'editor', 'bob')
		self.act(self.bob)
		self.assertEqual((await kanban.task_update(self.t['id'], {'title': 'edited'}))['title'], 'edited')
		async with kanban.connect() as db:
			self.assertEqual((await kanban.levels(db))[self.sub], kanban.EDIT)


	async def test_editor_cannot_manage(self):
		'''An editor cannot rename, share or delete the project.'''

		await accounts.share_add(self.pid, 'editor', 'bob')
		self.act(self.bob)
		with self.assertRaises(PermissionError):
			await kanban.project_save('Renamed', self.pid)
		with self.assertRaises(PermissionError):
			await accounts.share_add(self.pid, 'viewer', 'ann')


	async def test_manager_cannot_delete(self):
		'''Managers edit and share, but only the owner deletes.'''

		await accounts.share_add(self.pid, 'manager', 'bob')
		self.act(self.bob)
		await kanban.project_save('Ann', self.pid, description='by bob')
		self.act(self.ann)
		empty = (await kanban.project_save('Ann/empty'))['id']
		self.act(self.bob)
		with self.assertRaises(PermissionError):
			await kanban.project_delete(empty)


	async def test_order_hides_unseen_projects(self):
		'''Reordering with a project you cannot see answers as if it did not exist, never with its title.'''

		self.act(self.bob)
		mine = (await kanban.project_save('Bob'))['id']
		for parent in (mine, None):
			with self.assertRaises(LookupError) as caught:
				await kanban.project_order(parent, [self.sub])
			self.assertEqual(str(caught.exception), f'project {self.sub} not found')


	async def test_manager_cannot_take_by_moving(self):
		'''A manager cannot move a shared project under their own tree, by drag or by path, but can still move it within the owner's tree.'''

		await accounts.share_add(self.pid, 'manager', 'bob')
		self.act(self.bob)
		mine = (await kanban.project_save('Bob'))['id']
		with self.assertRaises(PermissionError):
			await kanban.project_order(mine, [self.sub])
		with self.assertRaises(PermissionError):
			await kanban.project_save('Bob/sub', self.sub)
		with self.assertRaises(PermissionError):
			await kanban.project_save('Bob/new/sub', self.sub)
		other = (await kanban.project_save('Ann/other'))['id']
		await kanban.project_order(other, [self.sub])
		self.act(self.ann)
		self.assertEqual(next(p['path'] for p in await kanban.projects() if p['id'] == self.sub), 'Ann/other/sub')


	async def test_team_share(self):
		'''Sharing with a team gives its members access.'''

		await accounts.team_create(self.ann, 'crew')
		team = (await accounts.teams(self.ann))[0]['id']
		await accounts.team_member_add(self.ann, team, 'bob')
		await accounts.share_add(self.pid, 'viewer', team='crew')
		self.assertEqual((await accounts.teams(self.ann))[0]['projects'], [self.pid])
		self.act(self.bob)
		self.assertEqual((await kanban.task(self.t['id']))['title'], 'secret')


	async def test_tree_shows_parent_without_access(self):
		'''Sharing only a sub-project shows its parent in the tree with role 0, no counts and none of its details.'''

		await kanban.project_save('Ann', project_id=self.pid, description='private notes', folder='~/dev/secret')
		await accounts.share_add(self.sub, 'viewer', 'bob')
		self.act(self.bob)
		rows = {p['path']: p for p in await kanban.projects()}
		self.assertEqual(rows['Ann']['role'], 0)
		self.assertEqual(rows['Ann']['open'], 0)
		self.assertEqual((rows['Ann']['description'], rows['Ann']['folder'], rows['Ann']['owner_id']), ('', '', None))
		self.assertEqual(rows['Ann/sub']['role'], kanban.VIEW)


	async def test_assignee_needs_access(self):
		'''Assigning someone without access to the project is refused, with the same message as a username that does not exist.'''

		errors = []
		for name in ('bob', 'nobody'):
			with self.assertRaises(ValueError) as caught:
				await kanban.task_update(self.t['id'], {'assignees': [name]})
			errors.append(str(caught.exception).replace(name, 'X'))
		self.assertEqual(errors[0], errors[1])
		await accounts.share_add(self.pid, 'viewer', 'bob')
		self.assertEqual((await kanban.task_update(self.t['id'], {'assignees': ['@Bob']}))['assignees'], ['bob'])


	async def test_admin_sees_only_own_shared_and_ownerless(self):
		'''Admins see their own projects, ones shared with them and the board's ownerless ones (like the first Inbox), never other people's private projects; the system sees everything.'''

		root = await self.user('root', admin=True)
		self.act(root)
		paths = [p['path'] for p in await kanban.projects()]
		self.assertNotIn('Ann/sub', paths)
		self.assertIn('Inbox', paths)
		self.act(None)
		await accounts.share_add(next(p['id'] for p in await kanban.projects() if p['path'] == 'Ann'), 'viewer', 'root')
		self.act(root)
		self.assertIn('Ann/sub', [p['path'] for p in await kanban.projects()])
		self.act(self.bob)
		await kanban.project_save('Bobs')
		key = (await accounts.token_create(root, 'claude'))['token'] # an admin's token gets no more than the admin
		self.act(await accounts.user_by_token(key))
		paths = [p['path'] for p in await kanban.projects()]
		self.assertNotIn('Bobs', paths)
		self.assertIn('Inbox', paths)
		self.act(None)
		async with kanban.connect() as db:
			self.assertIsNone(await kanban.levels(db))


class TestProjects(Base):
	'''Project tree.'''

	async def test_top_level_names_are_per_person(self):
		'''Two people can each have a private Life; paths resolve to their own, scopes never mix, and nothing reveals the other.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		a_life = (await kanban.project_save('Life/garden'))['id']
		a_task = await self.task('Life/garden', 'ann weeds')
		self.act(bob)
		b_life = (await kanban.project_save('Life'))['id'] # no "already exists" for a name bob cannot see
		await kanban.project_save('Life/gym')
		b_task = await self.task('Life/gym', 'bob lifts')
		self.assertNotEqual(b_life, a_life)
		self.assertEqual([t['id'] for t in await kanban.tasks(next(p['id'] for p in await kanban.projects() if p['path'] == 'Life'))], [b_task['id']])
		with self.assertRaises(ValueError):
			await kanban.project_save('Life') # his own name is still unique for him
		self.act(ann)
		ann_life = next(p['id'] for p in await kanban.projects() if p['path'] == 'Life')
		self.assertEqual([t['id'] for t in await kanban.tasks(ann_life)], [a_task['id']])
		beds = (await kanban.project_save('Life/garden/beds'))['id']
		async with kanban.connect() as db:
			self.assertIn(beds, await kanban.subtree(db, ann_life))


	async def test_owner_names_stay_unique(self):
		'''A manager renaming someone's project never gives its owner two roots with the same name.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		await kanban.project_save('Life')
		team = (await kanban.project_save('Team'))['id']
		await accounts.share_add(team, 'manager', 'bob')
		self.act(bob)
		with self.assertRaises(ValueError):
			await kanban.project_save('Life', project_id=team) # ann already has a Life


	async def test_shared_top_level_resolves_by_name(self):
		'''A project shared with someone is reached by its name when they have none of their own, over MCP too.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		team = (await kanban.project_save('Team'))['id']
		await accounts.share_add(team, 'editor', 'bob')
		self.act(bob)
		self.assertIn('[Team]', await self.mcp('save_task', {'project': 'Team', 'title': 'from bob'}))
		self.assertEqual((await kanban.tasks(team))[0]['title'], 'from bob')



	async def test_create_path_makes_parents(self):
		'''A slash path creates any missing parents.'''

		await kanban.project_save('A/B/C')
		self.assertEqual([p['path'] for p in await kanban.projects() if p['path'].startswith('A')], ['A', 'A/B', 'A/B/C'])


	async def test_rename_and_move(self):
		'''Saving a new path renames and re-parents a project, keeping its children.'''

		pid = (await kanban.project_save('A/B'))['id']
		await kanban.project_save('A/B/C')
		await kanban.project_save('X/Y', pid)
		paths = {p['path'] for p in await kanban.projects()}
		self.assertTrue({'X/Y', 'X/Y/C'} <= paths)
		self.assertNotIn('A/B', paths)


	async def test_cannot_move_into_itself(self):
		'''A project cannot become its own descendant.'''

		pid = (await kanban.project_save('A'))['id']
		await kanban.project_save('A/B')
		with self.assertRaises(ValueError):
			await kanban.project_save('A/B/A', pid)
		child = next(p['id'] for p in await kanban.projects() if p['path'] == 'A/B')
		with self.assertRaises(ValueError):
			await kanban.project_order(child, [pid])


	async def test_depth_limit(self):
		'''Projects nest at most MAX_DEPTH levels, whether made by path or by moving a tree under another.'''

		deep = '/'.join(['d'] * kanban.MAX_DEPTH)
		await kanban.project_save(deep)
		with self.assertRaises(ValueError):
			await kanban.project_save(deep + '/one-more')
		top = (await kanban.project_save('T'))['id']
		await kanban.project_save('T/child')
		leaf = next(p['id'] for p in await kanban.projects() if p['path'] == deep)
		with self.assertRaises(ValueError): # T and its child would land at levels 17 and 18
			await kanban.project_save(deep + '/T', top)
		with self.assertRaises(ValueError):
			await kanban.project_order(leaf, [top])


	async def test_path_clash(self):
		'''Two projects cannot share a path.'''

		await kanban.project_save('A')
		with self.assertRaises(ValueError):
			await kanban.project_save('A')
		pid = (await kanban.project_save('B'))['id']
		with self.assertRaises(ValueError):
			await kanban.project_save('A', pid)


	async def test_fields(self):
		'''Description, archived, color and folder are stored and validated.'''

		self.act(await self.user('ann'))
		pid = (await kanban.project_save('A', description='  desc  ', folder='~/code/a/'))['id']
		await kanban.project_save(None, pid, archived=True, color='#AABBCC')
		row = next(p for p in await kanban.projects() if p['id'] == pid)
		self.assertEqual((row['description'], row['folder'], row['archived'], row['color']), ('desc', '~/code/a', 1, '#aabbcc'))
		with self.assertRaises(ValueError):
			await kanban.project_save(None, pid, folder='relative/path')
		with self.assertRaises(ValueError):
			await kanban.project_save(None, pid, color='blue')
		with self.assertRaises(ValueError):
			await kanban.project_save('')


	async def test_creator_and_people(self):
		'''A task keeps who made it (and through which agent); a card lists its maker, assignees and commenters, newest commenter first, at most 10.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		await accounts.share_add((await kanban.project_save('Ann'))['id'], 'editor', 'bob')
		kanban.AGENT.set('claude')
		t = await self.task('Ann', 'made by an agent', assignees=['bob'])
		kanban.AGENT.set(None)
		got = await kanban.task(t['id'])
		self.assertEqual((got['created_by'], got['created_agent']), ('ann', 'claude'))
		await kanban.comment_add(t['id'], 'claude (bob)', 'first')
		for i in range(12):
			await self.user(f'u{i}')
			await kanban.comment_add(t['id'], f'u{i}', 'hi')
		card = next(c for c in await kanban.tasks() if c['id'] == t['id'])
		self.assertEqual(card['people'][:4], ['ann', 'bob', 'u11', 'u10'])
		async with kanban.connect() as db: # older versions let agents comment without a person: on upgrade they fall under the token's user, or the project's owner
			await db.execute("UPDATE comments SET author = 'claude' WHERE body = 'first'")
			await db.execute("UPDATE task_events SET actor = 'bob', agent = 'claude' WHERE id = (SELECT MIN(id) FROM task_events WHERE field = 'comment')")
			await db.execute("INSERT INTO comments (task_id, author, body, created) VALUES (?, 'claude', 'no history', '2026-01-01T00:00:00+00:00')", (t['id'],))
			await db.execute("UPDATE comments SET author = 'gone' WHERE body = 'hi' AND author = 'u0'")
			await db.execute("UPDATE task_events SET actor = 'gone', agent = NULL WHERE field = 'comment' AND actor = 'u0'")
		await kanban.init()
		authors = {c['body'] + c['author'] for c in (await kanban.task(t['id']))['comments']}
		self.assertLessEqual({'firstclaude (bob)', 'no historyclaude (ann)', 'higone'}, authors)
		self.assertEqual(len(card['people']), 10)
		async with kanban.connect() as db: # a board from before creators were stored takes them from history
			await db.execute('ALTER TABLE tasks DROP COLUMN created_agent')
			await db.execute('ALTER TABLE tasks DROP COLUMN created_by')
		await kanban.init()
		self.assertEqual(((await kanban.task(t['id']))['created_by'], (await kanban.task(t['id']))['created_agent']), ('ann', 'claude'))
		mine = await self.task('Private', 'only ann sees this') # a project nobody else can see shows no faces: they would all be ann's
		self.assertEqual(next(c for c in await kanban.tasks() if c['id'] == mine['id'])['people'], [])
		async with kanban.connect() as db: # with nothing in its history either, a task falls under its project's owner
			await db.execute("UPDATE tasks SET created_by = '' WHERE id = ?", (mine['id'],))
		await kanban.init()
		self.assertEqual((await kanban.task(mine['id']))['created_by'], 'ann')


	async def test_folder_moves_to_its_people(self):
		'''A board from before 1.8.9 gives each project's single folder to its owner, or to every admin when it has no owner, and drops the old column.'''

		ann, root = await self.user('ann'), await self.user('root', admin=True)
		self.act(ann)
		owned = (await kanban.project_save('Ann/sub'))['id']
		self.act(None)
		board = (await kanban.project_save('Board'))['id']
		async with kanban.connect() as db:
			await db.execute("ALTER TABLE projects ADD COLUMN folder TEXT NOT NULL DEFAULT ''")
			await db.execute("UPDATE projects SET folder = '~/ann' WHERE id = ?", (owned,))
			await db.execute("UPDATE projects SET folder = '~/board' WHERE id = ?", (board,))
		await kanban.init()
		async with kanban.connect() as db:
			self.assertNotIn('folder', await database.columns(db, 'projects'))
			self.assertEqual(sorted(tuple(r) for r in await db.execute('SELECT project_id, user_id, folder FROM project_folders')), sorted([(owned, ann['id'], '~/ann'), (board, root['id'], '~/board')]))


	async def test_delete_rules(self):
		'''Only an empty project with no sub-projects can be deleted.'''

		await self.task('A', 'x')
		await kanban.project_save('B/C')
		a = next(p['id'] for p in await kanban.projects() if p['path'] == 'A')
		b = next(p['id'] for p in await kanban.projects() if p['path'] == 'B')
		with self.assertRaises(ValueError):
			await kanban.project_delete(a)
		with self.assertRaises(ValueError):
			await kanban.project_delete(b)
		c = next(p['id'] for p in await kanban.projects() if p['path'] == 'B/C')
		await kanban.project_delete(c)
		self.assertNotIn('B/C', [p['path'] for p in await kanban.projects()])


	async def test_order(self):
		'''project_order sets sibling order and moves projects under a parent.'''

		a, b = (await kanban.project_save('A'))['id'], (await kanban.project_save('B'))['id']
		p = (await kanban.project_save('P'))['id']
		await kanban.project_order(p, [b, a])
		self.assertEqual([r['path'] for r in await kanban.projects() if r['path'].startswith('P/')], ['P/B', 'P/A'])


	async def test_order_rules(self):
		'''Moving needs manager rights and a free name under the new parent.'''

		await kanban.project_save('P/A')
		other = (await kanban.project_save('A'))['id']
		p     = next(r['id'] for r in await kanban.projects() if r['path'] == 'P')
		with self.assertRaises(ValueError):
			await kanban.project_order(p, [other])
		ann = await self.user('ann')
		await accounts.share_add(other, 'viewer', 'ann')
		self.act(ann)
		mine = (await kanban.project_save('Mine'))['id']
		with self.assertRaises(PermissionError):
			await kanban.project_order(mine, [other])
		await kanban.project_order(None, [mine, other]) # projects she cannot manage keep their place


	async def test_open_counts(self):
		'''open counts todo and doing tasks that are not archived.'''

		await self.task('A', 'one')
		await self.task('A', 'two', status='doing')
		await self.task('A', 'three', status='done')
		self.assertEqual(next(p['open'] for p in await kanban.projects() if p['path'] == 'A'), 2)


class TestRepeat(Base):
	'''Repeating tasks.'''

	def test_valid_repeat(self):
		'''Repeat rules normalize to a canonical form.'''

		cases = {'daily': 'daily', 'day': 'daily', 'every week': 'weekly', '1 month': 'monthly', 'every 2 weeks': 'every 2 weeks', '3 days': 'every 3 days', 'weekdays': 'mon,tue,wed,thu,fri', 'fri mon': 'mon,fri', 'Monday, wednesday': 'mon,wed', '': None}
		for text, want in cases.items():
			self.assertEqual(kanban.valid_repeat(text), want, text)
		for bad in ('0 days', '400 days', 'fortnightly', 'mo', 'every'):
			with self.assertRaises(ValueError, msg=bad):
				kanban.valid_repeat(bad)


	def test_next_month_end(self):
		'''Monthly from the 31st lands on the last day of short months and back on the 31st after.'''

		base = date(2026, 1, 31)
		self.assertEqual(kanban.repeat_next('monthly', base, base), date(2026, 2, 28))
		self.assertEqual(kanban.repeat_next('monthly', base, date(2026, 2, 28)), date(2026, 3, 31))
		self.assertEqual(kanban.repeat_next('yearly', date(2028, 2, 29), date(2028, 2, 29)), date(2029, 2, 28))


	def test_next_never_today_or_past(self):
		'''An overdue repeat skips to the first date after today.'''

		self.assertEqual(kanban.repeat_next('weekly', date(2026, 1, 1), date(2026, 1, 20)), date(2026, 1, 22))
		self.assertEqual(kanban.repeat_next('every 3 days', date(2026, 1, 1), date(2026, 1, 1)), date(2026, 1, 4))
		self.assertEqual(kanban.repeat_next('daily', date(2026, 1, 1), date(2026, 1, 5)), date(2026, 1, 6))


	def test_next_weekdays(self):
		'''Day lists pick the next listed weekday after today.'''

		friday = date(2026, 11, 20)
		self.assertEqual(friday.weekday(), 4)
		self.assertEqual(kanban.repeat_next('mon,tue,wed,thu,fri', friday, friday), date(2026, 11, 23))
		self.assertEqual(kanban.repeat_next('wed', friday, friday), date(2026, 11, 25))


	async def test_done_spawns_next(self):
		'''Marking a repeating task done makes an unticked todo copy with moved dates, labels, assignees and a precedes link.'''

		ann = await self.user('ann', admin=True)
		due = (date.today() - timedelta(days=1)).isoformat()
		t   = await self.task(description='- [x] step\n- [ ] other', due=due, remind_at=due + 'T08:30', repeat='daily', labels=['host:pi'], assignees=['ann'])
		await kanban.task_update(t['id'], {'status': 'done'})
		old = await kanban.task(t['id'])
		self.assertIsNone(old['repeat'])
		nxt = next(l['id'] for l in old['links'] if l['kind'] == 'precedes')
		new = await kanban.task(nxt)
		self.assertEqual((new['status'], new['repeat'], new['labels'], new['assignees']), ('todo', 'daily', ['host:pi'], ['ann']))
		self.assertEqual(new['description'], '- [ ] step\n- [ ] other')
		self.assertGreater(new['due'], date.today().isoformat() if new['due'] else '')
		self.assertEqual(new['remind_at'], new['due'] + 'T08:30')
		self.assertTrue(ann)


	async def test_dates_stored_padded(self):
		'''Unpadded due and reminder dates are stored zero-padded, so a repeating task can still be completed.'''

		t = await self.task(due='2027-1-5', remind_at='2027-1-5T9:5', repeat='weekly')
		got = await kanban.task(t['id'])
		self.assertEqual((got['due'], got['remind_at']), ('2027-01-05', '2027-01-05T09:05'))
		await kanban.task_update(t['id'], {'status': 'done'})
		self.assertEqual((await kanban.task(t['id']))['status'], 'done')


	async def test_created_done_repeats(self):
		'''A task made already done with a repeat rule spawns its next copy, labels and all.'''

		await self.task(title='water plants', due='2027-01-04', repeat='weekly', labels=['host:pi'], status='done')
		nxt = [x for x in await kanban.tasks() if x['title'] == 'water plants' and x['status'] == 'todo']
		self.assertEqual([(x['due'], x['labels']) for x in nxt], [('2027-01-11', ['host:pi'])])


	async def test_monthly_repeat_keeps_its_day(self):
		'''A monthly task due on the 31st lands on the 28th in February and back on the 31st in March.'''

		t = await self.task(title='rent', due='2027-01-31', repeat='monthly')
		dues = []
		for _ in range(2):
			await kanban.task_update(t['id'], {'status': 'done'})
			t = next(x for x in await kanban.tasks() if x['title'] == 'rent' and x['status'] == 'todo')
			dues.append(t['due'])
		self.assertEqual(dues, ['2027-02-28', '2027-03-31'])
		self.assertEqual((await kanban.repeat_dates('2027-04-01', '2027-05-31'))[t['id']], ['2027-04-30', '2027-05-31'])
		await kanban.task_update(t['id'], {'status': 'done'})
		t = next(x for x in await kanban.tasks() if x['title'] == 'rent' and x['status'] == 'todo')
		await kanban.task_update(t['id'], {'due': t['due'], 'remind_at': '2027-04-29T09:00'}) # an agent resending the same date, plus a reminder change
		await kanban.task_update(t['id'], {'status': 'done'})
		self.assertEqual(next(x for x in await kanban.tasks() if x['title'] == 'rent' and x['status'] == 'todo')['due'], '2027-05-31')


	async def test_overdue_repeat_projects_from_today(self):
		'''An overdue repeating task shows its upcoming copies only after today, not on the days it already missed.'''

		today = datetime.now(timezone.utc).date()
		t = await self.task(title='water', due=(today - timedelta(days=10)).isoformat(), repeat='daily')
		got = (await kanban.repeat_dates((today - timedelta(days=15)).isoformat(), (today + timedelta(days=2)).isoformat()))[t['id']]
		self.assertEqual(got, [(today + timedelta(days=1)).isoformat(), (today + timedelta(days=2)).isoformat()])
		self.assertEqual(kanban.repeat_next('daily', date(2000, 1, 1), today), today + timedelta(days=1)) # years overdue, still instant


	async def test_repeat_dates(self):
		'''Calendar projections list upcoming dates inside the window only.'''

		start = date.today() + timedelta(days=1)
		t     = await self.task(due=date.today().isoformat(), repeat='daily')
		dates = await kanban.repeat_dates(start.isoformat(), (start + timedelta(days=2)).isoformat())
		self.assertEqual(len(dates[t['id']]), 3)
		with self.assertRaises(ValueError):
			await kanban.repeat_dates('2026-01-01', '2026-06-01')
		with self.assertRaises(ValueError):
			await kanban.repeat_dates('bad', '2026-01-01')
		with self.assertRaises(ValueError):
			await kanban.repeat_dates('9999-12-01', '9999-12-31') # far-off windows are refused rather than computed
		later = date.today() + timedelta(days=4 * 365)
		self.assertEqual(len((await kanban.repeat_dates(later.isoformat(), (later + timedelta(days=2)).isoformat()))[t['id']]), 3)


class TestUpgrade(Base):
	"""Boards made by an older kanopy."""

	async def test_added_columns(self):
		"""A board from before a column existed gets it on the next start, keeping its data."""

		async with kanban.connect() as db:
			await db.execute("INSERT INTO teams (name, created, webhook) VALUES ('old', '2026-01-01', 'https://x.example/h')")
			if db.postgres:
				await db.execute('ALTER TABLE teams DROP COLUMN webhook_format')
			else:
				await db.executescript('ALTER TABLE teams DROP COLUMN webhook_format;')
		await kanban.init()
		async with kanban.connect() as db:
			self.assertIn('webhook_format', await database.columns(db, 'teams'))
			row = (await db.execute("SELECT webhook, webhook_format FROM teams WHERE name = 'old'")).fetchone()
		self.assertEqual((row['webhook'], row['webhook_format']), ('https://x.example/h', ''))


class TestSearch(Base):
	'''Task search.'''

	async def test_non_ascii_case(self):
		'''Search ignores case for non-English letters too.'''

		t = await self.task(title='Ärger mit Öl')
		self.assertEqual([h['id'] for h in await kanban.search('ärger')], [t['id']])
		self.assertEqual([h['id'] for h in await kanban.search('ÖL')], [t['id']])
		self.assertEqual([h['id'] for h in await kanban.search('MIT')], [t['id']]) # an ASCII word in text that is not


	async def test_words_and_snippets(self):
		'''Every word must appear somewhere; the snippet shows where it matched.'''

		t = await self.task(title='alpha', description='first line\nbeta gamma here')
		await kanban.comment_add(t['id'], 'x', 'delta in a comment')
		await self.task(title='alpha only')
		hits = await kanban.search('ALPHA beta')
		self.assertEqual([h['id'] for h in hits], [t['id']])
		self.assertEqual(hits[0]['where'], 'title') # any word in the title shows the title
		hits = await kanban.search('gamma BETA')
		self.assertEqual((hits[0]['where'], hits[0]['snippet']), ('description', 'beta gamma here'))
		self.assertEqual((await kanban.search('delta'))[0]['where'], 'comment')
		self.assertEqual((await kanban.search('alpha', fields=['title']))[0]['snippet'], '')
		self.assertEqual(await kanban.search('delta', fields=['title']), [])


	async def test_sorts(self):
		'''Results sort by priority, due date, id or updated time, done last.'''

		a = await self.task(title='x a', priority=1, due='2030-01-02')
		b = await self.task(title='x b', priority=5)
		c = await self.task(title='x c', due='2030-01-01', status='done')
		self.assertEqual([h['id'] for h in await kanban.search('x', sort='priority')][0], b['id'])
		self.assertEqual([h['id'] for h in await kanban.search('x', sort='due')], [c['id'], a['id'], b['id']])
		self.assertEqual([h['id'] for h in await kanban.search('x', sort='id')], [c['id'], b['id'], a['id']])
		self.assertEqual((await kanban.search('x'))[-1]['id'], c['id'])
		results, total = await kanban.search('x', sort='id', limit=2)
		self.assertEqual(([h['id'] for h in results], total), ([c['id'], b['id']], 3))


	async def test_filters(self):
		'''Project, status, label, priority, due and assignee filters narrow results.'''

		await self.user('ann')
		today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
		a = await self.task('A', 'one', priority=4, labels=['host:pi'], due=today)
		b = await self.task('A/sub', 'two', status='done')
		await self.task('B', 'three', due='2000-01-01')
		pid = next(p['id'] for p in await kanban.projects() if p['path'] == 'A')
		self.assertEqual({h['id'] for h in await kanban.search('', project=pid)}, {a['id'], b['id']})
		self.assertEqual([h['id'] for h in await kanban.search('', statuses=['done'])], [b['id']])
		self.assertEqual([h['id'] for h in await kanban.search('', label='host:pi')], [a['id']])
		self.assertEqual([h['id'] for h in await kanban.search('', priority=3)], [a['id']])
		self.assertEqual([h['id'] for h in await kanban.search('', due='today')], [a['id']])
		self.assertEqual([h['title'] for h in await kanban.search('', due='overdue')], ['three'])
		self.assertEqual(await kanban.search(''), [])
		with self.assertRaises(ValueError):
			await kanban.search('x', due='someday')
		with self.assertRaises(ValueError):
			await kanban.search('x', sort='random')


class TestTasks(Base):
	'''Task fields and status.'''

	async def test_create_defaults(self):
		'''A new task is todo with empty fields.'''

		t = await self.task()
		self.assertEqual((t['status'], t['priority'], t['labels'], t['description'], t['checks']), ('todo', 0, [], '', [0, 0]))


	async def test_validation(self):
		'''Titles, priorities, dates and statuses are validated.'''

		t = await self.task()
		for bad in ({'title': '  '}, {'priority': 6}, {'due': '01/02/2026'}, {'remind_at': '2026-01-01'}, {'status': 'later'}, {'repeat': 'sometimes'}, {'labels': ['bad']}):
			with self.assertRaises(ValueError, msg=bad):
				await kanban.task_update(t['id'], bad)
		with self.assertRaises(ValueError):
			await kanban.task_create({'project_id': t['project_id'], 'title': ''})
		with self.assertRaises(LookupError):
			await kanban.task(99_999)


	async def test_clear_fields(self):
		'''Empty values clear due, reminder and priority.'''

		t = await self.task(due='2030-01-01', remind_at='2030-01-01T09:00', priority=3)
		t = await kanban.task_update(t['id'], {'due': '', 'remind_at': '', 'priority': 0})
		self.assertEqual((t['due'], t['remind_at'], t['priority']), (None, None, 0))


	async def test_done_at_and_unarchive(self):
		'''done sets done_at; leaving done clears it; any status change unarchives.'''

		t = await self.task()
		t = await kanban.task_update(t['id'], {'status': 'done'})
		self.assertIsNotNone(t['done_at'])
		async with kanban.connect() as db:
			await db.execute('UPDATE tasks SET archived = 1 WHERE id = ?', (t['id'],))
		t = await kanban.task_update(t['id'], {'status': 'todo'})
		self.assertEqual((t['done_at'], t['archived']), (None, 0))


	async def test_checklist_counts(self):
		'''checks counts ticked and total checklist items.'''

		t = await self.task(description='- [x] a\n- [ ] b\n* [X] c\nnot - [ ] d')
		self.assertEqual(t['checks'], [2, 3])


	async def test_move_project_logged(self):
		'''Moving a task records the old and new project path.'''

		t   = await self.task('A', 'x')
		pid = (await kanban.project_save('B'))['id']
		t   = await kanban.task_update(t['id'], {'project_id': pid})
		self.assertEqual(t['project'], 'B')
		self.assertEqual((t['history'][0]['old'], t['history'][0]['new']), ('A', 'B'))


	async def test_archive_done(self):
		'''Tasks done longer than the cutoff are archived and leave the board.'''

		t = await self.task(status='done')
		async with kanban.connect() as db:
			await db.execute("UPDATE tasks SET done_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (t['id'],))
		self.assertEqual(await kanban.archive_done(30), 1)
		self.assertEqual(await kanban.tasks(), [])
		self.assertEqual(len(await kanban.tasks(archived=True)), 1)


	async def test_comment(self):
		'''Comments are stored trimmed; empty ones are refused.'''

		t = await kanban.comment_add((await self.task())['id'], 'ann', '  hi  ')
		self.assertEqual(t['comments'][0]['body'], 'hi')
		with self.assertRaises(ValueError):
			await kanban.comment_add(t['id'], 'ann', '   ')


class TestTrash(Base):
	'''Deleted tasks.'''

	async def test_round_trip(self):
		'''Delete then restore brings back the task with everything attached under its old id.'''

		await self.user('ann', admin=True)
		other = await self.task(title='other')
		t     = await self.task(title='doomed', description='desc', labels=['host:pi'], priority=2)
		await kanban.task_update(t['id'], {'assignees': ['ann']})
		await kanban.comment_add(t['id'], 'ann', 'note')
		await kanban.attachment_add(t['id'], 'f.bin', 'application/pdf', b'\x00\x01')
		await kanban.link_add(t['id'], 'blocked', other['id'])
		await kanban.task_delete(t['id'])
		with self.assertRaises(LookupError):
			await kanban.task(t['id'])
		self.assertEqual((await kanban.task(other['id']))['links'], [])
		entry = (await kanban.trash_list())[0]
		self.assertEqual((entry['task_id'], entry['title'], entry['project']), (t['id'], 'doomed', 'Work'))
		r = await kanban.trash_restore(entry['id'])
		self.assertEqual((r['id'], r['title'], r['description'], r['labels'], r['priority'], r['assignees']), (t['id'], 'doomed', 'desc', ['host:pi'], 2, ['ann']))
		self.assertEqual([c['body'] for c in r['comments']], ['note'])
		self.assertEqual(bytes((await kanban.attachment_get(r['attachments'][0]['id']))['data']), b'\x00\x01')
		self.assertEqual([(l['kind'], l['id']) for l in r['links']], [('blocked', other['id'])])
		self.assertEqual([(l['kind'], l['id']) for l in (await kanban.task(other['id']))['links']], [('blocking', t['id'])])
		self.assertEqual(r['history'][0]['field'], 'restored')
		self.assertEqual(await kanban.trash_list(), [])


	async def test_taken_id_gets_new_one(self):
		'''If the old id was reused, the task comes back under a new id.'''

		t = await self.task(title='x')
		await kanban.task_delete(t['id'])
		async with kanban.connect() as db:
			await db.execute("INSERT INTO tasks (id, project_id, title, created, updated) VALUES (?, ?, 'taker', '', '')", (t['id'], t['project_id']))
		r = await kanban.trash_restore((await kanban.trash_list())[0]['id'])
		self.assertNotEqual(r['id'], t['id'])
		self.assertEqual(r['title'], 'x')


	async def test_links_to_gone_tasks_dropped(self):
		'''Links to tasks deleted meanwhile are not restored.'''

		a, b = await self.task(title='a'), await self.task(title='b')
		await kanban.link_add(a['id'], 'related', b['id'])
		await kanban.task_delete(a['id'])
		await kanban.task_delete(b['id'])
		entry = next(e for e in await kanban.trash_list() if e['task_id'] == a['id'])
		self.assertEqual((await kanban.trash_restore(entry['id']))['links'], [])


	async def test_links_to_reused_ids_dropped(self):
		'''A link whose task id was reused by a newer task (SQLite reuses ids) is not restored, nor one that would point at itself.'''

		a, b = await self.task(title='a'), await self.task(title='b')
		await kanban.link_add(a['id'], 'blocked', b['id'])
		await kanban.task_delete(b['id'])
		c = await self.task(title='c')
		async with kanban.connect() as db:
			await db.execute("UPDATE tasks SET created = '2000-01-01T00:00:00+00:00' WHERE id = ?", (c['id'],)) # tell it apart from b within the same second
		await kanban.task_delete(a['id'])
		entry = next(e for e in await kanban.trash_list() if e['task_id'] == a['id'])
		self.assertEqual((await kanban.trash_restore(entry['id']))['links'], [])
		x, y = await self.task(title='x'), await self.task(title='y')
		await kanban.link_add(x['id'], 'blocked', y['id'])
		await kanban.task_delete(x['id'])
		await kanban.task_delete(y['id'])
		await self.task(title='z') # takes x's old id, so x comes back under y's
		restored = await kanban.trash_restore(next(e for e in await kanban.trash_list() if e['task_id'] == x['id'])['id'])
		self.assertEqual(restored['links'], [])


	async def test_project_gone(self):
		'''A task whose project was deleted cannot be restored.'''

		t = await self.task('Gone', 'x')
		await kanban.task_delete(t['id'])
		await kanban.project_delete(t['project_id'])
		self.assertEqual((await kanban.trash_list())[0]['project'], 'a deleted project')
		with self.assertRaises(LookupError):
			await kanban.trash_restore((await kanban.trash_list())[0]['id'])


	async def test_permissions(self):
		'''Only editors of the project see and restore its trash.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		t = await self.task('Ann', 'x')
		await kanban.task_delete(t['id'])
		entry = (await kanban.trash_list())[0]['id']
		self.act(bob)
		self.assertEqual(await kanban.trash_list(), [])
		with self.assertRaises(PermissionError):
			await kanban.trash_restore(entry)
		self.act(ann)
		await accounts.share_add(t['project_id'], 'viewer', 'bob')
		self.act(bob)
		self.assertEqual(await kanban.trash_list(), [])
		self.act(ann)
		await accounts.share_add(t['project_id'], 'editor', 'bob')
		self.act(bob)
		self.assertEqual(len(await kanban.trash_list()), 1)


	async def test_deleted_by_names_agent(self):
		'''The trash records who deleted the task and through which agent.'''

		self.act(await self.user('ann'))
		kanban.AGENT.set('claude')
		await kanban.task_delete((await self.task('Ann', 'x'))['id'])
		self.assertEqual((await kanban.trash_list())[0]['deleted_by'], 'ann (claude)')


	async def test_purge(self):
		'''Entries older than the cutoff are removed for good.'''

		await kanban.task_delete((await self.task())['id'])
		await kanban.task_delete((await self.task())['id'])
		async with kanban.connect() as db:
			await db.execute("UPDATE trash SET deleted = '2000-01-01T00:00:00+00:00' WHERE id = (SELECT MIN(id) FROM trash)")
		self.assertEqual(await kanban.trash_purge(), 1)
		self.assertEqual(len(await kanban.trash_list()), 1)



if __name__ == '__main__':
	unittest.main()
