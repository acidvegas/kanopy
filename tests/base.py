#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/base.py

import gzip
import json
import os
import tempfile
import unittest

from pathlib import Path

from werkzeug.datastructures import FileStorage

from kanopy import accounts
from kanopy import app
from kanopy import database
from kanopy import kanban
from kanopy import mcp_server
from kanopy import notify


PASSWORD = 'password123'
POSTGRES = os.environ.get('KANOPY_TEST_DATABASE') # a throwaway postgresql:// database to run the suite against; it is wiped before every test
HASH     = accounts.password_hash(PASSWORD) # scrypt is slow, so every test user shares one hash


class Base(unittest.IsolatedAsyncioTestCase):
	'''Fresh database in a temporary directory per test, with ntfy pushes recorded instead of sent.'''

	async def asyncSetUp(self):
		'''Point kanban at an empty database and stub out network pushes.'''

		self.dir        = tempfile.TemporaryDirectory()
		self.old        = (kanban.DB, kanban.DATABASE, kanban.BACKUPS, notify.send)
		kanban.DB       = Path(self.dir.name) / 'kanban.db'
		kanban.DATABASE = POSTGRES or str(kanban.DB)
		kanban.BACKUPS  = Path(self.dir.name) / 'backups'
		if POSTGRES:
			async with kanban.connect() as db:
				await db.executescript('DROP SCHEMA public CASCADE; CREATE SCHEMA public;')
		else:
			assert kanban.connect().target.startswith(self.dir.name), 'tests must never touch a real database'
		self.pushes     = []
		notify.send     = self.push
		await kanban.init()
		mcp_server.SEEN.clear()
		app.FAILS.clear()
		app.MADE.clear()
		app.STARTS.clear()
		app.ACCOUNT_FAILS.clear()
		app.CODE_FAILS.clear()
		kanban.ACTOR.set(None)
		kanban.AGENT.set(None)


	async def asyncTearDown(self):
		'''Restore module state, close pooled connections (PostgreSQL ones belong to this test's event loop) and remove the database.'''

		await database.pools_close()
		await notify.session_close()

		kanban.DB, kanban.DATABASE, kanban.BACKUPS, notify.send = self.old
		kanban.ACTOR.set(None)
		kanban.AGENT.set(None)
		kanban.SESSION.set(None)
		self.dir.cleanup()


	async def push(self, user: dict, title: str, message: str, task_id: int = None, priority: int = 3, tags: str = '', comment_id: int = None):
		'''Record an ntfy push instead of sending it; stands in for notify.send.'''

		self.pushes.append({'title': title, 'message': message, 'task_id': task_id, 'comment_id': comment_id, 'topic': user['ntfy_topic'], 'server': user.get('ntfy_url'), 'token': user.get('ntfy_token'), 'user': user['username']})


	def act(self, user: dict = None):
		'''
		Make every following call run as this user (None = the system, full access).

		:param user: User dict
		'''

		kanban.ACTOR.set(user)


	async def mcp(self, name: str, args: dict = None, agent: str = 'claude') -> str:
		'''
		Call an MCP tool through the JSON-RPC handler and return its text; raises AssertionError text on tool errors.

		:param name: Tool name
		:param args: Tool arguments
		:param agent: Agent tag
		'''

		reply  = await mcp_server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args or {}}}, agent)
		result = reply['result']
		text   = result['content'][0]['text']

		if result.get('isError'):
			raise ToolError(text)

		return text


	async def task(self, project: str = 'Work', title: str = 'task', **fields) -> dict:
		'''
		Create a task (creating its project path when needed) as the current actor.

		:param project: Project path
		:param title: Task title
		'''

		pid = next((p['id'] for p in await kanban.projects() if p['path'] == project), None) or (await kanban.project_save(project))['id']

		return await kanban.task_create({'project_id': pid, 'title': title, **fields})


	async def user(self, name: str, admin: bool = False) -> dict:
		'''
		Create a user and return them as the signed-in user dict.

		:param name: Username
		:param admin: Make them an admin
		'''

		async with kanban.connect() as db:
			uid = (await db.execute('INSERT INTO users (username, password, is_admin, created) VALUES (?, ?, ?, ?)', (name, HASH, int(admin), kanban.now()))).lastrowid
			return dict((await db.execute(f'SELECT {accounts.PUBLIC} FROM users WHERE id = ?', (uid,))).fetchone())


def returns(value):
	'''
	Return an async stand-in for a patched function that answers value whatever it is called with.

	:param value: What the stand-in returns
	'''

	async def stub(*args, **kwargs):
		return value

	return stub


class ToolError(Exception):
	'''An MCP tool returned isError.'''


class Client:
	'''The app's test client with the werkzeug-style calls the tests use: get/post/put/patch/delete/open return a Reply whose body is already read.'''

	def __init__(self):
		self.client = app.app.test_client()


	async def open(self, path: str, method: str = 'GET', data=None, content_type: str = None, environ_base: dict = None, headers: dict = None, **kwargs) -> 'Reply':
		'''
		Send one request.

		:param path: Path and query
		:param method: HTTP method
		:param data: Raw body, or a dict of field -> (file, name, mime) for a multipart upload
		:param content_type: Content-Type of a raw body
		:param environ_base: REMOTE_ADDR sets the client address
		:param headers: Request headers
		'''

		headers = dict(headers or {})

		if isinstance(data, dict):
			kwargs['files'] = {key: FileStorage(f, filename=name, content_type=mime) for key, (f, name, mime) in data.items()}
			if not data:
				headers['Content-Type'] = content_type
		elif data is not None:
			kwargs['data'] = data
			headers.update({'Content-Type': content_type, 'Content-Length': str(len(data))}) # as a browser sends them

		if environ_base:
			kwargs['scope_base'] = {'client': (environ_base['REMOTE_ADDR'], 0)}

		resp = await self.client.open(path, method=method, headers=headers, **kwargs)

		return Reply(resp.status_code, resp.headers, await resp.get_data())


	async def get(self, path: str, **kwargs) -> 'Reply':
		return await self.open(path, 'GET', **kwargs)


	async def post(self, path: str, **kwargs) -> 'Reply':
		return await self.open(path, 'POST', **kwargs)


	async def put(self, path: str, **kwargs) -> 'Reply':
		return await self.open(path, 'PUT', **kwargs)


	async def patch(self, path: str, **kwargs) -> 'Reply':
		return await self.open(path, 'PATCH', **kwargs)


	async def delete(self, path: str, **kwargs) -> 'Reply':
		return await self.open(path, 'DELETE', **kwargs)


	def set_cookie(self, key: str, value: str):
		self.client.set_cookie('localhost', key, value)


	def get_cookie(self, key: str):
		return next((c for c in self.client.cookie_jar if c.name == key), None)


class Reply:
	'''A finished test response.'''

	def __init__(self, status_code: int, headers, data: bytes):
		self.status_code = status_code
		self.headers     = headers
		self.data        = data
		self.json        = json.loads(gzip.decompress(data) if headers.get('Content-Encoding') == 'gzip' else data) if headers.get('Content-Type', '').startswith('application/json') else None # as a browser reads it


	@property
	def mimetype(self) -> str:
		return self.headers.get('Content-Type', '').split(';')[0]


	def get_data(self, as_text: bool = False):
		return self.data.decode() if as_text else self.data
