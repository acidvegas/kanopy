#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/test_app.py

import asyncio
import io
import json
import re
import time
import unittest

from kanopy import accounts
from kanopy import app
from kanopy import kanban
from kanopy import notify

from .base import Base, Client, PASSWORD, returns


class AppBase(Base):
	'''Test client with an admin signed in by cookie and a non-admin API token.'''

	async def asyncSetUp(self):
		'''Create root (admin, cookie session) and ann (API token).'''

		await super().asyncSetUp()
		self.client = Client()
		self.root   = await self.user('root', admin=True)
		self.ann    = await self.user('ann')
		self.key    = (await accounts.token_create(self.ann, 'claude'))['token']
		self.client.set_cookie(app.COOKIE, await accounts.login('root', PASSWORD))


	async def rpc(self, method: str, params: dict = None, key: str = None, agent: str = 'claude', rid: int = 1):
		'''
		POST one JSON-RPC message to /mcp with an API token.

		:param method: JSON-RPC method
		:param params: Params
		:param key: API token, default ann's
		:param agent: X-Agent header
		:param rid: Request id, None for a notification
		'''

		body = {'jsonrpc': '2.0', 'method': method, 'params': params or {}}
		if rid is not None:
			body['id'] = rid

		return await self.client.post('/mcp', json=body, headers={'X-Key': key or self.key, 'X-Agent': agent})


class TestAuthLayer(AppBase):
	'''Request authentication and cross-site protection.'''

	async def test_signed_out(self):
		'''API calls need a user; OPEN paths and static files do not.'''

		anon = Client()
		self.assertEqual((await anon.get('/api/projects')).status_code, 401)
		self.assertFalse((await anon.get('/api/setup')).json['needed'])
		self.assertEqual((await anon.get('/')).status_code, 200)
		self.assertEqual((await anon.get('/style.css')).status_code, 200)
		self.assertEqual((await anon.get('/api/invites/check/bogus')).status_code, 404)


	async def test_index_base_url(self):
		'''The page has {{BASE}} replaced with the public address.'''

		html = (await self.client.get('/')).get_data(as_text=True)
		self.assertNotIn('{{BASE}}', html)
		self.assertIn(notify.BASE_URL + '/og.png', html)


	async def test_cross_site_writes_refused(self):
		'''Cookie-signed writes from another origin, or that are not JSON, are refused; API tokens skip the check.'''

		self.assertEqual((await self.client.post('/api/projects', json={'path': 'X'}, headers={'Origin': 'https://evil.example'})).status_code, 403)
		self.assertEqual((await self.client.post('/api/projects', json={'path': 'X'}, headers={'Sec-Fetch-Site': 'cross-site'})).status_code, 403)
		self.assertEqual((await self.client.post('/api/projects', data='path=X', content_type='application/x-www-form-urlencoded')).status_code, 415)
		self.assertEqual((await self.client.post('/api/projects', json={'path': 'X'}, headers={'Origin': 'http://localhost'})).status_code, 200)
		anon = Client()
		self.assertEqual((await anon.post('/api/projects', json={'path': 'Y'}, headers={'X-Key': self.key, 'Origin': 'https://evil.example'})).status_code, 200)
		self.assertEqual((await self.client.post('/api/projects', json={'path': 'Z'}, headers={'X-Key': 'bogus', 'Origin': 'https://evil.example'})).status_code, 401) # a bad key never falls back to the cookie


	async def test_origin_matches_public_url(self):
		'''Behind a proxy that forwards to a local address, a write from the KANOPY_URL page is not cross-site.'''

		old, app.URL = app.URL, 'https://kanopy.example.com'
		try:
			self.assertEqual((await self.client.post('/api/projects', json={'path': 'X'}, headers={'Origin': 'https://kanopy.example.com'})).status_code, 200)
			self.assertEqual((await self.client.post('/api/projects', json={'path': 'Y'}, headers={'Origin': 'https://evil.example'})).status_code, 403)
		finally:
			app.URL = old


	async def test_rate_limit_holds_under_parallel_guesses(self):
		'''Guesses fired at once still get only FAIL_LIMIT password checks.'''

		calls, real = [], accounts.password_user
		async def slow_wrong(username, password):
			calls.append(1)
			await asyncio.sleep(0.2)
			raise PermissionError('wrong username or password')
		accounts.password_user = slow_wrong
		try:
			await asyncio.gather(*[Client().post('/api/login', json={'username': 'ann', 'password': 'x'}) for _ in range(12)])
		finally:
			accounts.password_user = real
		self.assertEqual(len(calls), app.FAIL_LIMIT)


	async def test_malformed_bodies_are_400(self):
		'''Bodies of the wrong shape or type get a clean 400 or tool error, never a 500.'''

		self.assertEqual((await self.client.post('/api/tasks', json=[1])).status_code, 400)
		self.assertEqual((await Client().post('/api/login', json={'username': 'ann', 'password': 5})).status_code, 400)
		r = await self.client.post('/mcp', json=[{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}], headers={'X-Key': self.key})
		self.assertEqual((r.status_code, r.json['error']['code']), (400, -32600))
		self.assertTrue((await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'project': 'P', 'title': 't', 'add_labels': [5]}})).json['result']['isError'])
		self.assertTrue((await self.rpc('tools/call', {'name': 'list_tasks', 'arguments': [1]})).json['result']['isError'])
		self.assertEqual((await self.client.patch('/api/me', json={'ntfy_topic': 5})).status_code, 400)
		self.assertEqual((await self.client.post('/api/tasks', json={'project_id': 1, 'title': 't', 'labels': [1]})).status_code, 400)
		self.assertEqual((await self.client.post('/api/tasks', json={'project_id': [1], 'title': 't'})).status_code, 400)
		self.assertEqual((await self.client.post('/api/tasks', json={'project_id': 1, 'title': 't', 'description': {'a': 1}})).status_code, 400)
		self.assertEqual((await self.client.get('/api/tasks/99999999999999999999')).status_code, 400)
		self.assertTrue((await self.rpc('tools/call', {'name': 'get_task', 'arguments': {'ids': [10**30]}})).json['result']['isError'])
		self.assertTrue((await self.rpc('tools/call', {'name': 'add_comment', 'arguments': {'id': 424242, 'text': ' '}})).json['result']['isError'])
		self.assertEqual((await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'ids': [1, 2], 'add_labels': [5]}})).json['result']['content'][0]['text'].count(' error: '), 2) # each id reports its own error


	async def test_duplicate_is_409(self):
		'''A create that loses a race to the same name hits the unique rule and gets a 409, not a 500.'''

		async def insert(user, name): # no name check, as when another request inserted it between the check and the insert
			async with kanban.connect() as db:
				await db.execute('INSERT INTO teams (name, created) VALUES (?, ?)', (name, kanban.now()))

		real, accounts.team_create = accounts.team_create, insert
		try:
			await insert(None, 'crew')
			r = await self.client.post('/api/teams', json={'name': 'crew'})
		finally:
			accounts.team_create = real
		self.assertEqual((r.status_code, r.json['error']), (409, 'that already exists'))


	async def test_events(self):
		'''/api/events sends the current revision at once, then each new one as soon as a write lands; signed out it is refused.'''

		self.assertEqual((await Client().get('/api/events')).status_code, 401)
		async with self.client.client.request('/api/events') as stream:
			await stream.send_complete()
			first = int((await asyncio.wait_for(stream.receive(), 5)).decode().removeprefix('data: '))
			self.assertEqual((await self.client.post('/api/projects', json={'path': 'Live'})).status_code, 200)
			after = (await asyncio.wait_for(stream.receive(), 5)).decode()
			await stream.disconnect()
		self.assertEqual(after, f'data: {first + 1}\n\n')


	async def test_events_change_while_sending(self):
		'''A change made while a stream is still sending the previous one is sent next, not lost until a later change.'''

		async def idle():
			await asyncio.Event().wait()

		old = (app.revision_watch, app.KEEPALIVE, dict(app.WATCH))
		app.revision_watch, app.KEEPALIVE = idle, 0.2 # only changed() moves the revision here
		try:
			async with app.app.test_request_context('/api/events'):
				stream = (await app.api_events()).response.__aiter__()
			first = int((await stream.__anext__()).decode().removeprefix('data: '))
			app.changed(first + 1)
			self.assertEqual(await stream.__anext__(), f'data: {first + 1}\n\n'.encode()) # the stream is now paused at that message
			app.changed(first + 2)
			self.assertEqual(await asyncio.wait_for(stream.__anext__(), 5), f'data: {first + 2}\n\n'.encode())
			await stream.aclose()
		finally:
			app.WATCH['task'].cancel()
			app.revision_watch, app.KEEPALIVE = old[0], old[1]
			app.WATCH.update(old[2])


	async def test_body_limits(self):
		'''Bodies over BODY_MAX are refused before sign-in is checked; attachment uploads may be bigger.'''

		big = json.dumps({'username': 'ann', 'password': 'x' * app.BODY_MAX}).encode()
		self.assertEqual((await Client().post('/api/login', data=big, content_type='application/json')).status_code, 413)
		self.assertEqual((await self.client.post('/api/projects', data=big, content_type='application/json')).status_code, 413)
		pid  = (await self.client.post('/api/projects', json={'path': 'Up'})).json['id']
		task = (await self.client.post('/api/tasks', json={'project_id': pid, 'title': 'file'})).json['id']
		r    = await self.client.post(f'/api/tasks/{task}/attachments', data={'file': (io.BytesIO(b'\0' * (app.BODY_MAX + 1)), 'big.bin', 'application/octet-stream')}, content_type='multipart/form-data')
		self.assertEqual(r.status_code, 200)


	async def test_gzip(self):
		'''Big JSON GETs are gzipped for browsers that accept it; small ones, writes and other clients get plain JSON.'''

		for n in range(30):
			await self.client.post('/api/projects', json={'path': f'Project number {n}'})
		plain = await self.client.get('/api/projects')
		packed = await self.client.get('/api/projects', headers={'Accept-Encoding': 'gzip, br'})
		self.assertNotIn('Content-Encoding', plain.headers)
		self.assertEqual((packed.headers['Content-Encoding'], packed.headers['Vary']), ('gzip', 'Accept-Encoding'))
		self.assertEqual((packed.data[:2], packed.json), (b'\x1f\x8b', plain.json))
		self.assertNotIn('Content-Encoding', (await self.client.get('/api/me', headers={'Accept-Encoding': 'gzip'})).headers) # under 1 KB
		self.assertNotIn('Content-Encoding', (await self.client.post('/api/projects', json={'path': 'W'}, headers={'Accept-Encoding': 'gzip'})).headers)


	async def test_housekeep_steps_independent(self):
		'''A failing backup is logged and the other housekeeping steps still run.'''

		async def full_disk():
			raise OSError('No space left on device')

		ran = []
		async def purge():
			ran.append('purge')

		real = (kanban.backup, kanban.trash_purge)
		kanban.backup, kanban.trash_purge = full_disk, purge
		try:
			with self.assertLogs(level='WARNING'):
				await app.housekeep()
		finally:
			kanban.backup, kanban.trash_purge = real
		self.assertEqual(ran, ['purge'])


	async def test_error_pages(self):
		'''Browsers get a themed error page, the API and MCP get JSON, and a crash is logged and answered without internals.'''

		r = await Client().get('/nope')
		self.assertEqual((r.status_code, r.mimetype), (404, 'text/html'))
		page = r.get_data(as_text=True)
		self.assertIn('<h2>Not found</h2>', page)
		self.assertIn('data-theme=""', page)
		self.assertIn("default-src 'none'", r.headers['Content-Security-Policy'])
		c = Client()
		c.set_cookie('kb_theme', 'nord')
		self.assertIn('data-theme="nord"', (await c.get('/nope')).get_data(as_text=True))
		c.set_cookie('kb_theme', '"><script>alert(1)</script>')
		self.assertNotIn('<script>', (await c.get('/nope')).get_data(as_text=True))
		r = await Client().delete('/health')
		self.assertEqual((r.status_code, r.mimetype), (405, 'text/html'))
		r = await self.client.delete('/api/version')
		self.assertEqual((r.status_code, r.json), (405, {'error': 'method not allowed'}))
		real, kanban.projects = kanban.projects, lambda *a, **k: (_ for _ in ()).throw(RuntimeError('db path /secret/x'))
		try:
			with self.assertLogs(level='ERROR'):
				r = await self.client.get('/api/projects')
		finally:
			kanban.projects = real
		self.assertEqual((r.status_code, r.json), (500, {'error': 'internal error'}))
		async with app.app.test_request_context('/somewhere'):
			resp = app.error_page(500, 'internal error')
		body = (await resp.get_data()).decode()
		self.assertEqual(resp.status_code, 500)
		self.assertIn('Something broke', body)
		self.assertNotIn('secret', body)


	async def test_webhook_test_button(self):
		"""Send test posts a sample through the team's webhook and reports the result; non-owners and teams without a webhook are refused."""

		team = (await self.client.post('/api/teams', json={'name': 'crew'})).json['teams'][0]['id']
		self.assertEqual((await self.client.post(f'/api/teams/{team}/webhook/test')).status_code, 400) # no webhook yet
		sent = []
		async def send(url, payload):
			sent.append((url, payload['task']['title']))
		real = (notify.webhook_send, notify.webhook_public)
		notify.webhook_send, notify.webhook_public = send, returns(True)
		try:
			await self.client.put(f'/api/teams/{team}/webhook', json={'url': 'https://hooks.slack.com/services/T/B/x', 'format': ''})
			self.assertEqual((await self.client.post(f'/api/teams/{team}/webhook/test')).json, {'ok': True})
		finally:
			notify.webhook_send, notify.webhook_public = real
		self.assertEqual(sent, [('https://hooks.slack.com/services/T/B/x', 'Test message from kanopy')])
		other = Client()
		other.set_cookie(app.COOKIE, await accounts.login('ann', PASSWORD))
		self.assertEqual((await other.post(f'/api/teams/{team}/webhook/test')).status_code, 403)


	async def test_health(self):
		'''/health answers ok without signing in, and 503 when the database is unreachable.'''

		r = await Client().get('/health')
		self.assertEqual((r.status_code, r.get_data(as_text=True)), (200, 'ok'))
		real, kanban.connect = kanban.connect, lambda *a, **k: (_ for _ in ()).throw(OSError('down'))
		try:
			self.assertEqual((await Client().get('/health')).status_code, 503)
		finally:
			kanban.connect = real


	async def test_export_download(self):
		'''/api/export downloads JSON named after the project, or everything as kanopy-export.json.'''

		pid = (await self.client.post('/api/projects', json={'path': 'Code/My App'})).json['id']
		r   = await self.client.get(f'/api/export?project={pid}')
		self.assertEqual((r.status_code, r.headers['Content-Disposition']), (200, 'attachment; filename="kanopy-code-my-app.json"'))
		self.assertEqual([p['path'] for p in r.json['projects']], ['Code/My App'])
		self.assertIn('kanopy-export.json', (await self.client.get('/api/export')).headers['Content-Disposition'])
		self.assertEqual((await Client().get('/api/export')).status_code, 401)


	async def test_expired_fail_entries_dropped(self):
		'''Addresses whose failed sign-ins have all expired are forgotten on the next sign-in.'''

		app.FAILS['192.0.2.9'] = [time.monotonic() - app.FAIL_WINDOW - 1]
		await Client().post('/api/login', json={'username': 'ann', 'password': 'wrong'})
		self.assertNotIn('192.0.2.9', app.FAILS)


	async def test_account_limit_across_addresses(self):
		'''Wrong passwords from many addresses pause that one account's password sign-in and push its owner once; other accounts are unaffected.'''

		await accounts.user_update(await accounts.user_by_session(await accounts.login('ann', PASSWORD)), {'ntfy_topic': 'ann-topic'})
		for i in range(app.ACCOUNT_LIMIT):
			self.assertEqual((await Client().post('/api/login', json={'username': 'ann', 'password': 'wrong'}, environ_base={'REMOTE_ADDR': f'198.51.100.{i}'})).status_code, 403)
		r = await Client().post('/api/login', json={'username': 'Ann', 'password': PASSWORD}, environ_base={'REMOTE_ADDR': '203.0.113.50'})
		self.assertEqual(r.status_code, 403)
		self.assertIn('paused', r.json['error'])
		for _ in range(20):
			if self.pushes:
				break
			await asyncio.sleep(.05)
		self.assertEqual([(p['user'], p['title']) for p in self.pushes], [('ann', 'kanopy sign-in paused')])


	async def test_trusted_device_skips_pause(self):
		'''A browser that signed in with the password before can still sign in while the account is paused; a forged cookie or a new password ends that.'''

		mine = Client()
		self.assertEqual((await mine.post('/api/login', json={'username': 'ann', 'password': PASSWORD}, environ_base={'REMOTE_ADDR': '203.0.113.7'})).status_code, 200)
		device = mine.get_cookie(app.DEVICE_COOKIE)
		self.assertTrue(device and device.value)
		for i in range(app.ACCOUNT_LIMIT):
			await Client().post('/api/login', json={'username': 'ann', 'password': 'wrong'}, environ_base={'REMOTE_ADDR': f'198.51.100.{i}'})
		self.assertEqual((await mine.post('/api/login', json={'username': 'ann', 'password': PASSWORD}, environ_base={'REMOTE_ADDR': '203.0.113.7'})).status_code, 200)
		forged = Client()
		forged.set_cookie(app.DEVICE_COOKIE, 'f' * 64)
		self.assertIn('paused', (await forged.post('/api/login', json={'username': 'ann', 'password': PASSWORD}, environ_base={'REMOTE_ADDR': '203.0.113.8'})).json['error'])
		await accounts.user_reset(self.root, self.ann['id'], 'anotherpassword1')
		self.assertIn('paused', (await mine.post('/api/login', json={'username': 'ann', 'password': 'anotherpassword1'}, environ_base={'REMOTE_ADDR': '203.0.113.7'})).json['error'])


	async def test_login_cookie_and_rate_limit(self):
		'''Sign-in sets an HttpOnly SameSite cookie; five failures lock the address out.'''

		anon = Client()
		r    = await anon.post('/api/login', json={'username': 'ann', 'password': PASSWORD})
		self.assertEqual(r.status_code, 200)
		cookie = r.headers['Set-Cookie']
		self.assertIn('HttpOnly', cookie)
		self.assertIn('SameSite=Lax', cookie)
		self.assertEqual((await anon.get('/api/me')).json['username'], 'ann')
		await anon.post('/api/logout')
		self.assertEqual((await anon.get('/api/me')).status_code, 401)
		for _ in range(app.FAIL_LIMIT):
			self.assertEqual((await anon.post('/api/login', json={'username': 'ann', 'password': 'wrong'})).status_code, 403)
		r = await anon.post('/api/login', json={'username': 'ann', 'password': PASSWORD})
		self.assertEqual(r.status_code, 403)
		self.assertIn('too many', r.json['error'])


	async def test_error_codes(self):
		'''Lookup errors are 404, permission errors 403, validation errors 400.'''

		self.assertEqual((await self.client.get('/api/tasks/99999')).status_code, 404)
		self.assertEqual((await self.client.post('/api/projects', json={'path': ''})).status_code, 400)
		self.assertEqual((await Client().get('/api/settings', headers={'X-Key': self.key})).status_code, 403)


	async def test_actor_cleared_after_request(self):
		'''The signed-in user does not leak past the request.'''

		await self.client.get('/api/me')
		self.assertIsNone(kanban.ACTOR.get())


class TestOpenApi(unittest.TestCase):
	'''static/openapi.json matches the routes the app serves.'''

	def setUp(self):
		'''Load the spec and the app's routes as (path, method) pairs in OpenAPI form.'''

		with open(app.STATIC / 'openapi.json') as f:
			self.spec = json.load(f)
		self.documented = {(path, method.upper()) for path, ops in self.spec['paths'].items() for method in ops}
		self.served     = {(re.sub(r'<(?:\w+:)?(\w+)>', r'{\1}', rule.rule), method) for rule in app.app.url_map.iter_rules() if rule.rule.startswith(('/api/', '/mcp', '/health')) for method in rule.methods - {'HEAD', 'OPTIONS'}}


	def test_version_matches(self):
		'''The spec's version is the running version, so a release cannot ship it stale.'''

		self.assertEqual(self.spec['info']['version'], app.__version__)


	def test_every_route_documented(self):
		'''Every route is in the spec, and the spec lists nothing the app does not serve.'''

		self.assertEqual(sorted(self.served - self.documented), [], 'routes missing from static/openapi.json')
		self.assertEqual(sorted(self.documented - self.served), [], 'static/openapi.json lists routes the app does not serve')


	def test_security_matches_auth(self):
		'''Routes marked cookie-only are the ones API tokens are refused on, and routes marked open are the ones that work signed out.'''

		for path, ops in self.spec['paths'].items():
			sample = re.sub(r'\{\w+\}', '1', path)
			for method, operation in ops.items():
				security = operation.get('security')
				with self.subTest(path=path, method=method):
					self.assertEqual(security == [{'session': []}], bool(app.TOKEN_DENY.match(sample)) and not sample.startswith(app.OPEN))
					if sample.startswith('/api/'):
						self.assertEqual(security == [], sample.startswith(app.OPEN))


class TestSetup(Base):
	'''First-run page.'''

	async def test_setup(self):
		'''Setup on an empty board makes the admin and signs in, once.'''

		c = Client()
		self.assertTrue((await c.get('/api/setup')).json['needed'])
		self.assertEqual((await c.post('/api/setup', json={'username': 'root', 'password': PASSWORD})).status_code, 403) # no setup key
		self.assertEqual((await c.post('/api/setup', json={'username': 'root', 'password': PASSWORD, 'token': accounts.SETUP_KEY})).status_code, 200)
		self.assertTrue((await c.get('/api/me')).json['is_admin'])
		self.assertEqual((await c.post('/api/setup', json={'username': 'two', 'password': PASSWORD, 'token': accounts.SETUP_KEY})).status_code, 403)


class TestRoutes(AppBase):
	'''REST endpoints used by the web UI.'''

	async def test_task_lifecycle(self):
		'''Create, update, comment, attach, link, bulk, reorder, trash and restore over HTTP.'''

		c   = self.client
		pid = (await c.post('/api/projects', json={'path': 'Web/app', 'folder': '~/app'})).json['id']
		t   = (await c.post('/api/tasks', json={'project_id': pid, 'title': 'one'})).json
		u   = (await c.patch(f'/api/tasks/{t["id"]}', json={'priority': 3, 'labels': ['host:pi']})).json
		self.assertEqual((u['priority'], u['labels']), (3, ['host:pi']))
		self.assertEqual((await c.post(f'/api/tasks/{t["id"]}/comments', json={'body': 'hi'})).json['comments'][0]['author'], 'root')
		up = (await c.post(f'/api/tasks/{t["id"]}/attachments', data={'file': (io.BytesIO(b'data'), 'a.txt', 'text/plain')}, content_type='multipart/form-data')).json
		aid = up['attachments'][0]['id']
		r = await c.get(f'/api/attachments/{aid}')
		self.assertEqual((r.data, r.headers['X-Content-Type-Options']), (b'data', 'nosniff'))
		self.assertTrue(r.headers['Content-Disposition'].startswith('attachment;'))
		two = (await c.post('/api/tasks', json={'project_id': pid, 'title': 'two'})).json
		self.assertEqual((await c.post(f'/api/tasks/{t["id"]}/links', json={'kind': 'related', 'other': two['id']})).json['links'][0]['id'], two['id'])
		self.assertEqual((await c.delete(f'/api/tasks/{t["id"]}/links?kind=related&other={two["id"]}')).json['links'], [])
		self.assertEqual((await c.post('/api/reorder', json={'status': 'doing', 'ids': [two['id']]})).json, {'ok': True})
		self.assertEqual((await c.post('/api/tasks/bulk', json={'ids': [two['id']], 'status': 'done'})).json, {'changed': 1})
		self.assertEqual(len((await c.get(f'/api/tasks?project={pid}')).json['tasks']), 2)
		found = (await c.get('/api/search?q=one')).json
		self.assertEqual((found['results'][0]['id'], found['total']), (t['id'], 1))
		capped = (await c.get(f'/api/tasks?project={pid}&done_limit=0')).json
		self.assertEqual((len(capped['tasks']), capped['done_total']), (1, 1))
		slim = (await c.get(f'/api/tasks?project={pid}&brief=1')).json['tasks']
		self.assertEqual((len(slim), 'title' in slim[0], 'description' in slim[0]), (2, True, False))
		self.assertTrue((await c.get(f'/api/projects/{pid}/activity')).json['events'])
		self.assertEqual((await c.delete(f'/api/tasks/{t["id"]}')).json, {'ok': True})
		trash = (await c.get('/api/trash')).json
		self.assertEqual((trash['days'], trash['trash'][0]['task_id']), (kanban.TRASH_DAYS, t['id']))
		back = (await c.post(f'/api/trash/{trash["trash"][0]["id"]}/restore')).json
		self.assertEqual(back['id'], t['id'])
		self.assertEqual((await c.delete(f'/api/attachments/{back["attachments"][0]["id"]}')).json['attachments'], [])


	async def test_projects_labels_repeats(self):
		'''Project, label and repeat endpoints.'''

		c   = self.client
		pid = (await c.post('/api/projects', json={'path': 'P'})).json['id']
		self.assertEqual((await c.patch(f'/api/projects/{pid}', json={'description': 'd'})).json['id'], pid)
		self.assertIn('P', [p['path'] for p in (await c.get('/api/projects')).json['projects']])
		self.assertEqual((await c.post('/api/projects/order', json={'parent_id': None, 'ids': [pid]})).json, {'ok': True})
		self.assertEqual((await c.post('/api/labels', json={'name': 'host:x', 'global': True})).json, {'ok': True})
		self.assertEqual((await c.patch('/api/labels', json={'name': 'host:x', 'color': '#112233'})).json, {'ok': True})
		self.assertIn('host:x', [l['name'] for l in (await c.get('/api/labels')).json['labels']])
		self.assertEqual((await c.delete('/api/labels?name=host:x')).json, {'ok': True})
		self.assertEqual((await c.get('/api/repeats?from=2026-01-01&to=2026-01-31')).json, {'dates': {}})
		self.assertEqual((await c.delete(f'/api/projects/{pid}')).json, {'ok': True})


	async def test_accounts_endpoints(self):
		'''Invites, sign-up, teams, shares, tokens, profile and users over HTTP.'''

		c   = self.client
		inv = (await c.post('/api/invites')).json
		self.assertIn('/#/invite/', inv['url'])
		anon = Client()
		self.assertEqual((await anon.get(f'/api/invites/check/{inv["token"]}')).json, {'ok': True})
		self.assertEqual((await anon.post('/api/signup', json={'token': inv['token'], 'username': 'cat', 'password': PASSWORD})).status_code, 200)
		self.assertEqual((await anon.get('/api/me')).json['username'], 'cat')
		self.assertEqual((await c.get('/api/invites')).json['invites'][0]['used_by'], 'cat')
		self.assertEqual((await c.post('/api/teams', json={'name': 'crew'})).json['teams'][0]['name'], 'crew')
		team = (await c.get('/api/teams')).json['teams'][0]['id']
		self.assertEqual(len((await c.post(f'/api/teams/{team}/members', json={'username': 'ann'})).json['teams'][0]['members']), 2)
		self.assertEqual((await c.patch(f'/api/teams/{team}/members/{self.ann["id"]}', json={'owner': True})).status_code, 200)
		self.assertEqual((await c.delete(f'/api/teams/{team}/members/{self.ann["id"]}')).status_code, 200)
		self.assertEqual((await c.delete(f'/api/teams/{team}')).json, {'teams': []})
		pid   = (await c.post('/api/projects', json={'path': 'S'})).json['id']
		share = (await c.post(f'/api/projects/{pid}/shares', json={'username': 'ann', 'role': 'viewer'})).json['shares'][-1]
		self.assertEqual((await c.get(f'/api/projects/{pid}/shares')).json['shares'][-1]['name'], 'ann')
		self.assertEqual((await c.delete(f'/api/shares/{share["id"]}')).status_code, 200)
		tok = (await c.post('/api/tokens', json={'name': 'x'})).json
		self.assertEqual((await c.get('/api/tokens')).json['tokens'][0]['name'], 'x')
		self.assertEqual((await c.delete(f'/api/tokens/{tok["id"]}')).json, {'ok': True})
		self.assertEqual((await c.patch('/api/me', json={'ntfy_topic': 'root-t'})).json['ntfy_topic'], 'root-t')
		r = await c.put('/api/me/avatar', data={'file': (io.BytesIO(b'img'), 'a.png', 'image/png')}, content_type='multipart/form-data')
		self.assertIsNotNone(r.json['avatar_at'])
		self.assertEqual((await c.get(f'/api/users/{self.root["id"]}/avatar')).data, b'img')
		await self.user('eve')
		eve = Client()
		eve.set_cookie(app.COOKIE, await accounts.login('eve', PASSWORD))
		self.assertEqual((await eve.get(f'/api/users/{self.root["id"]}/avatar')).status_code, 404) # shares nothing with root, so cannot see root
		self.assertIsNone((await c.delete('/api/me/avatar')).json['avatar_at'])
		self.assertEqual((await c.post(f'/api/users/{self.ann["id"]}/password', json={'password': 'resetpassword'})).json, {'ok': True})
		self.assertIn('ann', [u['username'] for u in (await c.get('/api/users')).json['users']])
		self.assertEqual(set((await c.get(f'/api/users/{self.ann["id"]}/footprint')).json), {'projects', 'tasks', 'shared', 'tags'})
		self.assertNotIn('ann', [u['username'] for u in (await c.delete(f'/api/users/{self.ann["id"]}')).json['users']])
		self.assertEqual((await c.get('/api/notifications')).json, {'notifications': [], 'unread': 0})
		self.assertEqual((await c.post('/api/notifications/read', json={})).json['unread'], 0)


	async def test_bad_uploads_and_invite_revoke(self):
		'''Uploads without a file are 400; invites revoke over HTTP.'''

		t = await self.task()
		self.assertEqual((await self.client.post(f'/api/tasks/{t["id"]}/attachments', data={}, content_type='multipart/form-data')).status_code, 400)
		self.assertEqual((await self.client.put('/api/me/avatar', data={}, content_type='multipart/form-data')).status_code, 400)
		inv = (await self.client.post('/api/invites')).json
		self.assertEqual((await self.client.delete(f'/api/invites/{inv["id"]}')).json, {'ok': True})


	async def test_test_push(self):
		'''Anyone can send a test push to their own topic; no topic or a failing push is a 400, with the reason shown to admins only.'''

		self.assertEqual((await self.client.post('/api/me/test')).status_code, 400) # no topic yet
		await self.client.patch('/api/me', json={'ntfy_topic': 'root-t'})
		self.assertEqual((await self.client.post('/api/me/test')).json, {'ok': True})
		self.assertEqual((self.pushes[-1]['title'], self.pushes[-1]['topic']), ('kanopy test', 'root-t'))

		async def boom(*args, **kwargs):
			raise OSError('unreachable')

		notify.send = boom
		r = await self.client.post('/api/me/test')
		self.assertEqual(r.status_code, 400)
		self.assertIn('unreachable', r.json['error']) # an admin sees why
		other = Client()
		other.set_cookie(app.COOKIE, await accounts.login('ann', PASSWORD))
		await other.patch('/api/me', json={'ntfy_topic': 'ann-t'})
		r = await other.post('/api/me/test')
		self.assertEqual(r.status_code, 400)
		self.assertNotIn('unreachable', r.json['error']) # anyone else gets no connection details to probe ports with


	async def test_settings_admin_only(self):
		'''Board times need an admin, and unknown keys are ignored.'''

		self.assertEqual((await self.client.put('/api/settings', json={'due_time': '07:15', 'ntfy_topic': 't'})).status_code, 200)
		conf = (await self.client.get('/api/settings')).json
		self.assertEqual(conf['due_time'], '07:15')
		self.assertNotIn('ntfy_topic', conf)
		self.assertEqual((await Client().put('/api/settings', json={}, headers={'X-Key': self.key})).status_code, 403)


	async def test_version_check(self):
		'''Admins see the running version against the newest GitHub release; the answer is cached, failures stay quiet, and the check can be turned off.'''

		calls, reply = [], {'tag_name': 'v99.0.0'}
		async def fake():
			calls.append(1)
			if isinstance(reply, Exception):
				raise reply
			return reply['tag_name']
		real, app.release_tag = app.release_tag, fake
		try:
			app.LATEST.update(tag=None, at=-1e9)
			v = (await self.client.get('/api/version')).json
			self.assertEqual((v['current'], v['latest'], v['outdated']), (app.__version__, 'v99.0.0', True))
			await self.client.get('/api/version')
			self.assertEqual(len(calls), 1) # cached
			app.LATEST.update(tag=None, at=-1e9)
			reply = {'tag_name': 'v' + app.__version__}
			self.assertFalse((await self.client.get('/api/version')).json['outdated'])
			app.LATEST.update(tag=None, at=-1e9)
			reply = OSError('offline')
			with self.assertLogs(level='WARNING'):
				self.assertEqual((await self.client.get('/api/version')).json['latest'], None)
			app.LATEST.update(tag=None, at=-1e9)
			app.UPDATE_CHECK = False
			before = len(calls)
			self.assertEqual((await self.client.get('/api/version')).json, {'current': app.__version__, 'latest': None, 'outdated': False, 'check': False})
			self.assertEqual(len(calls), before)
		finally:
			app.release_tag, app.UPDATE_CHECK = real, True
			app.LATEST.update(tag=None, at=-1e9)
		self.assertEqual((await Client().get('/api/version', headers={'X-Key': self.key})).status_code, 403)


	async def test_revision(self):
		'''Writes bump the revision, reads and failed writes do not, and every response carries it.'''

		start = (await self.client.get('/api/revision')).json['revision']
		r     = await self.client.post('/api/projects', json={'path': 'R'})
		self.assertEqual(int(r.headers['X-Revision']), start + 1)
		self.assertEqual(int(r.headers['X-Revision-Was']), start)
		self.assertNotIn('X-Revision-Was', (await self.client.get('/api/projects')).headers)
		await self.client.post('/api/projects', json={'path': ''})
		self.assertEqual((await self.client.get('/api/revision')).json['revision'], start + 1)
		await self.rpc('tools/call', {'name': 'list_tasks', 'arguments': {}})
		self.assertEqual((await self.client.get('/api/revision')).json['revision'], start + 1)
		await self.rpc('tools/call', {'name': 'manage_labels', 'arguments': {}})
		await self.rpc('tools/call', {'name': 'list_notifications', 'arguments': {}})
		await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'id': 99999, 'title': 'x'}}) # fails: no such task
		self.assertEqual((await self.client.get('/api/revision')).json['revision'], start + 1)
		await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'project': 'Ann', 'title': 'x'}})
		self.assertEqual((await self.client.get('/api/revision')).json['revision'], start + 2)


	async def test_description_clash(self):
		'''A web save whose starting text is out of date is refused with the newer text; a matching one saves.'''

		t = await self.task(description='v1')
		await kanban.task_update(t['id'], {'description': 'v2 from an agent'})
		r = await self.client.patch(f'/api/tasks/{t["id"]}', json={'description': 'mine', 'description_was': 'v1'})
		self.assertEqual((r.status_code, r.json['description']), (409, 'v2 from an agent'))
		self.assertEqual((await kanban.task(t['id']))['description'], 'v2 from an agent')
		r = await self.client.patch(f'/api/tasks/{t["id"]}', json={'description': 'mine', 'description_was': 'v2 from an agent'})
		self.assertEqual(r.json['description'], 'mine')
		self.assertEqual((await self.client.patch(f'/api/tasks/{t["id"]}', json={'description': 'forced'})).json['description'], 'forced')


	async def test_context(self):
		'''The session hook endpoint returns the briefing as plain text, and the after-commit note as Claude Code hook JSON (nothing when it is empty).'''

		pid = (await self.client.post('/api/projects', json={'path': 'Here', 'folder': '/here'})).json['id']
		r   = await self.client.get('/api/context?cwd=/here/sub')
		self.assertEqual(r.mimetype, 'text/plain')
		self.assertTrue(r.get_data(as_text=True).startswith('kanopy project for this directory: Here'))
		await self.client.post('/api/tasks', json={'project_id': pid, 'title': 'claimed', 'status': 'doing', 'description': '- [ ] next step'})
		r = await self.client.get('/api/context?cwd=/here&commit=Version+1.0&first=1&format=claude')
		self.assertEqual(r.json['hookSpecificOutput']['hookEventName'], 'PostToolUse')
		self.assertIn('- [ ] next step', r.json['hookSpecificOutput']['additionalContext'])
		self.assertEqual((await self.client.get('/api/context?cwd=/nowhere&commit=x&format=claude')).get_data(), b'') # nothing to say: no output at all


class TestMcpEndpoint(AppBase):
	'''MCP over HTTP.'''

	async def test_needs_token(self):
		'''Tool calls take API tokens only, never cookies; without a token only the handshake and the tool list answer, and the board's instructions stay private.'''

		call = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'list_projects', 'arguments': {}}}
		self.assertEqual((await self.client.post('/mcp', json=call)).status_code, 401)
		self.assertEqual((await Client().post('/mcp', json=dict(call, method='resources/list'))).status_code, 401)
		self.assertEqual((await self.rpc('ping', key='bk_wrong')).status_code, 401)
		self.assertEqual((await self.rpc('ping')).json['result'], {})
		anon = Client()
		init = (await anon.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})).json['result']
		self.assertEqual((init['serverInfo']['name'], 'instructions' in init), ('kanopy', False))
		self.assertIn('instructions', (await self.rpc('initialize')).json['result'])
		self.assertIn('save_task', [t['name'] for t in (await anon.post('/mcp', json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})).json['result']['tools']])
		self.assertEqual((await anon.post('/mcp', json={'jsonrpc': '2.0', 'method': 'notifications/initialized'})).status_code, 202)


	async def test_notification_is_202(self):
		'''JSON-RPC notifications get an empty 202.'''

		r = await self.rpc('notifications/initialized', rid=None)
		self.assertEqual((r.status_code, r.data), (202, b''))


	async def test_agent_tag(self):
		'''Comments from an agent are tagged with its token's user, admins included; the agent name is sanitized for history.'''

		self.act(self.ann)
		t = await self.task('Ann', 'x')
		self.act(None)
		await self.rpc('tools/call', {'name': 'add_comment', 'arguments': {'id': t['id'], 'text': 'hi'}}, agent='Clau de!!')
		task = await kanban.task(t['id'])
		self.assertEqual(task['comments'][0]['author'], 'claude (ann)')
		self.assertEqual(task['history'][0]['agent'], 'claude')
		self.assertIsNone(kanban.AGENT.get())
		root_key = (await accounts.token_create(self.root, 'claude'))['token']
		self.assertTrue((await self.rpc('tools/call', {'name': 'add_comment', 'arguments': {'id': t['id'], 'text': 'hi'}}, key=root_key)).json['result']['isError']) # ann's private project is hidden from admins too
		await accounts.share_add(t['project_id'], 'editor', 'root')
		await self.rpc('tools/call', {'name': 'add_comment', 'arguments': {'id': t['id'], 'text': 'hi'}}, key=root_key)
		self.assertEqual((await kanban.task(t['id']))['comments'][-1]['author'], 'claude (root)')


	async def test_session_ids(self):
		'''initialize hands out a session id that later requests send back, so two sessions claim as different workers.'''

		sid = (await self.rpc('initialize', {'protocolVersion': '2025-06-18'})).headers['Mcp-Session-Id']
		self.assertRegex(sid, r'^[0-9a-f]{6}$')
		self.act(self.ann)
		t = await self.task('Ann', 'x')
		self.act(None)

		async def call(s, take=False):
			return (await self.client.post('/mcp', json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'save_task', 'arguments': {'id': t['id'], 'status': 'doing', 'take': take}}}, headers={'X-Key': self.key, 'X-Agent': 'claude', 'Mcp-Session-Id': s})).json['result']

		self.assertIn(f'by:claude(ann)#{sid}', (await call(sid))['content'][0]['text'])
		self.assertTrue((await call('other1'))['isError'])
		self.assertEqual((await kanban.task(t['id']))['claimed_by'], f'claude (ann) #{sid}')


	async def test_read_only_token(self):
		'''A read-only token can read over REST and MCP but every write is refused.'''

		ro   = (await accounts.token_create(self.ann, 'reader', 'viewer'))['token']
		anon = Client()
		self.assertEqual((await anon.get('/api/projects', headers={'X-Key': ro})).status_code, 200)
		r = await anon.post('/api/projects', json={'path': 'Nope'}, headers={'X-Key': ro})
		self.assertEqual((r.status_code, r.json['error']), (403, 'this API token is read-only'))
		out = (await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'project': 'Ann', 'title': 'x'}}, key=ro)).json['result']
		self.assertTrue(out['isError'])
		self.assertEqual(len((await self.rpc('tools/list', key=ro)).json['result']['tools']), 5)
		self.assertTrue((await self.client.get('/api/tokens')).json is not None)
		self.assertEqual((await accounts.tokens(self.ann))[-1]['role'], 'viewer')


	async def test_limited_token(self):
		'''A token limited to one project and the editor role sees and edits only that project, never above editor, never account endpoints, and cannot make top-level projects.'''

		self.act(self.ann)
		work  = (await kanban.project_save('Work'))['id']
		await kanban.project_save('Private')
		inner = await self.task('Work/api', 'inner')
		self.act(None)
		key  = (await accounts.token_create(self.ann, 'scoped', 'editor', [work]))['token']
		anon = Client()
		self.assertEqual(sorted(p['path'] for p in (await anon.get('/api/projects', headers={'X-Key': key})).json['projects']), ['Work', 'Work/api'])
		self.assertEqual({p['role'] for p in (await anon.get('/api/projects', headers={'X-Key': key})).json['projects']}, {kanban.EDIT})
		self.assertIn('[Work/api] new', (await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'project': 'Work/api', 'title': 'new'}}, key=key)).json['result']['content'][0]['text'])
		self.assertTrue((await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'project': 'Private', 'title': 'x'}}, key=key)).json['result']['isError'])
		self.assertTrue((await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'project': 'Elsewhere', 'title': 'x'}}, key=key)).json['result']['isError'])
		self.assertEqual((await anon.delete(f'/api/projects/{work}', headers={'X-Key': key})).status_code, 403) # owner-only, above the token's role
		self.assertIn('update_project', [t['name'] for t in (await self.rpc('tools/list', key=key)).json['result']['tools']]) # listed so it can set its own folder
		self.assertFalse((await self.rpc('tools/call', {'name': 'update_project', 'arguments': {'project': 'Work', 'folder': '~/work'}}, key=key)).json['result'].get('isError'))
		self.assertTrue((await self.rpc('tools/call', {'name': 'update_project', 'arguments': {'project': 'Work', 'description': 'x'}}, key=key)).json['result']['isError']) # the rest is above an editor token
		r = await anon.post('/api/tokens', json={'name': 'escape'}, headers={'X-Key': key})
		self.assertEqual(r.status_code, 403)
		self.assertEqual((await anon.get('/api/me', headers={'X-Key': self.key})).status_code, 403) # even a full token stays off account endpoints
		self.assertEqual((await self.rpc('tools/call', {'name': 'get_task', 'arguments': {'id': inner['id']}}, key=key)).json['result'].get('isError'), None)
		self.assertEqual((await accounts.tokens(self.ann))[-1]['projects'], ['Work'])


	async def test_token_create_checks(self):
		'''Tokens take only known roles and projects the user can see; an admin's limited token is not an admin.'''

		with self.assertRaises(ValueError):
			await accounts.token_create(self.ann, 'x', 'god')
		self.act(self.root)
		theirs = (await kanban.project_save('RootOnly'))['id']
		self.act(None)
		with self.assertRaises(PermissionError):
			await accounts.token_create(self.ann, 'x', 'editor', [theirs])
		key  = (await accounts.token_create(self.root, 'scoped', 'manager', [theirs]))['token']
		user = await accounts.user_by_token(key)
		self.assertEqual((user['is_admin'], user['token_level']), (0, kanban.MANAGE))
		self.act(user)
		self.assertEqual([p['path'] for p in await kanban.projects()], ['RootOnly'])
		with self.assertRaises(PermissionError):
			kanban.need_admin()


	async def test_tools_list_and_call(self):
		'''tools/list and tools/call work end to end as the token's user.'''

		self.assertIn('save_task', [t['name'] for t in (await self.rpc('tools/list')).json['result']['tools']])
		out = (await self.rpc('tools/call', {'name': 'save_task', 'arguments': {'project': 'Ann', 'title': 'from mcp'}})).json['result']['content'][0]['text']
		self.assertIn('[Ann] from mcp', out)
		self.act(self.ann)
		self.assertEqual((await kanban.projects())[0]['role'], kanban.OWN)



if __name__ == '__main__':
	unittest.main()
