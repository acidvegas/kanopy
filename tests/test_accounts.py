#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/test_accounts.py

import unittest

from kanopy import accounts
from kanopy import kanban
from kanopy import notify

from .base import Base, PASSWORD, returns


KEY = '''-----BEGIN PGP PUBLIC KEY BLOCK-----

mDMEaxB1chYJKwYBBAHaRw8BAQdAGSFc3Y6UcSPybZDlaoX9f/RTyo8AfAbxk0ib
fLj32ai0Hmthbm9weSB0ZXN0IDx0ZXN0QGV4YW1wbGUuY29tPoiTBBMWCgA7FiEE
XjXQ4YuGDQxWiM2tYEQV2k/nJcoFAmsQdXICGwMFCwkIBwICIgIGFQoJCAsCBBYC
AwECHgcCF4AACgkQYEQV2k/nJcoRNQEAuRi1k6hdCs1eXLe899Fy3dAahs1XUaZl
/xI5N8Wo9cUA/RkNLtD6YTgpm/W6IPI9lJYzC+bqtG/DQquzcRCJcQQG
=rIV7
-----END PGP PUBLIC KEY BLOCK-----''' # a throwaway test key


class TestAuth(Base):
	'''Passwords, setup, sign-in and sessions.'''

	def test_password_hash(self):
		'''Hashes are salted and verify only the right password.'''

		a, b = accounts.password_hash('secret-1'), accounts.password_hash('secret-1')
		self.assertNotEqual(a, b)
		self.assertTrue(accounts.password_ok('secret-1', a))
		self.assertFalse(accounts.password_ok('secret-2', a))
		self.assertFalse(accounts.password_ok('anything', accounts.DUMMY_HASH))


	async def test_setup_once(self):
		'''The first account is an admin and setup works only on an empty board.'''

		self.assertTrue(await accounts.setup_needed())
		with self.assertRaises(PermissionError):
			await accounts.setup('Root', 'longpassword', 'wrong') # only the setup link's key makes the admin
		token = await accounts.setup('Root', 'longpassword', accounts.SETUP_KEY)
		self.assertFalse(await accounts.setup_needed())
		user = await accounts.user_by_session(token)
		self.assertEqual((user['username'], user['is_admin']), ('root', 1))
		with self.assertRaises(PermissionError):
			await accounts.setup('again', 'longpassword', accounts.SETUP_KEY)


	async def test_validation(self):
		'''Usernames and passwords are checked.'''

		for bad in ('a', 'has space', 'x' * 33, 'bad!'):
			with self.assertRaises(ValueError, msg=bad):
				accounts.valid_username(bad)
		self.assertEqual(accounts.valid_username(' Ann_1 '), 'ann_1')
		with self.assertRaises(ValueError):
			accounts.valid_password('short')
		with self.assertRaises(ValueError):
			await accounts.setup('root', 'short', accounts.SETUP_KEY)


	async def test_login_and_sessions(self):
		'''Sign-in opens a session; wrong passwords and unknown users fail alike; sessions expire and end.'''

		await self.user('ann')
		token = await accounts.login(' ANN ', PASSWORD)
		self.assertEqual((await accounts.user_by_session(token))['username'], 'ann')
		for name, pw in (('ann', 'wrong'), ('ghost', PASSWORD), (None, None)):
			with self.assertRaises(PermissionError):
				await accounts.login(name, pw)
		self.assertIsNone(await accounts.user_by_session('') or await accounts.user_by_session('bogus'))
		await accounts.session_delete(token)
		self.assertIsNone(await accounts.user_by_session(token))
		token = await accounts.login('ann', PASSWORD)
		async with kanban.connect() as db:
			await db.execute("UPDATE sessions SET expires = '2000-01-01T00:00:00+00:00'")
		self.assertIsNone(await accounts.user_by_session(token))


	async def test_session_tokens_are_hashed(self):
		'''Raw session and API tokens are never stored.'''

		ann   = await self.user('ann')
		token = await accounts.login('ann', PASSWORD)
		key   = (await accounts.token_create(ann, 'claude'))['token']
		async with kanban.connect() as db:
			stored = [r[0] for r in await db.execute('SELECT token FROM sessions UNION ALL SELECT token FROM tokens')]
		self.assertNotIn(token, stored)
		self.assertNotIn(key, stored)
		self.assertIn(accounts.digest(token), stored)


class TestInvites(Base):
	'''Invite links and sign-up.'''

	async def asyncSetUp(self):
		'''An admin and an invite.'''

		await super().asyncSetUp()
		self.admin  = await self.user('root', admin=True)
		self.invite = await accounts.invite_create(self.admin)


	async def test_signup(self):
		'''An invite creates one non-admin account, then is used up.'''

		token = await accounts.signup(self.invite['token'], 'Ann', PASSWORD)
		user  = await accounts.user_by_session(token)
		self.assertEqual((user['username'], user['is_admin']), ('ann', 0))
		with self.assertRaises(LookupError):
			await accounts.signup(self.invite['token'], 'bob', PASSWORD)
		self.assertEqual((await accounts.invites(self.admin))[0]['used_by'], 'ann')


	async def test_taken_username(self):
		'''A taken username does not use up the invite.'''

		with self.assertRaises(ValueError):
			await accounts.signup(self.invite['token'], 'root', PASSWORD)
		await accounts.invite_check(self.invite['token'])


	async def test_expired_and_revoked(self):
		'''Expired or revoked invites are refused; only admins manage invites.'''

		async with kanban.connect() as db:
			await db.execute("UPDATE invites SET expires = '2000-01-01T00:00:00+00:00'")
		with self.assertRaises(LookupError):
			await accounts.invite_check(self.invite['token'])
		other = await accounts.invite_create(self.admin)
		await accounts.invite_delete(self.admin, other['id'])
		with self.assertRaises(LookupError):
			await accounts.invite_check(other['token'])
		with self.assertRaises(LookupError):
			await accounts.invite_delete(self.admin, other['id'])
		ann = await self.user('ann')
		for call in (lambda: accounts.invite_create(ann), lambda: accounts.invites(ann), lambda: accounts.invite_delete(ann, 1)):
			with self.assertRaises(PermissionError):
				await call()


class TestProfile(Base):
	'''Profile, pictures, tokens and admin user management.'''

	async def test_user_update(self):
		'''Password changes need the current password; topic and toggles are validated.'''

		ann = await self.user('ann')
		with self.assertRaises(PermissionError):
			await accounts.user_update(ann, {'password': 'newpassword', 'current_password': 'wrong'})
		await accounts.user_update(ann, {'password': 'newpassword', 'current_password': PASSWORD})
		await accounts.login('ann', 'newpassword')
		row = await accounts.user_update(ann, {'ntfy_topic': ' my-topic ', 'notify_mention': False})
		self.assertEqual((row['ntfy_topic'], row['notify_mention']), ('my-topic', 0))
		with self.assertRaises(ValueError):
			await accounts.user_update(ann, {'ntfy_topic': 'bad topic!'})


	async def test_avatar(self):
		'''Pictures must be small images; empty data clears them.'''

		ann = await self.user('ann')
		await accounts.avatar_set(ann, b'png', 'image/png')
		self.assertEqual(await accounts.avatar_get(ann['id']), (b'png', 'image/png'))
		with self.assertRaises(ValueError):
			await accounts.avatar_set(ann, b'<svg>', 'image/svg+xml')
		with self.assertRaises(ValueError):
			await accounts.avatar_set(ann, b'x' * (accounts.AVATAR_MAX + 1), 'image/png')
		self.assertIsNone((await accounts.avatar_set(ann, b'', ''))['avatar_at'])
		with self.assertRaises(LookupError):
			await accounts.avatar_get(ann['id'])


	async def test_api_tokens(self):
		'''Tokens authenticate, record use, list without secrets and revoke only by their owner.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		tok      = await accounts.token_create(ann, '  ')
		self.assertEqual(tok['name'], 'token')
		self.assertTrue(tok['token'].startswith('bk_'))
		self.assertEqual((await accounts.user_by_token(tok['token']))['username'], 'ann')
		self.assertIsNotNone((await accounts.tokens(ann))[0]['used'])
		self.assertNotIn('token', (await accounts.tokens(ann))[0])
		self.assertIsNone(await accounts.user_by_token('bk_wrong'))
		with self.assertRaises(LookupError):
			await accounts.token_delete(bob, tok['id'])
		await accounts.token_delete(ann, tok['id'])
		self.assertIsNone(await accounts.user_by_token(tok['token']))


	async def test_sessions_list_and_sign_out(self):
		'''A user sees their own sessions with the browser and method; one or all others can be signed out, never the current one or anyone else's.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		mine, laptop, phone, his = ([await accounts.session_create(u['id'], 'password') for u in (ann, ann, ann, bob)])
		await accounts.user_by_session(phone, 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1')
		listed = await accounts.sessions(ann, mine)
		self.assertEqual((len(listed), sum(s['current'] for s in listed)), (3, 1))
		self.assertIn('iPhone', next(s['agent'] for s in listed if s['agent']))
		laptop_id = next(s['id'] for s in listed if not s['current'] and not s['agent'])
		self.assertEqual(len(await accounts.sessions_end(ann, mine, laptop_id)), 2)
		self.assertIsNone(await accounts.user_by_session(laptop))
		await accounts.sessions_end(ann, mine, (await accounts.sessions(bob, his))[0]['id']) # someone else's id does nothing
		self.assertIsNotNone(await accounts.user_by_session(his))
		self.assertEqual([s['current'] for s in await accounts.sessions_end(ann, mine)], [True])
		self.assertIsNone(await accounts.user_by_session(phone))


	async def test_token_expiry(self):
		'''A token made to expire stops working once its time passes; one without expiry keeps working; odd lengths are refused.'''

		ann = await self.user('ann')
		short, lasting = await accounts.token_create(ann, 'short', days=30), await accounts.token_create(ann, 'lasting')
		self.assertEqual((await accounts.user_by_token(short['token']))['username'], 'ann')
		async with kanban.connect() as db:
			await db.execute("UPDATE tokens SET expires = '2000-01-01T00:00:00+00:00' WHERE id = ?", (short['id'],))
		self.assertIsNone(await accounts.user_by_token(short['token']))
		self.assertEqual((await accounts.user_by_token(lasting['token']))['username'], 'ann')
		with self.assertRaises(ValueError):
			await accounts.token_create(ann, 'odd', days=7)


	async def test_users_visible(self):
		'''Non-admins only see people they share a project or team with; an admin sees everyone.'''

		root, ann, bob, cat, dan = await self.user('root', admin=True), await self.user('ann'), await self.user('bob'), await self.user('cat'), await self.user('dan')
		self.act(ann)
		await kanban.project_save('Ann')
		await accounts.share_add(next(p['id'] for p in await kanban.projects() if p['path'] == 'Ann'), 'viewer', 'bob')
		await accounts.team_create(cat, 'crew')

		async def names(user):
			self.act(user)
			return sorted(u['username'] for u in await accounts.users_visible(user))

		self.assertEqual(await names(ann), ['ann', 'bob'])
		self.assertEqual(await names(bob), ['ann', 'bob'])
		self.assertEqual(await names(dan), ['dan']) # a stranger sees only themselves
		self.assertEqual(len(await names(root)), 5)


	async def test_password_max(self):
		'''A password over PASSWORD_MAX characters cannot be set, and signing in with one fails without hashing it.'''

		ann = await self.user('ann')
		with self.assertRaises(ValueError):
			await accounts.user_update(ann, {'password': 'p' * (accounts.PASSWORD_MAX + 1), 'current_password': PASSWORD})
		await accounts.user_update(ann, {'password': 'p' * accounts.PASSWORD_MAX, 'current_password': PASSWORD})
		with self.assertRaises(PermissionError):
			await accounts.password_user('ann', 'p' * 10_000_000)


	async def test_own_password_change_signs_out_other_sessions(self):
		'''Changing your own password keeps this session and your API tokens, and signs out every other session.'''

		ann   = await self.user('ann')
		here  = await accounts.login('ann', PASSWORD)
		there = await accounts.login('ann', PASSWORD)
		key   = (await accounts.token_create(ann, 'claude'))['token']
		await accounts.user_update(ann, {'password': 'brandnewpassword', 'current_password': PASSWORD}, here)
		self.assertIsNotNone(await accounts.user_by_session(here))
		self.assertIsNone(await accounts.user_by_session(there))
		self.assertIsNotNone(await accounts.user_by_token(key))


	async def test_own_ntfy_server(self):
		'''Users set their own ntfy server and token; a blank token keeps the stored one, clear removes it, and the token is never returned.'''

		ann = await self.user('ann')
		with self.assertRaisesRegex(ValueError, 'public address'):
			await accounts.user_update(ann, {'ntfy_url': 'http://127.0.0.1:8080'}) # no one but an admin can point the server inside the network
		await accounts.user_update(await self.user('root', admin=True), {'ntfy_url': 'http://127.0.0.1:8080'}) # an admin's own ntfy on the LAN is fine
		real, notify.webhook_public = notify.webhook_public, returns(True) # example.com is public in real life, but tests do not resolve names
		self.addCleanup(setattr, notify, 'webhook_public', real)
		row = await accounts.user_update(ann, {'ntfy_url': ' https://ntfy.example.com/ ', 'ntfy_token': 'tk_1'})
		self.assertEqual(row['ntfy_url'], 'https://ntfy.example.com')
		self.assertNotIn('ntfy_token', row)
		self.assertTrue(await accounts.ntfy_token_set(ann['id']))
		await accounts.user_update(ann, {'ntfy_token': ''})
		self.assertTrue(await accounts.ntfy_token_set(ann['id']))
		await accounts.user_update(ann, {'clear_ntfy_token': True})
		self.assertFalse(await accounts.ntfy_token_set(ann['id']))
		with self.assertRaises(ValueError):
			await accounts.user_update(ann, {'ntfy_url': 'ftp://nope'})


	async def test_admin_reset_and_delete(self):
		'''Resetting a password signs the user out and revokes their API tokens; deleting a user hands their projects to the admin.'''

		admin, ann = await self.user('root', admin=True), await self.user('ann')
		token = await accounts.login('ann', PASSWORD)
		key   = (await accounts.token_create(ann, 'claude'))['token']
		await accounts.user_reset(admin, ann['id'], 'resetpassword')
		self.assertIsNone(await accounts.user_by_session(token))
		self.assertIsNone(await accounts.user_by_token(key))
		self.act(ann)
		pid = (await kanban.project_save('Ann'))['id']
		self.act(None)
		with self.assertRaises(PermissionError):
			await accounts.user_delete(ann, admin['id'])
		with self.assertRaises(ValueError):
			await accounts.user_delete(admin, admin['id'])
		await accounts.user_delete(admin, ann['id'])
		async with kanban.connect() as db:
			self.assertIsNone((await db.execute('SELECT 1 FROM projects WHERE id = ?', (pid,))).fetchone())
		with self.assertRaises(LookupError):
			await accounts.user_delete(admin, ann['id'])
		with self.assertRaises(LookupError):
			await accounts.user_reset(admin, 999, 'resetpassword')


class TestUserProfiles(Base):
	'''What people share about themselves, and who may see it.'''

	async def test_fields(self):
		'''Profile fields are tidied and checked; a status past its time is hidden.'''

		ann = await self.user('ann')
		self.assertEqual({accounts.social_name('github', v) for v in ('https://github.com/ann', 'github.com/ann/repo', '@ann', 'ann')}, {'ann'})
		self.assertEqual({accounts.social_name('mastodon', v) for v in ('https://mastodon.social/@ann', 'ann@mastodon.social', '@ann@mastodon.social')}, {'@ann@mastodon.social'})
		self.assertEqual(accounts.social_name('bluesky', 'https://bsky.app/profile/ann.bsky.social'), 'ann.bsky.social')
		socials = [{'platform': 'github', 'value': '@ann'}, {'platform': 'gitea', 'value': 'https://git.example.com/ann/'}, {'platform': 'mastodon', 'value': '@ann@mastodon.social'}, {'platform': 'signal', 'value': 'ann.42'}, {'platform': 'x', 'value': ''}, {'platform': 'nostr', 'value': 'npub1' + 'q' * 58}]
		await accounts.user_update(ann, {'location': ' Las Vegas ', 'website': 'ann.example/blog', 'socials': socials, 'pgp_key': KEY, 'status_emoji': '🏖️', 'status_text': 'off until Monday', 'status_until': '2999-01-01T00:00:00Z'})
		got = await accounts.profile(ann, 'ann')
		self.assertEqual((got['location'], got['website']), ('Las Vegas', 'https://ann.example/blog'))
		self.assertEqual(got['socials'], [{'platform': 'github', 'value': 'ann'}, {'platform': 'gitea', 'value': 'git.example.com/ann'}, {'platform': 'mastodon', 'value': '@ann@mastodon.social'}, {'platform': 'signal', 'value': 'ann.42'}, {'platform': 'nostr', 'value': 'npub1' + 'q' * 58}])
		self.assertEqual(got['pgp']['fingerprint'], '5E35 D0E1 8B86 0D0C 5688 CDAD 6044 15DA 4FE7 25CA')
		self.assertEqual(got['status'], {'emoji': '🏖️', 'text': 'off until Monday', 'until': '2999-01-01T00:00:00+00:00'})
		self.assertEqual(next(u for u in await accounts.users() if u['username'] == 'ann')['status']['emoji'], '🏖️')
		await accounts.user_update(ann, {'status_until': '2000-01-01T00:00:00Z'})
		self.assertIsNone((await accounts.profile(ann, 'ann'))['status'])
		for bad in ({'socials': [{'platform': 'signal', 'value': '+1 702 555 0100'}]}, {'socials': [{'platform': 'discord', 'value': 'has space'}]}, {'socials': [{'platform': 'myspace', 'value': 'ann'}]},
			{'socials': [{'platform': 'gitea', 'value': 'ann'}]}, {'socials': [{'platform': 'github', 'value': f'ann{i}'} for i in range(11)]},
			{'socials': 'github ann'}, {'socials': ['ann']}, {'socials': [{'platform': 'bluesky', 'value': 'a' * 120 + '.example'}]}, {'socials': [{'platform': 'gitea', 'value': 'x' * 201}]},
			{'pgp_key': '-----BEGIN PGP PRIVATE KEY BLOCK-----\nxx\n-----END PGP PRIVATE KEY BLOCK-----'}, {'pgp_key': 'not a key'}, {'status_until': 'soon'}, {'location': 'x' * 65}, {'website': 'javascript:alert(1)'}, {'website': 'not a site'}):
			with self.assertRaises(ValueError, msg=bad):
				await accounts.user_update(ann, bad)


	async def test_shared_only(self):
		'''A profile shows only to people who share a project or team with its owner, and lists only what the two have in common.'''

		ann, bob, cat = await self.user('ann'), await self.user('bob'), await self.user('cat')
		self.act(ann)
		both  = (await kanban.project_save('Ann/both'))['id']
		await kanban.project_save('Ann/both/inner')
		await kanban.project_save('Ann/private')
		task  = await kanban.task_create({'project_id': both, 'title': 'shared work', 'assignees': ['ann']})
		await self.task('Ann/private', 'secret work', assignees=['ann'])
		await accounts.share_add(both, 'viewer', 'bob')
		await accounts.team_create(ann, 'crew')
		await accounts.team_member_add(ann, (await accounts.teams(ann))[0]['id'], 'bob')
		self.act(bob)
		got = await accounts.profile(bob, 'ann')
		self.assertEqual([p['path'] for p in got['projects']], ['Ann/both'])
		self.assertEqual(got['teams'], ['crew'])
		self.assertEqual([t['title'] for t in got['tasks']], ['shared work'])
		self.assertTrue(got['activity'] and all(e['task_id'] == task['id'] for e in got['activity']))
		self.act(cat)
		with self.assertRaises(LookupError):
			await accounts.profile(cat, 'ann')
		with self.assertRaises(LookupError):
			await accounts.profile(cat, 'nobody')


class TestUserDelete(Base):
	'''Deleting a user removes what they own and leaves other people's work intact.'''

	async def asyncSetUp(self):
		await super().asyncSetUp()
		self.admin, self.ann, self.bob = await self.user('root', admin=True), await self.user('ann'), await self.user('bob')
		self.act(self.ann)
		self.team   = (await kanban.project_save('Team'))['id']
		await accounts.share_add(self.team, 'manager', 'bob')
		self.act(self.bob)
		self.mine   = (await kanban.project_save('Bob/sub'))['id']
		self.inside = (await kanban.project_save('Team/bobs'))['id'] # bob's sub-project in ann's tree
		self.own    = await self.task('Bob/sub', 'bob only')
		self.shared = await self.task('Team', 'in ann tree', labels=['host:bobbox', 'host:both'])
		self.act(self.admin)
		await self.task('Mine', 'admin task', labels=['host:both']) # the admin's own host:both, which bob's merges into
		self.act(None)


	async def test_footprint_and_delete(self):
		'''The footprint counts bob's projects, tasks and tags elsewhere; deleting removes his tree only and hands his inner sub-project to the tree's owner.'''

		self.assertEqual(await accounts.user_footprint(self.admin, self.bob['id']), {'projects': 2, 'tasks': 1, 'shared': 0, 'tags': 2})
		with self.assertRaises(PermissionError):
			await accounts.user_footprint(self.ann, self.bob['id'])
		await accounts.user_delete(self.admin, self.bob['id'])
		async with kanban.connect() as db:
			self.assertIsNone((await db.execute('SELECT 1 FROM tasks WHERE id = ?', (self.own['id'],))).fetchone())
			self.assertEqual((await db.execute('SELECT owner_id FROM projects WHERE id = ?', (self.inside,))).fetchone()[0], self.ann['id'])
			self.assertEqual((await db.execute('SELECT COUNT(*) FROM labels WHERE name = ?', ('host:both',))).fetchone()[0], 1)
		self.act(self.ann)
		self.assertEqual(sorted((await kanban.task(self.shared['id']))['labels']), ['host:bobbox', 'host:both'])


	async def test_drop_labels(self):
		'''Not keeping the labels removes bob's tags from other people's tasks.'''

		await accounts.user_delete(self.admin, self.bob['id'], keep_labels=False)
		self.act(self.ann)
		self.assertEqual((await kanban.task(self.shared['id']))['labels'], [])


class TestShares(Base):
	'''Project sharing.'''

	async def test_share_list_and_remove(self):
		'''Shares list the owner, direct and inherited shares; re-sharing changes the role.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		parent = (await kanban.project_save('Ann'))['id']
		child  = (await kanban.project_save('Ann/sub'))['id']
		await accounts.share_add(parent, 'viewer', '@bob')
		rows = await accounts.share_add(parent, 'editor', 'bob')
		self.assertEqual([(r['kind'], r['name'], r['role']) for r in rows], [('owner', 'ann', 'owner'), ('user', 'bob', 'editor')])
		inherited = await accounts.shares(child)
		self.assertEqual([(r['name'], r['inherited']) for r in inherited], [('ann', True), ('bob', True)]) # the owner comes from the top of the tree, once
		await accounts.share_remove(rows[1]['id'])
		self.act(bob)
		with self.assertRaises(PermissionError):
			await accounts.shares(parent)


	async def test_sub_project_maker_is_not_owner(self):
		'''A manager who makes a sub-project in someone else's tree does not own it: losing the share loses it, and moving it to the top leaves it with the tree's owner.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		work = (await kanban.project_save('Work'))['id']
		await accounts.share_add(work, 'manager', 'bob')
		self.act(bob)
		sub  = (await kanban.project_save('Work/Sub'))['id']
		task = (await self.task('Work/Sub', 'plans'))['id']
		await kanban.project_save('Sub', sub) # detached to the top, it is still ann's
		self.act(ann)
		self.assertEqual((await kanban.task(task))['project'], 'Sub')
		self.act(bob)
		with self.assertRaises(PermissionError):
			await kanban.task(task)
		self.act(ann)
		await kanban.project_save('Work/Sub', sub)
		share = next(r['id'] for r in await accounts.shares(work) if r['name'] == 'bob')
		await accounts.share_remove(share)
		self.act(bob)
		with self.assertRaises(PermissionError): # revoked from the tree, he keeps nothing he made inside it
			await kanban.task(task)
		self.act(ann)
		await accounts.share_add(work, 'manager', 'bob')
		self.act(bob)
		await kanban.project_order(None, [sub]) # dragged to the top in the sidebar, it is still ann's
		with self.assertRaises(PermissionError):
			await kanban.task(task)


	async def test_webhook_format_setting(self):
		"""Owners pick a webhook format or leave it automatic; an unknown one is refused, and clearing the URL clears the format."""

		ann = await self.user('ann')
		await accounts.team_create(ann, 'crew')
		team = (await accounts.teams(ann))[0]['id']
		real, notify.webhook_public = notify.webhook_public, returns(True)
		try:
			out = (await accounts.team_webhook(ann, team, 'https://discord.com/api/webhooks/1/a'))[0]
			self.assertEqual((out['webhook_format'], out['webhook_detected']), ('', 'discord'))
			out = (await accounts.team_webhook(ann, team, 'https://hooks.example.com/x', 'slack'))[0]
			self.assertEqual((out['webhook_format'], out['webhook_detected']), ('slack', 'slack'))
			with self.assertRaises(ValueError):
				await accounts.team_webhook(ann, team, 'https://hooks.example.com/x', 'carrier-pigeon')
			out = (await accounts.team_webhook(ann, team, ''))[0]
			self.assertEqual((out['webhook'], out['webhook_format']), ('', ''))
		finally:
			notify.webhook_public = real


	async def test_people(self):
		'''People lists everyone who can see a project, here or through a parent or team, the most recently active in it or its sub-projects first.'''

		ann, bob, _, dan = await self.user('ann'), await self.user('bob'), await self.user('cat'), await self.user('dan')
		self.act(ann)
		parent = (await kanban.project_save('Ann'))['id']
		child  = (await kanban.project_save('Ann/sub'))['id']
		await accounts.share_add(parent, 'editor', 'bob')
		await accounts.team_create(ann, 'crew')
		await accounts.team_member_add(ann, (await accounts.teams(ann))[0]['id'], 'cat')
		await accounts.share_add(child, 'viewer', team='crew')
		task = await kanban.task_create({'project_id': child, 'title': 't'})
		self.assertEqual(await accounts.people(parent), ['ann', 'bob']) # cat sees only the sub-project
		self.act(bob)
		await kanban.comment_add(task['id'], 'bob', 'hi')
		async with kanban.connect() as db:
			await db.execute("UPDATE task_events SET at = '2000-01-01T00:00:00+00:00' WHERE actor = 'ann'") # one-second timestamps would otherwise tie
		self.assertEqual(await accounts.people(parent), ['bob', 'ann'])
		self.assertEqual(await accounts.people(child), ['bob', 'ann', 'cat'])
		self.act(dan)
		with self.assertRaises(PermissionError):
			await accounts.people(parent)
		await self.user('root', admin=True)
		self.act(None)
		board = (await kanban.project_save('Board/sub'))['id'] # ownerless, so the admins own it
		await accounts.share_add(board, 'editor', 'bob')
		self.assertEqual(sorted(await accounts.people(board)), ['bob', 'root'])


	async def test_share_with_team_needs_membership(self):
		'''Only a team's members (or an admin, or the system) can share a project with it, so no one can list a stranger team's members or post to its webhook.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		await accounts.team_create(bob, 'crew')
		self.act(ann)
		pid = (await kanban.project_save('Ann'))['id']
		with self.assertRaisesRegex(PermissionError, 'not in crew'):
			await accounts.share_add(pid, 'viewer', team='crew')
		self.act(bob)
		mine = (await kanban.project_save('Bob'))['id']
		self.assertIn('crew', str(await accounts.share_add(mine, 'viewer', team='crew')))
		self.act(None)
		self.assertIn('crew', str(await accounts.share_add(pid, 'viewer', team='crew'))) # the system, like an admin, may


	async def test_share_errors(self):
		'''Bad roles, unknown users and teams, and missing targets are refused.'''

		pid = (await kanban.project_save('P'))['id']
		for args in (('owner', 'x', None), ('viewer', 'ghost', None), ('viewer', None, 'ghosts'), ('viewer', None, None)):
			with self.assertRaises((ValueError, LookupError), msg=args):
				await accounts.share_add(pid, *args)


class TestTeams(Base):
	'''Teams and their owners.'''

	async def asyncSetUp(self):
		'''Ann owns team crew with Bob as a member.'''

		await super().asyncSetUp()
		self.ann, self.bob = await self.user('ann'), await self.user('bob')
		await accounts.team_create(self.ann, 'crew')
		self.team = (await accounts.teams(self.ann))[0]['id']
		await accounts.team_member_add(self.ann, self.team, 'bob')


	async def test_names(self):
		'''Team names are validated and unique.'''

		with self.assertRaises(ValueError):
			await accounts.team_create(self.ann, 'crew')
		with self.assertRaises(ValueError):
			await accounts.team_create(self.ann, 'x')


	async def test_only_owners_manage(self):
		'''Members cannot add, remove, promote or delete; they can leave.'''

		for call in (lambda: accounts.team_member_add(self.bob, self.team, 'ann'), lambda: accounts.team_member_remove(self.bob, self.team, self.ann['id']), lambda: accounts.team_member_role(self.bob, self.team, self.bob['id'], True), lambda: accounts.team_delete(self.bob, self.team)):
			with self.assertRaises(PermissionError):
				await call()
		await accounts.team_member_remove(self.bob, self.team, self.bob['id'])
		self.assertEqual(await accounts.teams(self.bob), [])


	async def test_webhook(self):
		'''Only owners set the webhook and only they see it; it must be a public https URL, and empty clears it.'''

		with self.assertRaises(PermissionError):
			await accounts.team_webhook(self.bob, self.team, 'https://chat.example.com/hook')
		for bad in ('ftp://x', 'not a url', 'https://' + 'x' * 500, 'http://chat.example.com/hook', 'https://127.0.0.1:3000/hook', 'https://100.64.0.1/hook'):
			with self.assertRaises(ValueError, msg=bad):
				await accounts.team_webhook(self.ann, self.team, bad)
		async def public(host):
			return host == 'chat.example.com' # no DNS in tests

		real, notify.webhook_public = notify.webhook_public, public
		try:
			self.assertEqual((await accounts.team_webhook(self.ann, self.team, ' https://chat.example.com/hook '))[0]['webhook'], 'https://chat.example.com/hook')
		finally:
			notify.webhook_public = real
		self.assertEqual((await accounts.teams(self.bob))[0]['webhook'], '')
		self.assertEqual((await accounts.team_webhook(self.ann, self.team, ''))[0]['webhook'], '')


	async def test_last_owner(self):
		'''A team always keeps at least one owner.'''

		with self.assertRaises(ValueError):
			await accounts.team_member_remove(self.ann, self.team, self.ann['id'])
		with self.assertRaises(ValueError):
			await accounts.team_member_role(self.ann, self.team, self.ann['id'], False)
		await accounts.team_member_role(self.ann, self.team, self.bob['id'], True)
		await accounts.team_member_remove(self.ann, self.team, self.ann['id'])
		self.assertTrue((await accounts.teams(self.bob))[0]['owner'])


	async def test_unknown_members(self):
		'''Unknown users and non-members are reported.'''

		with self.assertRaises(LookupError):
			await accounts.team_member_add(self.ann, self.team, 'ghost')
		cat = await self.user('cat')
		with self.assertRaises(LookupError):
			await accounts.team_member_remove(self.ann, self.team, cat['id'])
		with self.assertRaises(LookupError):
			await accounts.team_member_role(self.ann, self.team, cat['id'], True)


	async def test_admin_sees_all(self):
		'''Admins see and manage every team.'''

		root = await self.user('root', admin=True)
		self.assertEqual([t['name'] for t in await accounts.teams(root)], ['crew'])
		await accounts.team_delete(root, self.team)
		self.assertEqual(await accounts.teams(self.ann), [])


class TestNotifications(Base):
	'''Inbox.'''

	async def test_hidden_after_losing_access(self):
		'''Notifications about tasks the user can no longer see are dropped; read marks them.'''

		ann, bob = await self.user('ann'), await self.user('bob')
		self.act(ann)
		t     = await self.task('Ann', 'x')
		share = (await accounts.share_add(t['project_id'], 'viewer', 'bob'))[1]['id']
		async with kanban.connect() as db:
			for _ in range(2):
				await db.execute("INSERT INTO notifications (user_id, task_id, kind, actor, text, created) VALUES (?, ?, 'mention', 'ann', 'hi', ?)", (bob['id'], t['id'], kanban.now()))
		self.assertEqual((await accounts.notifications(bob))['unread'], 2)
		first = (await accounts.notifications(bob))['notifications'][0]['id']
		await accounts.notifications_read(bob, [first])
		self.assertEqual((await accounts.notifications(bob))['unread'], 1)
		await accounts.share_remove(share)
		self.assertEqual(await accounts.notifications(bob), {'notifications': [], 'unread': 0})



if __name__ == '__main__':
	unittest.main()
