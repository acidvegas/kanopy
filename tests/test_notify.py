#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/test_notify.py

import asyncio
import http.server
import json
import queue
import sys
import threading
import unittest

from datetime import datetime, timedelta, timezone

from kanopy import accounts
from kanopy import kanban
from kanopy import notify

from .base import Base, returns


class TestSettings(Base):
	'''Board notification times.'''

	async def test_defaults_and_save(self):
		'''Unset keys fall back to defaults; unknown keys are ignored.'''

		self.assertEqual(await notify.settings(), notify.DEFAULTS)
		await notify.save({'timezone': 'America/New_York', 'due_time': '08:30', 'ntfy_topic': 'board', 'bogus': 'x'})
		conf = await notify.settings()
		self.assertEqual((conf['timezone'], conf['due_time']), ('America/New_York', '08:30'))
		self.assertNotIn('ntfy_topic', await kanban.setting_values())
		self.assertNotIn('bogus', await kanban.setting_values())


	async def test_validation(self):
		'''Every setting is checked.'''

		for bad in ({'due_time': '25:00'}, {'digest_time': '9am'}, {'timezone': 'Mars/Base'}, {'archive_days': '-1'}, {'archive_days': '9999'}):
			with self.assertRaises(ValueError, msg=bad):
				await notify.save(bad)


class TestPushes(Base):
	'''Scheduled pushes, each to a person's own topic at their own local time.'''

	async def asyncSetUp(self):
		'''Me (admin, UTC) with a topic; due and digest pushes due from midnight.'''

		await super().asyncSetUp()
		await notify.save({'due_time': '00:00', 'digest_time': '00:00'})
		self.me  = await self.user('me', admin=True)
		await accounts.user_update(self.me, {'ntfy_topic': 'my-topic', 'timezone': 'UTC'})
		self.now = datetime.now(timezone.utc)


	def titles(self) -> list:
		'''Titles of the pushes sent so far.'''

		return [p['title'] for p in self.pushes]


	async def mine(self, title='task', **fields) -> dict:
		'''A task assigned to me.'''

		return await self.task(title=title, assignees=['me'], **fields)


	async def test_reminder_due_and_digest_once(self):
		'''Reminders, due-today and the digest each go out once, only for tasks assigned to you.'''

		r = await self.mine('remind', remind_at=self.now.strftime('%Y-%m-%dT%H:%M'))
		d = await self.mine('due', due=self.now.strftime('%Y-%m-%d'))
		await self.mine('late', due='2000-01-01')
		await self.mine('ok', due='2000-01-01', status='done')
		await self.task(title='nobody', due=self.now.strftime('%Y-%m-%d')) # unassigned: no one is pushed
		await notify.check()
		await notify.check()
		self.assertEqual(sorted(self.titles()), sorted([f'Reminder #{r["id"]}', f'Due today #{d["id"]}', '1 overdue']))
		self.assertEqual({p['topic'] for p in self.pushes}, {'my-topic'})


	async def test_bad_timezone_skips_one_person(self):
		'''A person whose stored timezone no longer exists is skipped with a warning; everyone else still gets pushes.'''

		zed = await self.user('zed', admin=True) # sees every project, so can be assigned
		await accounts.user_update(zed, {'ntfy_topic': 'zed-topic'})
		async with kanban.connect() as db:
			await db.execute("UPDATE users SET timezone = 'Gone/Away' WHERE id = ?", (zed['id'],))
		await self.task(title='both', due=self.now.strftime('%Y-%m-%d'), assignees=['zed', 'me'])
		with self.assertLogs(level='WARNING'):
			await notify.check()
		self.assertEqual({p['topic'] for p in self.pushes}, {'my-topic'})


	async def test_switches(self):
		'''Each push type has its own switch.'''

		await self.mine('remind', remind_at=self.now.strftime('%Y-%m-%dT%H:%M'))
		await self.mine('due', due=self.now.strftime('%Y-%m-%d'))
		await self.mine('late', due='2000-01-01')
		await accounts.user_update(self.me, {'notify_remind': False, 'notify_due': False, 'notify_digest': False})
		await notify.check()
		self.assertEqual(self.titles(), [])
		await accounts.user_update(self.me, {'notify_digest': True})
		await notify.check()
		self.assertEqual(self.titles(), ['1 overdue'])


	async def test_no_topic_no_pushes(self):
		'''Someone with no ntfy topic gets no pushes.'''

		await accounts.user_update(self.me, {'ntfy_topic': ''})
		await self.mine('due', due=self.now.strftime('%Y-%m-%d'))
		await notify.check()
		self.assertEqual(self.titles(), [])


	async def test_own_timezone(self):
		'''A reminder fires at the right moment in each person's timezone: picked, else the one their browser reported.'''

		tokyo = datetime.now(timezone.utc).astimezone(__import__('zoneinfo').ZoneInfo('Asia/Tokyo')).strftime('%Y-%m-%dT%H:%M')
		await accounts.user_update(self.me, {'timezone': '', 'timezone_auto': 'Asia/Tokyo'})
		other = await self.user('ny', admin=True)
		await accounts.user_update(other, {'ntfy_topic': 'ny-topic', 'timezone': 'America/New_York', 'timezone_auto': 'Asia/Tokyo'})
		t = await self.task(title='call', remind_at=tokyo, assignees=['me', 'ny'])
		await notify.check()
		self.assertEqual([(p['title'], p['topic']) for p in self.pushes], [(f'Reminder #{t["id"]}', 'my-topic')]) # 9am Tokyo is not 9am in New York


	async def test_old_reminders_skipped(self):
		'''Reminders more than a day old and in the future are not sent.'''

		await self.mine(remind_at=(self.now - timedelta(days=2)).strftime('%Y-%m-%dT%H:%M'))
		await self.mine(remind_at=(self.now + timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M'))
		await notify.check()
		self.assertEqual(self.titles(), [])


	async def test_failed_push_does_not_block_others(self):
		'''A push that fails is skipped for this pass and retried later, and the pushes after it still go out.'''

		a = await self.mine('a', due=self.now.strftime('%Y-%m-%d'))
		b = await self.mine('b', due=self.now.strftime('%Y-%m-%d'))
		record = notify.send
		async def flaky(user, title, *args, **kwargs):
			if title == f'Due today #{a["id"]}':
				raise OSError('ntfy down')
			await record(user, title, *args, **kwargs)
		notify.send = flaky
		await notify.check()
		self.assertIn(f'Due today #{b["id"]}', self.titles())
		notify.send = record
		await notify.check()
		self.assertIn(f'Due today #{a["id"]}', self.titles())


	async def test_access_and_server(self):
		'''Pushes skip tasks the person can no longer see, and use their own server and token, or ntfy.sh with none.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		real, notify.webhook_public = notify.webhook_public, returns(True) # the example host is taken as public; tests do not resolve names
		self.addCleanup(setattr, notify, 'webhook_public', real)
		await accounts.user_update(ann, {'ntfy_topic': 'ann-topic', 'ntfy_url': 'https://ntfy.ann.example/', 'ntfy_token': 'ann-secret', 'timezone': 'UTC'})
		await accounts.user_update(bob, {'ntfy_topic': 'bob-topic', 'timezone': 'UTC'})
		self.act(ann)
		await self.task('Ann', 'mine', due=self.now.strftime('%Y-%m-%d'), assignees=['ann'])
		self.act(bob)
		await self.task('Bob', 'his', due=self.now.strftime('%Y-%m-%d'), assignees=['bob'])
		self.act(None)
		await notify.check()
		got = {p['topic']: (p['server'], p['token']) for p in self.pushes}
		self.assertEqual(got, {'ann-topic': ('https://ntfy.ann.example', 'ann-secret'), 'bob-topic': ('', '')}) # send() turns a blank server into ntfy.sh


	async def test_send_request(self):
		'''send posts JSON to the person's server with a browser User-Agent, their token and a click link; no server means ntfy.sh, and a comment id makes the link scroll to that comment.'''

		sent = []

		async def post(url, body, headers, address=None):
			sent.append((url, address, json.loads(body), headers))

		real = (notify.send, notify.post, notify.webhook_address)
		notify.send, notify.post = self.old[3], post
		notify.webhook_address = returns('203.0.113.9') # the checked address the send must connect to
		try:
			await notify.send({'ntfy_url': 'https://push.example/', 'ntfy_topic': 'mine', 'ntfy_token': 'tk_9'}, 'title', 'body', 42, tags='bell')
			await notify.send({'ntfy_url': '', 'ntfy_topic': 'theirs', 'ntfy_token': ''}, 'hi', 'body', 42, comment_id=7)
			await notify.send({'is_admin': 1, 'ntfy_url': 'https://ntfy.lan', 'ntfy_topic': 'admin', 'ntfy_token': ''}, 'hi', 'body')
		finally:
			notify.send, notify.post, notify.webhook_address = real
		url, address, body, headers = sent[0]
		self.assertEqual((url, address), ('https://push.example', '203.0.113.9'))
		self.assertEqual((headers['User-Agent'], headers['Authorization']), (notify.USER_AGENT, 'Bearer tk_9'))
		self.assertEqual((body['topic'], body['title'], body['tags'], body['click']), ('mine', 'title', ['bell'], f'{notify.BASE_URL}/#/task/42'))
		self.assertEqual((sent[1][0], 'Authorization' in sent[1][3], sent[1][2]['click']), ('https://ntfy.sh', False, f'{notify.BASE_URL}/#/task/42/c/7'))
		self.assertEqual((sent[2][0], sent[2][1]), ('https://ntfy.lan', None)) # an admin's server is not held to public addresses
		self.assertNotIn('python', notify.USER_AGENT.lower())


	def test_digest_content(self):
		'''The digest lists overdue tasks then tasks stuck in doing.'''

		tasks = [{'id': 1, 'title': 'late', 'due': '2026-01-01', 'status': 'todo', 'updated': '2026-01-05'}, {'id': 2, 'title': 'stuck', 'due': None, 'status': 'doing', 'updated': '2026-01-01T00:00'}, {'id': 3, 'title': 'fine', 'due': None, 'status': 'doing', 'updated': '2026-01-09'}]
		title, body = notify.digest(tasks, '2026-01-10', '2026-01-07')
		self.assertEqual(title, '1 overdue, 1 stuck in doing')
		self.assertEqual(body, '#1 late (due 2026-01-01)\n#2 stuck (doing, no update since 2026-01-01)')
		self.assertEqual(notify.digest([], '2026-01-10', '2026-01-07'), ('', ''))


	async def test_once_retries_failed_push(self):
		'''A push that raises is logged, not recorded, so the next pass retries it.'''

		async def boom():
			raise OSError('down')

		async def push():
			calls.append(1)

		with self.assertLogs(level='WARNING'):
			await notify.once('due', 'k', boom)
		calls = []
		await notify.once('due', 'k', push)
		await notify.once('due', 'k', push)
		self.assertEqual(calls, [1])


	async def test_sent_purge(self):
		'''Old sent-push records are forgotten, recent ones kept.'''

		await notify.once('due', 'old', returns(None))
		await notify.once('due', 'new', returns(None))
		async with kanban.connect() as db:
			await db.execute("UPDATE sent SET at = '2000-01-01T00:00:00+00:00' WHERE key = 'old'")
		await notify.sent_purge()
		async with kanban.connect() as db:
			self.assertEqual([r[0] for r in await db.execute('SELECT key FROM sent')], ['new'])


	async def test_agent_done(self):
		'''The agent-done push goes to the person whose token the agent used, if they have a topic and the switch is on.'''

		t = await self.task()
		self.act(self.me)
		await notify.agent_done(await kanban.task(t['id']), 'claude')
		await accounts.user_update(self.me, {'notify_agent': False})
		await notify.agent_done(await kanban.task(t['id']), 'claude')
		self.assertEqual([(p['title'], p['topic']) for p in self.pushes], [(f'claude finished #{t["id"]}', 'my-topic')])
		self.act(await self.user('quiet', admin=True)) # no topic
		await notify.agent_done(await kanban.task(t['id']), 'claude')
		self.act(None)
		await notify.agent_done(await kanban.task(t['id']), 'claude')
		self.assertEqual(len(self.pushes), 1)


class TestTaskEvents(Base):
	'''Inbox fan-out for task changes.'''

	async def asyncSetUp(self):
		'''Ann (admin) edits; Bob can see the project.'''

		await super().asyncSetUp()
		self.ann, self.bob = await self.user('ann', admin=True), await self.user('bob')
		await accounts.user_update(self.bob, {'ntfy_topic': 'bob-topic'})
		self.act(self.ann)
		self.t = await self.task('Shared', 'x')
		await accounts.share_add(self.t['project_id'], 'editor', 'bob')


	async def inbox(self) -> list:
		'''Bob's notification texts, oldest first.'''

		return [n['text'] for n in reversed((await accounts.notifications(self.bob))['notifications'])]


	async def test_reply_says_replied(self):
		'''A comment that starts with the Reply button's quote of someone's comment tells them it replied to them; a plain mention still says mentioned.'''

		tag   = f'#{self.t["id"]}'
		after = await kanban.task(self.t['id'])
		body  = f'> **@bob** [wrote](#/task/{self.t["id"]}/c/1):\n> the old text\n\nagreed'
		await notify.task_event(after, await kanban.comment_add(self.t['id'], 'ann', body), body)
		self.assertEqual((await self.inbox())[-1], f'ann replied to you on {tag}')
		body = '> **@bob** wrote this by hand\n\n@bob ok'
		await notify.task_event(after, await kanban.comment_add(self.t['id'], 'ann', body), body)
		self.assertEqual((await self.inbox())[-1], f'ann mentioned you in {tag}')


	async def test_assign_mention_activity(self):
		'''Assigning, mentioning and commenting each notify once and push to the user topic.'''

		tag    = f'#{self.t["id"]}'
		before = await kanban.task(self.t['id'])
		after  = await kanban.task_update(self.t['id'], {'assignees': ['bob'], 'description': 'ping @bob'})
		await notify.task_event(before, after)
		self.assertEqual(await self.inbox(), [f'ann assigned you {tag}'])
		await notify.task_event(after, await kanban.comment_add(self.t['id'], 'ann', 'hey @bob'), 'hey @bob')
		self.assertEqual((await self.inbox())[-1], f'ann mentioned you in {tag}')
		await notify.task_event(after, await kanban.comment_add(self.t['id'], 'ann', 'plain'), 'plain')
		self.assertEqual((await self.inbox())[-1], f'ann commented on {tag}')
		moved = await kanban.task_update(self.t['id'], {'status': 'doing'})
		await notify.task_event(after, moved)
		self.assertEqual((await self.inbox())[-1], f'ann moved {tag} to doing')
		self.assertEqual({p['topic'] for p in self.pushes}, {'bob-topic'})


	async def test_comment_link(self):
		'''A notification about a comment keeps the comment id and passes it to the push; other notifications have none.'''

		before = await kanban.task(self.t['id'])
		after  = await kanban.task_update(self.t['id'], {'assignees': ['bob']})
		await notify.task_event(before, after)
		saved  = await kanban.comment_add(self.t['id'], 'ann', 'hey @bob')
		await notify.task_event(after, saved, 'hey @bob')
		cid    = saved['comments'][-1]['id']
		self.assertEqual([n['comment_id'] for n in reversed((await accounts.notifications(self.bob))['notifications'])], [None, cid])
		self.assertEqual([p['comment_id'] for p in self.pushes], [None, cid])


	async def test_existing_mention_not_repeated(self):
		'''Editing a description that already mentioned someone does not notify again.'''

		before = await kanban.task_update(self.t['id'], {'description': '@bob'})
		after  = await kanban.task_update(self.t['id'], {'description': '@bob more'})
		await notify.task_event(before, after)
		self.assertEqual(await self.inbox(), [])


	async def test_push_failure_keeps_inbox(self):
		'''A failed ntfy push still leaves the inbox notification.'''

		async def boom(*args, **kwargs):
			raise OSError('down')

		notify.send = boom
		before = await kanban.task(self.t['id'])
		with self.assertLogs(level='WARNING'):
			await notify.task_event(before, await kanban.task_update(self.t['id'], {'assignees': ['bob']}))
		self.assertEqual(len(await self.inbox()), 1)


	async def test_no_access_no_notification(self):
		'''Users who cannot see the task are never notified.'''

		await self.user('cat')
		before = await kanban.task(self.t['id'])
		await notify.task_event(before, await kanban.task_update(self.t['id'], {'description': '@cat'}))
		cat = next(u for u in await accounts.users() if u['username'] == 'cat')
		async with kanban.connect() as db:
			self.assertEqual((await db.execute('SELECT COUNT(*) FROM notifications WHERE user_id = ?', (cat['id'],))).fetchone()[0], 0)


	async def test_self_prefs_and_access(self):
		'''No notifications for your own changes; a turned-off kind still reaches the inbox but is not pushed.'''

		self.act(self.bob)
		before = await kanban.task(self.t['id'])
		await notify.task_event(before, await kanban.task_update(self.t['id'], {'assignees': ['bob']}))
		self.assertEqual(await self.inbox(), [])
		self.act(self.ann)
		await accounts.user_update(self.bob, {'notify_mention': False})
		before = await kanban.task(self.t['id'])
		await notify.task_event(before, await kanban.task_update(self.t['id'], {'description': '@bob'}))
		self.assertEqual(await self.inbox(), [f'ann mentioned you in #{self.t["id"]}'])
		self.assertEqual(self.pushes, [])
		self.pushes.clear()
		async with kanban.connect() as db:
			await db.execute('DELETE FROM notifications')
		self.act(None)
		await notify.task_event(None, await kanban.task(self.t['id']))
		self.assertEqual(await self.inbox(), [])



class TestWebhooks(Base):
	'''Team webhooks for changes on shared projects.'''

	async def asyncSetUp(self):
		'''Ann shares Work with team crew, which has a webhook; Ann acts and posts are recorded.'''

		await super().asyncSetUp()
		self.ann            = await self.user('ann')
		self.hits           = []
		self.old_post       = notify.webhook_post
		notify.webhook_post = lambda urls, payload: self.hits.append((urls, payload))
		self.act(self.ann)
		await accounts.team_create(self.ann, 'crew')
		team = (await accounts.teams(self.ann))[0]['id']
		real, notify.webhook_public = notify.webhook_public, returns(True) # no DNS in tests
		await accounts.team_webhook(self.ann, team, 'https://chat.example.com/hook')
		notify.webhook_public = real
		self.work = (await kanban.project_save('Work'))['id']
		await accounts.share_add(self.work, 'editor', team='crew')


	def tearDown(self):
		'''Restore the real poster.'''

		notify.webhook_post = self.old_post
		super().tearDown()


	def events(self) -> list:
		'''Event names posted so far.'''

		return [payload['event'] for urls, payload in self.hits]


	async def test_lifecycle(self):
		'''Create, field changes, comments and deletes on a sub-project all post, with the changed fields.'''

		t = await self.task('Work/api', 'scan')
		await notify.task_event(None, t)
		before = await kanban.task(t['id'])
		await notify.task_event(before, await kanban.task_update(t['id'], {'status': 'doing', 'description': 'plan'}))
		task = await kanban.comment_add(t['id'], 'ann', 'looks good')
		await notify.task_event(task, task, 'looks good')
		self.assertEqual(self.events(), ['created', 'updated', 'commented'])
		urls, payload = self.hits[1]
		self.assertEqual(urls, ['https://chat.example.com/hook'])
		self.assertEqual((payload['actor'], payload['task']['project'], payload['task']['status']), ('ann', 'Work/api', 'doing'))
		self.assertEqual(payload['changes'], [{'field': 'status', 'old': 'todo', 'new': 'doing'}, {'field': 'description', 'old': None, 'new': None}])
		self.assertTrue(payload['task']['url'].endswith(f'/#/task/{t["id"]}'))
		self.assertEqual(self.hits[2][1]['comment'], 'looks good')
		await notify.webhook('deleted', None, await kanban.task(t['id']))
		self.assertEqual(self.events()[-1], 'deleted')


	async def test_move_hides_private_path(self):
		'''A move from a project the team cannot see posts "a private project" as the old path; a move within the team's tree keeps both.'''

		t = await self.task('Secret/plans', 'scan')
		before = await kanban.task(t['id'])
		await notify.task_event(before, await kanban.task_update(t['id'], {'project_id': self.work}))
		self.assertEqual(self.hits[-1][1]['changes'], [{'field': 'project', 'old': 'a private project', 'new': 'Work'}])
		sub    = (await kanban.project_save('Work/api'))['id']
		before = await kanban.task(t['id'])
		await notify.task_event(before, await kanban.task_update(t['id'], {'project_id': sub}))
		self.assertEqual(self.hits[-1][1]['changes'], [{'field': 'project', 'old': 'Work', 'new': 'Work/api'}])


	async def test_post_pins_address_and_moves_key(self):
		'''The real poster connects to the address webhook_address checked without looking the host up again, keeps the hostname in the Host header, and sends key= as a Bearer header.'''

		got = queue.Queue()

		class Handler(http.server.BaseHTTPRequestHandler):
			def do_POST(self):
				got.put((self.path, self.headers.get('Host'), self.headers.get('Authorization'), json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
				self.send_response(200)
				self.end_headers()

			def log_message(self, *args):
				pass

		server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
		threading.Thread(target=server.handle_request, daemon=True).start()
		lookups  = []
		statuses = asyncio.Queue()
		real     = (notify.webhook_address, notify.webhook_status)

		async def address(host):
			lookups.append(host)
			return '127.0.0.1' # hook.test never resolves, so the send must use this pinned address

		async def status(url, error):
			await statuses.put(error)

		notify.webhook_address, notify.webhook_status = address, status
		try:
			self.old_post([f'http://hook.test:{server.server_port}/hook?channel=dev&key=secret123&topic=kanopy'], {'event': 'created', 'task': {'id': 1}})
			self.assertEqual(await asyncio.wait_for(statuses.get(), 5), '') # the sender is done before this test's database goes away
			path, host, auth, body = got.get(timeout=5)
		finally:
			notify.webhook_address, notify.webhook_status = real
			server.server_close()
		self.assertEqual(lookups, ['hook.test'])
		self.assertEqual((path, host, auth, body['event']), ('/hook?channel=dev&topic=kanopy', f'hook.test:{server.server_port}', 'Bearer secret123', 'created'))


	async def test_chat_formats(self):
		"""Chat webhooks are recognized from their address, each gets the shape its service expects, and task text can never ping a whole channel."""

		for url, fmt in (('https://hooks.slack.com/services/T/B/x', 'slack'), ('https://discord.com/api/webhooks/1/a', 'discord'), ('https://prod-1.westus.logic.azure.com/workflows/x', 'teams'), ('https://chat.googleapis.com/v1/spaces/A/messages?key=k', 'googlechat'), ('https://chat.example.org/hooks/abcdefghijkl', 'slack'), ('https://org.zulipchat.com/api/v1/external/slack_incoming?api_key=k', 'slack'), ('https://n8n.example.com/webhook/abc', 'raw')):
			self.assertEqual(notify.hook_format(url), fmt, url)
		self.assertEqual(notify.hook_format('https://hooks.slack.com/services/T/B/x', 'raw'), 'raw') # the owner's pick wins
		task  = {'id': 7, 'title': 'Ship <!channel> @everyone', 'project': 'Work', 'status': 'done', 'url': 'https://k.example/#/task/7'}
		moved = {'event': 'updated', 'actor': 'ann', 'agent': 'claude', 'task': task, 'changes': [{'field': 'status', 'old': 'doing', 'new': 'done'}], 'comment': ''}
		slack = notify.hook_body('slack', moved)['text']
		self.assertEqual(slack, '*ann (claude)* moved <https://k.example/#/task/7|#7 Ship &lt;!channel&gt; @everyone> in Work to *done*')
		discord = notify.hook_body('discord', moved)
		self.assertEqual((discord['allowed_mentions'], discord['embeds'][0]['color']), ({'parse': []}, notify.HOOK_COLORS['done']))
		self.assertEqual(notify.hook_body('teams', moved)['attachments'][0]['contentType'], 'application/vnd.microsoft.card.adaptive')
		self.assertNotIn('<!channel>', notify.hook_body('googlechat', moved)['text'])
		self.assertIs(notify.hook_body('raw', moved), moved)
		bulk = notify.hook_body('slack', {'event': 'bulk', 'action': 'deleted', 'actor': 'ann', 'agent': None, 'tasks': [dict(task, id=n) for n in range(12)], 'fields': []})['text']
		self.assertTrue(bulk.startswith('*ann* deleted 12 tasks') and bulk.endswith('and 2 more'))


	async def test_chat_send_keeps_google_key_and_uses_team_format(self):
		"""A send uses the format set on the team, and a Google Chat address keeps its key= instead of moving it to a header."""

		sent = []
		async def post(url, body, headers, address=None):
			sent.append((url, json.loads(body), headers.get('Authorization')))
		real = (notify.post, notify.webhook_address)
		notify.post, notify.webhook_address = post, returns('203.0.113.5')
		try:
			team = (await accounts.teams(self.ann))[0]['id']
			async with kanban.connect() as db:
				await db.execute('UPDATE teams SET webhook = ? WHERE id = ?', ('https://chat.googleapis.com/v1/spaces/A/messages?key=k1&token=t1', team))
			payload = {'event': 'created', 'actor': 'ann', 'agent': None, 'task': {'id': 1, 'title': 't', 'project': 'Work', 'status': 'todo', 'url': 'u'}, 'changes': [], 'comment': ''}
			await notify.webhook_send('https://chat.googleapis.com/v1/spaces/A/messages?key=k1&token=t1', payload)
			async with kanban.connect() as db:
				await db.execute("UPDATE teams SET webhook = ?, webhook_format = 'slack' WHERE id = ?", ('https://example.com/in?key=k2', team))
			await notify.webhook_send('https://example.com/in?key=k2', payload)
		finally:
			notify.post, notify.webhook_address = real
		self.assertEqual((sent[0][0], sent[0][2], list(sent[0][1])), ('https://chat.googleapis.com/v1/spaces/A/messages?key=k1&token=t1', None, ['text']))
		self.assertEqual((sent[1][0], sent[1][2], list(sent[1][1])), ('https://example.com/in', 'Bearer k2', ['text', 'unfurl_links']))


	async def test_public_only_and_no_redirects(self):
		'''Loopback, LAN, tailnet, link-local and metadata addresses are refused, and a redirect is never followed.'''

		for host in ('127.0.0.1', '10.0.0.5', '192.168.1.1', '100.64.0.1', '169.254.169.254', '::1', 'fd00::1'):
			self.assertFalse(await notify.webhook_public(host), host)
		self.assertTrue(await notify.webhook_public('1.1.1.1'))
		with self.assertRaises(ValueError):
			await notify.webhook_send('http://127.0.0.1:9/hook', {'event': 'created'})

		class Redirect(http.server.BaseHTTPRequestHandler):
			def do_POST(self):
				self.send_response(302)
				self.send_header('Location', 'http://example.com/steal')
				self.end_headers()

			def log_message(self, *args):
				pass

		server = http.server.HTTPServer(('127.0.0.1', 0), Redirect)
		threading.Thread(target=server.handle_request, daemon=True).start()
		real, notify.webhook_address = notify.webhook_address, returns('127.0.0.1')
		try:
			with self.assertRaises(OSError):
				await notify.webhook_send(f'http://hook.test:{server.server_port}/hook?key=secret123', {'event': 'created'})
		finally:
			notify.webhook_address = real
			server.server_close()


	async def test_failure_shown_until_success(self):
		'''A failed send is recorded on the team for its owner; a later success or a new URL clears it.'''

		team = (await accounts.teams(self.ann))[0]['id']
		await notify.webhook_status('https://chat.example.com/hook', 'HTTP 401 from chat.example.com')
		mine = (await accounts.teams(self.ann))[0]
		self.assertEqual(mine['webhook_error'], 'HTTP 401 from chat.example.com')
		self.assertIsNotNone(mine['webhook_failed'])
		await notify.webhook_status('https://chat.example.com/hook', '')
		self.assertEqual((await accounts.teams(self.ann))[0]['webhook_error'], '')
		await notify.webhook_status('https://chat.example.com/hook', 'down')
		await accounts.team_webhook(self.ann, team, '')
		self.assertEqual(((await accounts.teams(self.ann))[0]['webhook_error'], (await accounts.teams(self.ann))[0]['webhook_failed']), ('', None))


	async def test_drain_at_shutdown(self):
		'''Shutdown waits for queued posts to go out, but only so long, then stops the sender.'''

		sent = []
		async def slow(url, payload):
			await asyncio.sleep(0.01)
			sent.append(payload['event'])
		async def hang(url, payload):
			await asyncio.Event().wait()
		real = (notify.webhook_send, notify.webhook_status)
		notify.webhook_send, notify.webhook_status = slow, returns(None)
		try:
			for n in range(3):
				self.old_post(['https://chat.example.com/hook'], {'event': f'e{n}'})
			await notify.webhook_drain(5)
			self.assertEqual((sent, notify.HOOK_SENDER.cancelling() > 0 or notify.HOOK_SENDER.done()), (['e0', 'e1', 'e2'], True))
			notify.webhook_send = hang
			self.old_post(['https://chat.example.com/hook'], {'event': 'stuck'})
			with self.assertLogs(level='WARNING'):
				await notify.webhook_drain(0.05)
		finally:
			notify.webhook_send, notify.webhook_status = real
			await asyncio.sleep(0)


	def test_queue_drops_oldest_when_full(self):
		'''Past the queue limit the oldest post is dropped, with a warning, so a dead receiver cannot grow memory forever.'''

		class Running:
			def done(self):
				return False

		old = (notify.HOOK_QUEUE, notify.HOOK_SENDER)
		notify.HOOK_QUEUE, notify.HOOK_SENDER = asyncio.Queue(2), Running() # no sender drains it
		try:
			with self.assertLogs(level='WARNING'):
				for n in range(3):
					self.old_post(['https://chat.example.com/hook'], {'event': f'e{n}'})
			self.assertEqual([notify.HOOK_QUEUE.get_nowait()[1]['event'] for _ in range(2)], ['e1', 'e2'])
		finally:
			notify.HOOK_QUEUE, notify.HOOK_SENDER = old


	async def test_own_address_and_odd_spellings_refused(self):
		'''This machine's own public address is refused, and loopback written in hex, octal, decimal, short or Unicode digits is checked as loopback.'''

		real = notify.own_addresses
		notify.own_addresses = lambda: {'1.1.1.1'}
		try:
			self.assertFalse(await notify.webhook_public('1.1.1.1'))
		finally:
			notify.own_addresses = real
		self.assertTrue(await notify.webhook_public('1.1.1.1'))
		if sys.platform.startswith('linux'): # every interface is read from /proc, elsewhere only what the hostname resolves to
			self.assertIn('127.0.0.1', notify.own_addresses())
		for host in ('0x7f000001', '2130706433', '0177.0.0.1', '127.1', '\uff11\uff12\uff17.\uff10.\uff10.\uff11', '\u2460\u2461\u2466.0.0.1'):
			if await notify.webhook_public(host): # macOS reads 0177.0.0.1 as decimal 177.0.0.1, a public address, and the send goes to that address
				self.assertNotEqual(await notify.webhook_address(host), '127.0.0.1', host)


	async def test_mixed_answers_refused(self):
		'''A host is refused if any address it resolves to is private, even when another one is public.'''

		real = notify.socket.getaddrinfo
		notify.socket.getaddrinfo = lambda host, port, *args, **kwargs: [(None, None, None, '', ('1.1.1.1', 0)), (None, None, None, '', ('127.0.0.1', 0))]
		try:
			with self.assertRaises(ValueError):
				await notify.webhook_address('rebind.test')
		finally:
			notify.socket.getaddrinfo = real


	async def test_bulk_is_one_summary(self):
		'''A bulk change posts one message per webhook listing the changed tasks, and skips tasks with no tracked change.'''

		a, b = await self.task('Work', 'one'), await self.task('Work/api', 'two')
		before = {t['id']: await kanban.task(t['id']) for t in (a, b)}
		await kanban.bulk([a['id'], b['id']], {'status': 'done'})
		await notify.webhook_bulk('updated', before, {t: await kanban.task(t) for t in before})
		self.assertEqual(len(self.hits), 1)
		urls, payload = self.hits[0]
		self.assertEqual((payload['event'], payload['action'], payload['fields'], [t['id'] for t in payload['tasks']]), ('bulk', 'updated', ['status'], [a['id'], b['id']]))
		await notify.webhook_bulk('updated', {a['id']: await kanban.task(a['id'])}, {a['id']: await kanban.task(a['id'])})
		self.assertEqual(len(self.hits), 1)
		await notify.webhook_bulk('deleted', before, {})
		self.assertEqual(self.hits[-1][1]['action'], 'deleted')


	async def test_webhook_tasks(self):
		'''Only tasks under a project a team webhook covers need snapshots, and none when no team has a webhook.'''

		a, b = await self.task('Work', 'one'), await self.task('Elsewhere', 'two')
		more = [(await self.task('Work', f'more {n}'))['id'] for n in range(4)]
		self.assertEqual(await notify.webhook_tasks([a['id'], b['id']]), [a['id']])
		looked, real = [], notify.webhook_urls
		async def counting(pid):
			looked.append(pid)
			return await real(pid)
		notify.webhook_urls = counting
		try:
			self.assertEqual(await notify.webhook_tasks([a['id'], *more]), [a['id'], *more])
		finally:
			notify.webhook_urls = real
		self.assertEqual(looked, [self.work]) # each project looked up once, not once per task
		async with kanban.connect() as db:
			await db.execute("UPDATE teams SET webhook = ''")
		self.assertEqual(await notify.webhook_tasks([a['id'], b['id']]), [])


	async def test_skipped(self):
		'''Unshared projects, changes with no tracked field, system changes and teams without a URL post nothing.'''

		other = await self.task('Home', 'dishes')
		await notify.task_event(None, other)
		t      = await self.task('Work', 'scan')
		before = await kanban.task(t['id'])
		await notify.task_event(before, await kanban.task(t['id']))
		self.act(None)
		await notify.task_event(None, t)
		self.act(self.ann)
		await accounts.team_webhook(self.ann, (await accounts.teams(self.ann))[0]['id'], '')
		await notify.task_event(None, t)
		self.assertEqual(self.hits, [])



if __name__ == '__main__':
	unittest.main()
