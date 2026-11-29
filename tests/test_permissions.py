#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/test_permissions.py

import json
import re

from kanopy import accounts
from kanopy import app
from kanopy import kanban
from kanopy import mcp_server
from kanopy import twofactor

from .base import Base, PASSWORD


SECRET = 'zebra-secret-7' # in every name and text Ann owns, so any reply that leaks her data contains it


class TestOutsider(Base):
	'''Every API route and MCP tool, called by a signed-in stranger against another user's private data, must neither show it nor change it.'''

	def setUp(self):
		'''Ann owns a private project with a task, comment, attachment, label, team, share, token, invite-free board; Bob is a plain user with no access.'''

		super().setUp()
		self.root = self.user('root', admin=True)
		self.ann  = self.user('ann')
		self.bob  = self.user('bob')
		self.act(self.ann)
		kanban.label_create(f'mine:{SECRET}')
		self.t    = self.task(f'Ann/{SECRET}', f'task {SECRET}', description=f'notes {SECRET}', labels=['type:bug'])
		self.pid  = self.t['project_id']
		self.c    = kanban.comment_add(self.t['id'], 'ann', f'comment {SECRET}')
		self.f    = kanban.attachment_add(self.t['id'], f'{SECRET}.txt', 'text/plain', SECRET.encode())
		self.team = accounts.team_create(self.ann, f'team-{SECRET}')[0]
		accounts.share_add(self.pid, 'viewer', team=self.team['name'])
		self.tok  = accounts.token_create(self.ann, f'tok-{SECRET}')
		self.gone = self.task(f'Ann/{SECRET}', f'trashed {SECRET}')
		kanban.task_delete(self.gone['id'])
		self.act(None)
		self.before = self.snapshot()


	def snapshot(self) -> str:
		'''Everything of Ann's that a stranger might change, as one comparable string.'''

		self.act(self.ann)
		state = {'export': kanban.export(), 'teams': accounts.teams(self.ann), 'tokens': [{k: v for k, v in t.items() if k != 'used'} for t in accounts.tokens(self.ann)]}
		self.act(None)
		with kanban.connect() as db:
			state['users']  = [dict(r) for r in db.execute('SELECT id, username, password, is_admin FROM users WHERE id != ? ORDER BY id', (self.bob['id'],))] # Bob may change his own account
			state['trash']  = [dict(r) for r in db.execute('SELECT id, task_id FROM trash ORDER BY id')]
			state['labels'] = [dict(r) for r in db.execute('SELECT id, name, color, owner_id FROM labels ORDER BY id')]
			state['shares'] = [dict(r) for r in db.execute('SELECT * FROM shares ORDER BY id')]
		return json.dumps(state, sort_keys=True, default=str)


	def ids(self) -> dict:
		'''Path parameter values pointing at Ann's things.'''

		with kanban.connect() as db:
			trash = db.execute('SELECT id FROM trash').fetchone()['id']
			share = db.execute('SELECT id FROM shares WHERE project_id = ?', (self.pid,)).fetchone()['id']
		return {'task_id': self.t['id'], 'project_id': self.pid, 'attachment_id': self.f['id'], 'team_id': self.team['id'], 'share_id': share, 'token_id': self.tok['id'], 'trash_id': trash,
			'user_id': self.ann['id'], 'invite_id': 1, 'passkey_id': 1, 'session': 'x', 'name': 'oidc', 'token': SECRET}


	def body(self) -> dict:
		'''A request body naming Ann's things in every field a route might read.'''

		return {'title': 'x', 'description': 'x', 'body': 'x', 'text': 'x', 'name': 'x', 'status': 'done', 'priority': 1, 'project_id': self.pid, 'task_id': self.t['id'], 'other_id': self.t['id'],
			'kind': 'related', 'username': 'bob', 'role': 'owner', 'owner': True, 'url': 'https://example.com', 'labels': ['type:bug'], 'assignees': ['bob'], 'path': 'Ann/x', 'ids': [self.t['id']],
			'project': self.pid, 'archived': True, 'color': '#000000', 'folder': '~/x', 'keep_labels': True, 'password': PASSWORD, 'current_password': PASSWORD}


	def test_api_routes(self):
		'''No route shows Bob any of Ann's data, and after every route has run Ann's data is unchanged.'''

		spec   = json.loads((app.STATIC / 'openapi.json').read_text())
		ids    = self.ids()
		leaks  = []
		for path, ops in spec['paths'].items():
			if not path.startswith('/api/'):
				continue
			url = re.sub(r'\{(\w+)\}', lambda m: str(ids[m.group(1)]), path)
			for method in ops:
				client = app.app.test_client()
				client.set_cookie(app.COOKIE, accounts.session_create(self.bob['id'])) # a fresh session each call, so a sign-out route cannot end the run
				resp = client.open(url, method=method.upper(), json=None if method == 'get' else self.body())
				if SECRET in resp.get_data(as_text=True):
					leaks.append(f'{method.upper()} {path} ({resp.status_code})')
		self.assertEqual(leaks, [], 'routes that showed Bob Ann\'s data')
		self.assertEqual(self.snapshot(), self.before, 'a route let Bob change Ann\'s data')


	def test_mcp_tools(self):
		'''No MCP tool, called with Bob's token and Ann's ids, shows or changes her data.'''

		token = accounts.token_create(self.bob, 'claude')['token']
		self.act(None)
		args  = {'id': self.t['id'], 'ids': [self.t['id']], 'task': self.t['id'], 'other': self.t['id'], 'project': self.pid, 'title': 'x', 'description': 'x', 'append': 'x', 'text': 'x', 'comment': 'x',
			'status': 'done', 'path': 'Ann/x', 'kind': 'related', 'delete': 'type:bug', 'attachment': self.f['id'], 'restore': self.gone['id']}
		leaks = []
		for name, *_ in mcp_server.TOOLS:
			client = app.app.test_client()
			reply  = client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}}, headers={'X-Key': token, 'X-Agent': 'claude'})
			if SECRET in reply.get_data(as_text=True):
				leaks.append(name)
		self.assertEqual(leaks, [], 'tools that showed Bob Ann\'s data')
		self.assertEqual(self.snapshot(), self.before, 'a tool let Bob change Ann\'s data')
