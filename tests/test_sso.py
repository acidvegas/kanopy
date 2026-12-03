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

from .base import Base, Client, PASSWORD


class TestSso(Base):
	'''GitHub, Google and OpenID Connect sign-in, signup and linking, with the providers faked.'''

	async def asyncSetUp(self):
		'''Turn every provider on and answer their endpoints locally.'''

		await super().asyncSetUp()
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
		self.root = await self.user('root', admin=True)


	def tearDown(self):
		'''Put the real providers back.'''

		providers, sso.call = self.old_sso
		for name, conf in providers.items():
			sso.PROVIDERS[name].update(conf)
		super().tearDown()


	async def test_signup_ticket_bound_to_browser(self):
		'''A signup link sent to someone else's browser cannot create an account linked to the sender's provider account.'''

		await notify.save({'signup': 'open'})
		mine = Client()
		out  = await self.flow(mine)
		r    = await Client().post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'victim'})
		self.assertEqual(r.status_code, 403)
		self.assertNotIn('victim', [u['username'] for u in await accounts.users()])
		self.assertEqual((await mine.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'octo'})).status_code, 200) # the browser that signed in still can


	async def test_pending_sign_ins_are_bounded(self):
		'''Sign-in starts are limited per address, pending ones are capped with the oldest dropped first, and an invite is stored at most 64 characters.'''

		old = sso.FLOW_MAX
		sso.FLOW_MAX = 3
		try:
			c = Client()
			for _ in range(5):
				self.assertEqual((await c.get('/api/sso/github?invite=' + 'x' * 5000)).status_code, 302)
			self.assertEqual(len(sso.FLOWS), 3)
			self.assertEqual({len(f['invite']) for f in sso.FLOWS.values()}, {64})
			for _ in range(app.START_LIMIT - 5):
				await c.get('/api/sso/github')
			refused = await c.get('/api/sso/github')
			self.assertIn('too%20many', refused.headers['Location'].replace('+', '%20'))
		finally:
			sso.FLOW_MAX = old


	async def fake(self, url: str, data: dict = None, token: str = None) -> dict:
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


	async def flow(self, client, name: str = 'github', query: str = '', link: str = None) -> dict:
		'''
		Start a sign-in (or a link, given the password to confirm it), come back from the provider, and return the #/sso fragment fields (or {'board': True}).

		:param client: Test client
		:param name: Provider
		:param query: Start query string
		:param link: Password to start a link with
		'''

		if link is None:
			start = await client.get(f'/api/sso/{name}{query}')
			self.assertEqual(start.status_code, 302)
			url = urllib.parse.urlsplit(start.headers['Location'])
		else:
			start = await client.post(f'/api/me/sso/{name}', json={'password': link})
			self.assertEqual(start.status_code, 200, start.json)
			url = urllib.parse.urlsplit(start.json['url'])
		args  = dict(urllib.parse.parse_qsl(url.query))
		back  = await client.get(f'/api/sso/{name}/callback?' + urllib.parse.urlencode({'code': 'abc', 'state': args['state']}))
		self.assertEqual(back.status_code, 302)
		where = back.headers['Location']
		if where.endswith('#/board/all'):
			return {'board': True}
		return dict(urllib.parse.parse_qsl(where.split('#/sso?', 1)[1]))


	async def test_start_redirect(self):
		'''The start sends the browser to the provider with state, PKCE and the callback address; the token request proves the verifier.'''

		c     = Client()
		start = await c.get('/api/sso/google')
		url   = urllib.parse.urlsplit(start.headers['Location'])
		args  = dict(urllib.parse.parse_qsl(url.query))
		self.assertEqual(f'{url.scheme}://{url.netloc}{url.path}', sso.PROVIDERS['google']['authorize'])
		self.assertEqual((args['client_id'], args['redirect_uri'], args['code_challenge_method'], args['scope']), ('google-id', f'{notify.BASE_URL}/api/sso/google/callback', 'S256', 'openid email'))
		await c.get('/api/sso/google/callback?' + urllib.parse.urlencode({'code': 'abc', 'state': args['state']}))
		verifier = self.sent[0][1]['code_verifier']
		self.assertEqual(base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode(), args['code_challenge'])
		self.assertEqual(self.sent[0][1]['client_secret'], 'google-secret')


	async def test_off_without_config(self):
		'''A provider without an id and secret is not offered and cannot be started.'''

		sso.PROVIDERS['google'].update(id='', secret='')
		c = Client()
		self.assertEqual([p['provider'] for p in (await c.get('/api/setup')).json['sso']], ['github', 'oidc'])
		self.assertIn('not set up', urllib.parse.unquote_plus((await c.get('/api/sso/google')).headers['Location']))


	async def test_invite_only_refuses_strangers(self):
		'''On an invite-only board an unknown GitHub account is turned away and no account is made.'''

		out = await self.flow(Client())
		self.assertIn('no kanopy account is linked', out['error'])
		self.assertEqual(len(await accounts.users()), 1)


	async def test_open_signup(self):
		'''With open signup an unknown account picks a username, gets no password, and signs in by GitHub after that.'''

		await notify.save({'signup': 'open'})
		c   = Client()
		out = await self.flow(c)
		self.assertEqual((out['name'], out['username']), ('Octo.Cat', 'octocat'))
		self.assertEqual((await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'octo'})).status_code, 200)
		me = (await c.get('/api/me')).json
		self.assertEqual((me['username'], me['password_set'], me['is_admin']), ('octo', False, 0))
		self.assertEqual((await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'again'})).status_code, 403) # the ticket is used up
		with self.assertRaises(PermissionError):
			await accounts.password_user('octo', '') # no password means no password sign-in
		fresh = Client()
		self.assertEqual(await self.flow(fresh), {'board': True})
		self.assertEqual((await fresh.get('/api/me')).json['username'], 'octo')


	async def test_invite_signup(self):
		'''An invite link signs up through Google on an invite-only board and is used up.'''

		invite = await accounts.invite_create(self.root)
		c      = Client()
		out    = await self.flow(c, 'google', f'?invite={invite["token"]}')
		self.assertEqual(out['username'], 'pat')
		self.assertEqual((await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'pat'})).status_code, 200)
		self.assertEqual((await accounts.invites(self.root))[0]['used_by'], 'pat')
		self.assertIn('invalid, used or expired', (await self.flow(Client(), 'github', f'?invite={invite["token"]}'))['error'])


	async def test_google_token_for_another_client(self):
		'''A Google token issued to another client id is refused.'''

		await notify.save({'signup': 'open'})
		self.google['aud'] = 'someone-else'
		self.assertIn('not issued for this board', (await self.flow(Client(), 'google'))['error'])


	async def test_state_bound_to_browser(self):
		'''A callback in a browser that did not start the sign-in is refused, as is a replayed state.'''

		await notify.save({'signup': 'open'})
		start = await Client().get('/api/sso/github')
		state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(start.headers['Location']).query))['state']
		other = Client()
		where = (await other.get('/api/sso/github/callback?' + urllib.parse.urlencode({'code': 'abc', 'state': state}))).headers['Location']
		self.assertIn('another browser', urllib.parse.unquote_plus(where))
		self.assertEqual(self.sent, [])


	async def test_cancelled(self):
		'''Cancelling at the provider comes back as an error.'''

		where = (await Client().get('/api/sso/github/callback?error=access_denied')).headers['Location']
		self.assertIn('cancelled', urllib.parse.unquote_plus(where))


	async def test_link_and_unlink(self):
		'''A signed-in user links GitHub, signs in with it, and cannot unlink their last way to sign in.'''

		c = Client()
		c.set_cookie(app.COOKIE, await accounts.login('root', PASSWORD))
		self.assertEqual(await self.flow(c, 'github', link=PASSWORD), {'linked': 'GitHub'})
		self.assertEqual([(p['provider'], p['linked'], p['name']) for p in (await c.get('/api/me/sso')).json['providers']], [('github', True, 'Octo.Cat'), ('google', False, ''), ('oidc', False, '')])
		fresh = Client()
		self.assertEqual(await self.flow(fresh), {'board': True})
		self.assertEqual((await fresh.get('/api/me')).json['username'], 'root')
		ann = Client()
		await self.user('ann')
		ann.set_cookie(app.COOKIE, await accounts.login('ann', PASSWORD))
		self.assertIn('linked to another kanopy user', (await self.flow(ann, 'github', link=PASSWORD))['error'])
		self.assertEqual((await c.delete('/api/me/sso/github')).json['providers'][0]['linked'], False)
		self.assertEqual((await c.delete('/api/me/sso/github')).status_code, 404)


	async def test_link_needs_password(self):
		'''Linking needs the current password, a password-less account needs a fresh sign-in, and a link pushes a warning to the owner.'''

		c = Client()
		c.set_cookie(app.COOKIE, await accounts.login('root', PASSWORD))
		r = await c.post('/api/me/sso/github', json={'password': 'wrong'})
		self.assertEqual((r.status_code, r.json['error']), (403, 'current password is wrong'))
		self.assertEqual(sso.FLOWS, {})
		self.assertEqual((await Client().post('/api/me/sso/github', json={})).status_code, 401)
		self.assertEqual((await c.get('/api/sso/github?link=1')).status_code, 302) # the old start only signs in now
		self.assertIsNone(next(iter(sso.FLOWS.values()))['user'])
		pushed = []
		old    = app.account_warn
		async def warn(user, message, title='kanopy sign-in paused'):
			pushed.append((user['username'], title))
		app.account_warn = warn
		try:
			await accounts.user_update(self.root, {'ntfy_topic': 'root-topic'})
			self.assertEqual(await self.flow(c, 'github', link=PASSWORD), {'linked': 'GitHub'})
		finally:
			app.account_warn = old
		self.assertEqual(pushed, [('root', 'kanopy sign-in linked')])
		await notify.save({'signup': 'open'})
		o   = Client()
		out = await self.flow(o, 'google')
		await o.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'pat'})
		self.assertEqual((await o.post('/api/me/sso/github', json={})).status_code, 200)
		async with kanban.connect() as db:
			await db.execute("UPDATE sessions SET created = '2020-01-01T00:00:00+00:00'")
		self.assertIn('sign in again', (await o.post('/api/me/sso/github', json={})).json['error'])


	async def test_resets_unlink(self):
		'''An admin password reset unlinks every provider; a two-factor reset does too, unless a provider is the account's only way in.'''

		ann = await self.user('ann')
		await notify.save({'signup': 'open'})
		o   = Client()
		out = await self.flow(o, 'google')
		await o.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'pat'})
		pat = next(u for u in await accounts.users() if u['username'] == 'pat')
		async with kanban.connect() as db:
			await db.execute("INSERT INTO identities (user_id, provider, subject, name, created) VALUES (?, 'github', '1', 'x', ?)", (ann['id'], kanban.now()))
		await twofactor.reset(self.root, pat['id'])
		await twofactor.reset(self.root, ann['id'])
		async with kanban.connect() as db:
			self.assertEqual([(await db.execute('SELECT COUNT(*) FROM identities WHERE user_id = ?', (uid,))).fetchone()[0] for uid in (pat['id'], ann['id'])], [1, 0])
		await accounts.user_reset(self.root, pat['id'], 'newpassword1')
		async with kanban.connect() as db:
			self.assertEqual((await db.execute('SELECT COUNT(*) FROM identities WHERE user_id = ?', (pat['id'],))).fetchone()[0], 0)


	async def test_last_way_to_sign_in(self):
		'''A password-less account keeps its only provider until it sets a password, which needs no current one.'''

		await notify.save({'signup': 'open'})
		c   = Client()
		out = await self.flow(c)
		await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'octo'})
		self.assertEqual((await c.delete('/api/me/sso/github')).status_code, 400)
		self.assertTrue((await c.patch('/api/me', json={'password': 'newpassword1'})).json['password_set'])
		self.assertEqual((await c.delete('/api/me/sso/github')).status_code, 200)
		await accounts.password_user('octo', 'newpassword1')


	async def test_two_factor_password_only(self):
		'''Two-factor guards password sign-in only: a GitHub sign-in on an account with an authenticator goes straight in, and the session says how it signed in.'''

		await notify.save({'signup': 'open'})
		c   = Client()
		out = await self.flow(c)
		await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'octo'})
		user  = await accounts.user_by_session(c.get_cookie(app.COOKIE).value)
		setup = await twofactor.totp_begin(user, None)
		step  = int(time.time()) // twofactor.STEP
		await twofactor.totp_confirm(user, twofactor.code_at(setup['secret'], step))
		fresh = Client()
		self.assertEqual(await self.flow(fresh), {'board': True})
		me = (await fresh.get('/api/me')).json
		self.assertEqual((me['username'], me['signed_in_with'], me['passwords']), ('octo', 'github', True))


	async def test_tokens_refused(self):
		'''An API token cannot start a link, so it can never attach a provider to its user.'''

		key = (await accounts.token_create(self.root, 'agent'))['token']
		self.assertEqual((await Client().post('/api/me/sso/github', json={'password': PASSWORD}, headers={'X-Key': key})).status_code, 403)


	async def test_signup_setting(self):
		'''Password signup needs an invite unless the admin opens signup; the setting is validated.'''

		c = Client()
		self.assertEqual((await c.get('/api/setup')).json['signup'], 'invite')
		self.assertEqual((await c.post('/api/signup', json={'username': 'bob', 'password': PASSWORD})).status_code, 403)
		with self.assertRaises(ValueError):
			await notify.save({'signup': 'everyone'})
		await notify.save({'signup': 'open'})
		self.assertEqual((await c.post('/api/signup', json={'username': 'bob', 'password': PASSWORD})).status_code, 200)
		self.assertEqual((await c.get('/api/me')).json['username'], 'bob')
		async with kanban.connect() as db:
			self.assertEqual((await db.execute('SELECT COUNT(*) FROM invites')).fetchone()[0], 0)


	async def test_oidc_signup_and_sign_in(self):
		'''The OpenID Connect provider is found from the issuer, prefills the username, and signs in again by issuer and subject.'''

		await notify.save({'signup': 'open'})
		c     = Client()
		start = urllib.parse.urlsplit((await c.get('/api/sso/oidc')).headers['Location'])
		self.assertEqual(f'{start.scheme}://{start.netloc}{start.path}', self.found['authorization_endpoint'])
		self.assertEqual(dict(urllib.parse.parse_qsl(start.query))['scope'], 'openid profile')
		out = await self.flow(c, 'oidc')
		self.assertEqual((out['name'], out['username']), ('Gitea.User', 'giteauser'))
		self.assertEqual((await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'gitea'})).status_code, 200)
		async with kanban.connect() as db:
			self.assertEqual((await db.execute("SELECT subject FROM identities WHERE provider = 'oidc'")).fetchone()['subject'], 'https://git.example.com|7')
		fresh = Client()
		self.assertEqual(await self.flow(fresh, 'oidc'), {'board': True})
		self.assertEqual((await fresh.get('/api/me')).json['username'], 'gitea')


	async def test_oidc_wrong_issuer_or_client(self):
		'''An OpenID Connect token from another issuer or for another client is refused.'''

		await notify.save({'signup': 'open'})
		self.oidc['iss'] = 'https://evil.example.com'
		self.assertIn('not issued for this board', (await self.flow(Client(), 'oidc'))['error'])
		self.oidc.update(iss='https://git.example.com', aud='someone-else')
		self.assertIn('not issued for this board', (await self.flow(Client(), 'oidc'))['error'])


	async def test_oidc_unreachable(self):
		'''An issuer that cannot be reached sends the browser back with an error instead of failing.'''

		self.found = {}
		where = urllib.parse.unquote_plus((await Client().get('/api/sso/oidc')).headers['Location'])
		self.assertIn('not reachable', where)


	async def test_oidc_skips_two_factor(self):
		'''An OpenID Connect sign-in is trusted to have done its own second factor, so kanopy does not ask again.'''

		await notify.save({'signup': 'open'})
		c   = Client()
		out = await self.flow(c, 'oidc')
		await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'gitea'})
		user  = await accounts.user_by_session(c.get_cookie(app.COOKIE).value)
		setup = await twofactor.totp_begin(user, None)
		await twofactor.totp_confirm(user, twofactor.code_at(setup['secret'], int(time.time()) // twofactor.STEP))
		fresh = Client()
		self.assertEqual(await self.flow(fresh, 'oidc'), {'board': True})
		self.assertEqual((await fresh.get('/api/me')).json['username'], 'gitea')


	async def test_passwords_off(self):
		'''With KANOPY_PASSWORDS=0 password sign-in and signup are refused, the page is told, and a provider still signs up and in.'''

		await self.user('pat')
		await notify.save({'signup': 'open'})
		accounts.PASSWORDS = False
		try:
			c = Client()
			self.assertEqual((await c.post('/api/login', json={'username': 'pat', 'password': PASSWORD})).status_code, 403)
			self.assertEqual((await c.post('/api/signup', json={'username': 'newbie', 'password': PASSWORD})).status_code, 403)
			self.assertIs((await c.get('/api/setup')).json['passwords'], False)
			out = await self.flow(c, 'oidc')
			self.assertEqual((await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'gitea'})).status_code, 200)
			me = (await c.get('/api/me')).json
			self.assertEqual((me['username'], me['signed_in_with'], me['passwords']), ('gitea', 'oidc', False))
			self.assertEqual((await c.patch('/api/me', json={'password': PASSWORD})).status_code, 403) # no backup password to add
			self.assertEqual((await c.delete('/api/me/sso/oidc')).status_code, 400) # the only way in
		finally:
			accounts.PASSWORDS = True


	async def test_password_session_method(self):
		'''A password sign-in records itself as the session's method.'''

		await self.user('pat')
		c = Client()
		self.assertEqual((await c.post('/api/login', json={'username': 'pat', 'password': PASSWORD})).status_code, 200)
		self.assertEqual((await c.get('/api/me')).json['signed_in_with'], 'password')


	async def test_new_account_limit(self):
		'''One address can make only MADE_LIMIT accounts an hour, by password or provider; a failed try does not count.'''

		await notify.save({'signup': 'open'})
		c = Client()
		self.assertEqual((await c.post('/api/signup', json={'username': 'x', 'password': PASSWORD})).status_code, 400) # a bad username gives its slot back
		for i in range(app.MADE_LIMIT):
			self.assertEqual((await Client().post('/api/signup', json={'username': f'new{i}', 'password': PASSWORD})).status_code, 200)
		self.assertEqual((await c.post('/api/signup', json={'username': 'onemore', 'password': PASSWORD})).status_code, 403)
		out = await self.flow(c, 'oidc')
		self.assertIn('too many new accounts', (await c.post('/api/sso/signup', json={'ticket': out['signup'], 'username': 'gitea'})).json['error'])
