#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/test_sso.py

import base64
import hashlib
import json
import time
import urllib.parse

from kanopy import accounts
from kanopy import app
from kanopy import kanban
from kanopy import notify
from kanopy import sso
from kanopy import twofactor

from .base import Base, PASSWORD


class TestSso(Base):
	'''GitHub, Google and OpenID Connect sign-in, signup and linking, with the providers faked.'''

	def setUp(self):
		'''Turn every provider on and answer their endpoints locally.'''

		super().setUp()
		self.old_sso = ({k: dict(v) for k, v in sso.PROVIDERS.items()}, sso.call)
		for name in sso.PROVIDERS:
			sso.PROVIDERS[name].update(id=f'{name}-id', secret=f'{name}-secret')
		sso.PROVIDERS['oidc'].update(issuer='https://git.example.com', authorize='', token='')
		self.github = {'id': 42, 'login': 'Octo.Cat'}
		self.google = {'sub': '1077', 'email': 'pat@example.com', 'aud': 'google-id', 'iss': 'https://accounts.google.com'}
		self.oidc   = {'sub': '7', 'preferred_username': 'Gitea.User', 'aud': ['oidc-id'], 'iss': 'https://git.example.com'}
		self.found  = {'issuer': 'https://git.example.com', 'authorization_endpoint': 'https://git.example.com/login/oauth/authorize', 'token_endpoint': 'https://git.example.com/login/oauth/access_token'}
		self.sent   = []
		sso.call    = self.fake
		sso.FLOWS.clear()
		sso.SIGNUPS.clear()
		self.root = self.user('root', admin=True)


	def tearDown(self):
		'''Put the real providers back.'''

		providers, sso.call = self.old_sso
		for name, conf in providers.items():
			sso.PROVIDERS[name].update(conf)
		super().tearDown()


	def fake(self, url: str, data: dict = None, token: str = None) -> dict:
		'''Stand in for the provider endpoints.'''

		self.sent.append((url, data, token))
		if url == sso.PROVIDERS['github']['token']:
			return {'access_token': 'gho_x'}
		if url == 'https://api.github.com/user':
			return dict(self.github)
		if url == 'https://git.example.com/.well-known/openid-configuration':
			if not self.found:
				raise OSError('connection refused')
			return dict(self.found)
		claims = self.oidc if url == self.found['token_endpoint'] else self.google
		body   = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b'=').decode()
		return {'id_token': f'e30.{body}.sig'}


	def flow(self, client, name: str = 'github', query: str = '') -> dict:
		'''
		Start a sign-in, come back from the provider, and return the #/sso fragment fields (or {'board': True}).

		:param client: Flask test client
		:param name: Provider
		:param query: Start query string
		'''

		start = client.get(f'/api/sso/{name}{query}')
		self.assertEqual(start.status_code, 302)
		url   = urllib.parse.urlsplit(start.headers['Location'])
		args  = dict(urllib.parse.parse_qsl(url.query))
		back  = client.get(f'/api/sso/{name}/callback?' + urllib.parse.urlencode({'code': 'abc', 'state': args['state']}))
		self.assertEqual(back.status_code, 302)
		where = back.headers['Location']
		if where.endswith('#/board/all'):
			return {'board': True}
		return dict(urllib.parse.parse_qsl(where.split('#/sso?', 1)[1]))


	def test_start_redirect(self):
		'''The start sends the browser to the provider with state, PKCE and the callback address; the token request proves the verifier.'''

		c     = app.app.test_client()
		start = c.get('/api/sso/google')
		url   = urllib.parse.urlsplit(start.headers['Location'])
		args  = dict(urllib.parse.parse_qsl(url.query))
		self.assertEqual(f'{url.scheme}://{url.netloc}{url.path}', sso.PROVIDERS['google']['authorize'])
		self.assertEqual((args['client_id'], args['redirect_uri'], args['code_challenge_method'], args['scope']), ('google-id', f'{notify.BASE_URL}/api/sso/google/callback', 'S256', 'openid email'))
		c.get('/api/sso/google/callback?' + urllib.parse.urlencode({'code': 'abc', 'state': args['state']}))
		verifier = self.sent[0][1]['code_verifier']
		self.assertEqual(base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode(), args['code_challenge'])
		self.assertEqual(self.sent[0][1]['client_secret'], 'google-secret')


	def test_off_without_config(self):
		'''A provider without an id and secret is not offered and cannot be started.'''

		sso.PROVIDERS['google'].update(id='', secret='')
		c = app.app.test_client()
		self.assertEqual([p['provider'] for p in c.get('/api/setup').json['sso']], ['github', 'oidc'])
		self.assertIn('not set up', urllib.parse.unquote_plus(c.get('/api/sso/google').headers['Location']))


	def test_invite_only_refuses_strangers(self):
		'''On an invite-only board an unknown GitHub account is turned away and no account is made.'''

		out = self.flow(app.app.test_client())
		self.assertIn('no kanopy account is linked', out['error'])
		self.assertEqual(len(accounts.users()), 1)


	def test_open_signup(self):
		'''With open signup an unknown account picks a username, gets no password, and signs in by GitHub after that.'''

		notify.save({'signup': 'open'})
		c   = app.app.test_client()
		out = self.flow(c)
		self.assertEqual((out['name'], out['username']), ('Octo.Cat', 'octocat'))
		self.assertEqual(c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'octo'}).status_code, 200)
		me = c.get('/api/me').json
		self.assertEqual((me['username'], me['password_set'], me['is_admin']), ('octo', False, 0))
		self.assertEqual(c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'again'}).status_code, 403) # the ticket is used up
		with self.assertRaises(PermissionError):
			accounts.password_user('octo', '') # no password means no password sign-in
		fresh = app.app.test_client()
		self.assertEqual(self.flow(fresh), {'board': True})
		self.assertEqual(fresh.get('/api/me').json['username'], 'octo')


	def test_invite_signup(self):
		'''An invite link signs up through Google on an invite-only board and is used up.'''

		invite = accounts.invite_create(self.root)
		c      = app.app.test_client()
		out    = self.flow(c, 'google', f'?invite={invite["token"]}')
		self.assertEqual(out['username'], 'pat')
		self.assertEqual(c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'pat'}).status_code, 200)
		self.assertEqual(accounts.invites(self.root)[0]['used_by'], 'pat')
		self.assertIn('invalid, used or expired', self.flow(app.app.test_client(), 'github', f'?invite={invite["token"]}')['error'])


	def test_google_token_for_another_client(self):
		'''A Google token issued to another client id is refused.'''

		notify.save({'signup': 'open'})
		self.google['aud'] = 'someone-else'
		self.assertIn('not issued for this board', self.flow(app.app.test_client(), 'google')['error'])


	def test_state_bound_to_browser(self):
		'''A callback in a browser that did not start the sign-in is refused, as is a replayed state.'''

		notify.save({'signup': 'open'})
		start = app.app.test_client().get('/api/sso/github')
		state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(start.headers['Location']).query))['state']
		other = app.app.test_client()
		where = other.get('/api/sso/github/callback?' + urllib.parse.urlencode({'code': 'abc', 'state': state})).headers['Location']
		self.assertIn('another browser', urllib.parse.unquote_plus(where))
		self.assertEqual(self.sent, [])


	def test_cancelled(self):
		'''Cancelling at the provider comes back as an error.'''

		where = app.app.test_client().get('/api/sso/github/callback?error=access_denied').headers['Location']
		self.assertIn('cancelled', urllib.parse.unquote_plus(where))


	def test_link_and_unlink(self):
		'''A signed-in user links GitHub, signs in with it, and cannot unlink their last way to sign in.'''

		c = app.app.test_client()
		c.set_cookie(app.COOKIE, accounts.login('root', PASSWORD))
		self.assertEqual(self.flow(c, 'github', '?link=1'), {'linked': 'GitHub'})
		self.assertEqual([(p['provider'], p['linked'], p['name']) for p in c.get('/api/me/sso').json['providers']], [('github', True, 'Octo.Cat'), ('google', False, ''), ('oidc', False, '')])
		fresh = app.app.test_client()
		self.assertEqual(self.flow(fresh), {'board': True})
		self.assertEqual(fresh.get('/api/me').json['username'], 'root')
		ann = app.app.test_client()
		self.user('ann')
		ann.set_cookie(app.COOKIE, accounts.login('ann', PASSWORD))
		self.assertIn('linked to another kanopy user', self.flow(ann, 'github', '?link=1')['error'])
		self.assertEqual(c.delete('/api/me/sso/github').json['providers'][0]['linked'], False)
		self.assertEqual(c.delete('/api/me/sso/github').status_code, 404)


	def test_last_way_to_sign_in(self):
		'''A password-less account keeps its only provider until it sets a password, which needs no current one.'''

		notify.save({'signup': 'open'})
		c   = app.app.test_client()
		out = self.flow(c)
		c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'octo'})
		self.assertEqual(c.delete('/api/me/sso/github').status_code, 400)
		self.assertTrue(c.patch('/api/me', json={'password': 'newpassword1'}).json['password_set'])
		self.assertEqual(c.delete('/api/me/sso/github').status_code, 200)
		accounts.password_user('octo', 'newpassword1')


	def test_two_factor_password_only(self):
		'''Two-factor guards password sign-in only: a GitHub sign-in on an account with an authenticator goes straight in, and the session says how it signed in.'''

		notify.save({'signup': 'open'})
		c   = app.app.test_client()
		out = self.flow(c)
		c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'octo'})
		user  = accounts.user_by_session(c.get_cookie(app.COOKIE).value)
		setup = twofactor.totp_begin(user, None)
		step  = int(time.time()) // twofactor.STEP
		twofactor.totp_confirm(user, twofactor.code_at(setup['secret'], step))
		fresh = app.app.test_client()
		self.assertEqual(self.flow(fresh), {'board': True})
		me = fresh.get('/api/me').json
		self.assertEqual((me['username'], me['signed_in_with'], me['passwords']), ('octo', 'github', True))


	def test_tokens_refused(self):
		'''An API token cannot start a link, so it can never attach a provider to its user.'''

		key = accounts.token_create(self.root, 'agent')['token']
		self.assertEqual(app.app.test_client().get('/api/sso/github?link=1', headers={'X-Key': key}).status_code, 403)


	def test_signup_setting(self):
		'''Password signup needs an invite unless the admin opens signup; the setting is validated.'''

		c = app.app.test_client()
		self.assertEqual(c.get('/api/setup').json['signup'], 'invite')
		self.assertEqual(c.post('/api/signup', json={'username': 'bob', 'password': PASSWORD}).status_code, 403)
		with self.assertRaises(ValueError):
			notify.save({'signup': 'everyone'})
		notify.save({'signup': 'open'})
		self.assertEqual(c.post('/api/signup', json={'username': 'bob', 'password': PASSWORD}).status_code, 200)
		self.assertEqual(c.get('/api/me').json['username'], 'bob')
		with kanban.connect() as db:
			self.assertEqual(db.execute('SELECT COUNT(*) FROM invites').fetchone()[0], 0)


	def test_oidc_signup_and_sign_in(self):
		'''The OpenID Connect provider is found from the issuer, prefills the username, and signs in again by issuer and subject.'''

		notify.save({'signup': 'open'})
		c     = app.app.test_client()
		start = urllib.parse.urlsplit(c.get('/api/sso/oidc').headers['Location'])
		self.assertEqual(f'{start.scheme}://{start.netloc}{start.path}', self.found['authorization_endpoint'])
		self.assertEqual(dict(urllib.parse.parse_qsl(start.query))['scope'], 'openid profile')
		out = self.flow(c, 'oidc')
		self.assertEqual((out['name'], out['username']), ('Gitea.User', 'giteauser'))
		self.assertEqual(c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'gitea'}).status_code, 200)
		with kanban.connect() as db:
			self.assertEqual(db.execute("SELECT subject FROM identities WHERE provider = 'oidc'").fetchone()['subject'], 'https://git.example.com|7')
		fresh = app.app.test_client()
		self.assertEqual(self.flow(fresh, 'oidc'), {'board': True})
		self.assertEqual(fresh.get('/api/me').json['username'], 'gitea')


	def test_oidc_wrong_issuer_or_client(self):
		'''An OpenID Connect token from another issuer or for another client is refused.'''

		notify.save({'signup': 'open'})
		self.oidc['iss'] = 'https://evil.example.com'
		self.assertIn('not issued for this board', self.flow(app.app.test_client(), 'oidc')['error'])
		self.oidc.update(iss='https://git.example.com', aud='someone-else')
		self.assertIn('not issued for this board', self.flow(app.app.test_client(), 'oidc')['error'])


	def test_oidc_unreachable(self):
		'''An issuer that cannot be reached sends the browser back with an error instead of failing.'''

		self.found = {}
		where = urllib.parse.unquote_plus(app.app.test_client().get('/api/sso/oidc').headers['Location'])
		self.assertIn('not reachable', where)


	def test_oidc_skips_two_factor(self):
		'''An OpenID Connect sign-in is trusted to have done its own second factor, so kanopy does not ask again.'''

		notify.save({'signup': 'open'})
		c   = app.app.test_client()
		out = self.flow(c, 'oidc')
		c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'gitea'})
		user  = accounts.user_by_session(c.get_cookie(app.COOKIE).value)
		setup = twofactor.totp_begin(user, None)
		twofactor.totp_confirm(user, twofactor.code_at(setup['secret'], int(time.time()) // twofactor.STEP))
		fresh = app.app.test_client()
		self.assertEqual(self.flow(fresh, 'oidc'), {'board': True})
		self.assertEqual(fresh.get('/api/me').json['username'], 'gitea')


	def test_passwords_off(self):
		'''With KANOPY_PASSWORDS=0 password sign-in and signup are refused, the page is told, and a provider still signs up and in.'''

		self.user('pat')
		notify.save({'signup': 'open'})
		accounts.PASSWORDS = False
		try:
			c = app.app.test_client()
			self.assertEqual(c.post('/api/login', json={'username': 'pat', 'password': PASSWORD}).status_code, 403)
			self.assertEqual(c.post('/api/signup', json={'username': 'newbie', 'password': PASSWORD}).status_code, 403)
			self.assertIs(c.get('/api/setup').json['passwords'], False)
			out = self.flow(c, 'oidc')
			self.assertEqual(c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'gitea'}).status_code, 200)
			me = c.get('/api/me').json
			self.assertEqual((me['username'], me['signed_in_with'], me['passwords']), ('gitea', 'oidc', False))
			self.assertEqual(c.patch('/api/me', json={'password': PASSWORD}).status_code, 403) # no backup password to add
			self.assertEqual(c.delete('/api/me/sso/oidc').status_code, 400) # the only way in
		finally:
			accounts.PASSWORDS = True


	def test_password_session_method(self):
		'''A password sign-in records itself as the session's method.'''

		self.user('pat')
		c = app.app.test_client()
		self.assertEqual(c.post('/api/login', json={'username': 'pat', 'password': PASSWORD}).status_code, 200)
		self.assertEqual(c.get('/api/me').json['signed_in_with'], 'password')


	def test_new_account_limit(self):
		'''One address can make only MADE_LIMIT accounts an hour, by password or provider; a failed try does not count.'''

		notify.save({'signup': 'open'})
		c = app.app.test_client()
		self.assertEqual(c.post('/api/signup', json={'username': 'x', 'password': PASSWORD}).status_code, 400) # a bad username gives its slot back
		for i in range(app.MADE_LIMIT):
			self.assertEqual(app.app.test_client().post('/api/signup', json={'username': f'new{i}', 'password': PASSWORD}).status_code, 200)
		self.assertEqual(c.post('/api/signup', json={'username': 'onemore', 'password': PASSWORD}).status_code, 403)
		out = self.flow(c, 'oidc')
		self.assertIn('too many new accounts', c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'gitea'}).json['error'])
