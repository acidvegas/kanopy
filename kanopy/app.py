#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/app.py

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request

from pathlib import Path

try:
	from flask import Flask, Response, g, request, send_from_directory
except ImportError:
	raise ImportError('missing flask library (pip install flask)')

try:
	from werkzeug.middleware.proxy_fix import ProxyFix
except ImportError:
	raise ImportError('missing werkzeug library (pip install flask)')

try:
	from waitress import serve
except ImportError:
	raise ImportError('missing waitress library (pip install waitress)')

from . import __version__
from . import accounts
from . import database
from . import kanban
from . import mcp_server
from . import notify
from . import sso
from . import twofactor


COOKIE = 'kb_session'
SSO_COOKIE = 'kb_sso' # the state of a GitHub or Google sign-in this browser started
FAILS       = {} # client ip -> monotonic times of recent failed sign-ins
FAILS_LOCK  = threading.Lock()
FAIL_LIMIT  = 5
FAIL_WINDOW = 900 # seconds
ACCOUNT_FAILS = {} # username -> monotonic times of recent wrong passwords for it, from any address
ACCOUNT_LIMIT = 10 # wrong passwords per account per FAIL_WINDOW before its password sign-in pauses
MADE        = {} # client ip -> monotonic times of accounts it made recently
MADE_LIMIT  = 5 # new accounts per address per MADE_WINDOW, so open signup cannot be flooded
MADE_WINDOW = 3600 # seconds
HOST   = os.environ.get('KANOPY_HOST', '127.0.0.1')
TOKEN_DENY = re.compile(r'^/api/(invites|me|tokens|teams|shares|users|settings|version|sso|projects/\d+/(shares|people))(/|$)') # account and admin endpoints: API tokens get the board only, so one can never mint another
OPEN   = ('/api/login', '/api/logout', '/api/setup', '/api/signup', '/api/invites/check', '/api/sso/') # API paths that work signed out
PORT   = int(os.environ.get('KANOPY_PORT', '8000'))
THREADS = 16 # requests served at once; open pages poll every 15s, so many viewers need more than waitress's default 4
STATIC = Path(__file__).parent.parent / 'static'
URL    = os.environ.get('KANOPY_URL', '').rstrip('/') # public address when behind a reverse proxy
RELEASES     = 'https://api.github.com/repos/acidvegas/kanopy/releases/latest'
UPDATE_CHECK = os.environ.get('KANOPY_UPDATE_CHECK', '1') != '0' # 0 turns off the admin's "update available" check
LATEST       = {'tag': None, 'at': -1e9} # newest release tag and when it was last asked for (monotonic)

notify.BASE_URL = URL or f'http://{HOST}:{PORT}'

app = Flask(__name__, static_folder=None)
app.config['MAX_CONTENT_LENGTH'] = 4 * kanban.MAX_FILE

if URL:
	app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1) # the proxy's X-Forwarded-For/-Proto give the real client ip (sign-in limit) and https (Secure cookie)


@app.get('/api/invites')
def api_invites() -> dict:
	'''List invites (admin).'''

	return {'invites': accounts.invites(g.user)}


@app.get('/api/invites/check/<token>')
def api_invite_check(token: str) -> dict:
	'''Say whether an invite link can still be used.'''

	accounts.invite_check(token)

	return {'ok': True}


@app.post('/api/invites')
def api_invite_create() -> dict:
	'''Create a single-use invite link (admin).'''

	invite = accounts.invite_create(g.user)

	return dict(invite, url=f'{notify.BASE_URL}/#/invite/{invite["token"]}')


@app.delete('/api/invites/<int:invite_id>')
def api_invite_delete(invite_id: int) -> dict:
	'''Revoke an unused invite (admin).'''

	accounts.invite_delete(g.user, invite_id)

	return {'ok': True}


@app.post('/api/login')
def api_login() -> Response:
	'''Sign in and set the session cookie.'''

	if not accounts.PASSWORDS:
		raise PermissionError('password sign-in is turned off on this board; use a sign-in button')

	body    = json_body()
	ip, now = attempt()
	name    = str(body.get('username') or '').strip().lower()

	with FAILS_LOCK:
		ACCOUNT_FAILS[name] = [t for t in ACCOUNT_FAILS.get(name, []) if now - t < FAIL_WINDOW]
		paused = len(ACCOUNT_FAILS[name]) >= ACCOUNT_LIMIT

	if paused: # many addresses guessing one account: pause its password sign-in for everyone, the same for unknown names so it reveals nothing
		raise PermissionError('too many wrong passwords for this account; password sign-in for it is paused for a few minutes')

	try:
		user_id = accounts.password_user(body.get('username'), body.get('password'))
	except PermissionError:
		account_failed(name, now)
		raise # a wrong password keeps its slot
	except Exception:
		forgive(ip, now)
		raise

	forgive(ip, now)

	with FAILS_LOCK:
		ACCOUNT_FAILS.pop(name, None)

	if ways := twofactor.methods(user_id):
		return {'two_factor': ways, 'ticket': twofactor.ticket_new(user_id)}

	return session_response(accounts.session_create(user_id))


@app.post('/api/login/2fa')
def api_login_2fa() -> Response:
	'''Finish signing in with an authenticator code, a recovery code or a passkey, and set the session cookie.'''

	body    = json_body()
	ip, now = attempt()
	rp_id, origin = site()

	try:
		user_id = twofactor.ticket_finish(body.get('ticket'), body.get('code'), body.get('passkey'), rp_id, origin)
	except PermissionError:
		raise # a wrong code keeps its slot
	except Exception:
		forgive(ip, now)
		raise

	forgive(ip, now)
	return session_response(accounts.session_create(user_id))


@app.post('/api/login/passkey')
def api_login_passkey() -> dict:
	'''Return the browser options for finishing a sign-in with a passkey.'''

	return twofactor.ticket_passkey(json_body().get('ticket'), site()[0])


def attempt() -> tuple:
	'''Take a sign-in slot for the client's address up front, so parallel guesses cannot all slip past the limit; returns (ip, the slot's time).'''

	ip  = request.remote_addr or ''
	now = time.monotonic()

	with FAILS_LOCK:
		for old in [key for key, times in FAILS.items() if key != ip and all(now - t >= FAIL_WINDOW for t in times)]:
			del FAILS[old] # addresses whose failures have all expired
		FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < FAIL_WINDOW]
		if len(FAILS[ip]) >= FAIL_LIMIT:
			raise PermissionError('too many failed sign-ins, try again in a few minutes')
		FAILS[ip].append(now)

	return ip, now


def account_failed(name: str, at: float):
	'''
	Count a wrong password for an account; the one that pauses it pushes a warning to its owner.

	:param name: Username as typed, lowercased
	:param at: When (monotonic)
	'''

	with FAILS_LOCK:
		for old in [key for key, times in ACCOUNT_FAILS.items() if key != name and all(at - t >= FAIL_WINDOW for t in times)]:
			del ACCOUNT_FAILS[old]
		ACCOUNT_FAILS.setdefault(name, []).append(at)
		paused = len(ACCOUNT_FAILS[name]) == ACCOUNT_LIMIT

	if paused:
		with kanban.connect() as db:
			user = db.execute(f'SELECT {notify.PUSH_COLS} FROM users WHERE username = ?', (name,)).fetchone()
		if user and user['ntfy_topic']:
			threading.Thread(target=account_warn, args=(dict(user),), daemon=True).start()


def account_warn(user: dict):
	'''
	Push the paused-sign-in warning to an account's owner; a failed push is only logged.

	:param user: Owner, with the push columns
	'''

	try:
		notify.send(user, 'kanopy sign-in paused', f'{ACCOUNT_LIMIT} wrong passwords for your account in {FAIL_WINDOW // 60} minutes, from any address. Password sign-in is paused for a few minutes; if this was not you, change your password.', tags='warning')
	except Exception as exc:
		logging.warning('sign-in warning push failed: %s', exc)


def new_account(make):
	'''
	Make an account through make(), allowing MADE_LIMIT per client address per MADE_WINDOW; a failed try gives its slot back.

	:param make: Callable that creates the account and returns its session token
	'''

	ip  = request.remote_addr or ''
	now = time.monotonic()

	with FAILS_LOCK:
		for old in [key for key, times in MADE.items() if key != ip and all(now - t >= MADE_WINDOW for t in times)]:
			del MADE[old]
		MADE[ip] = [t for t in MADE.get(ip, []) if now - t < MADE_WINDOW]
		if len(MADE[ip]) >= MADE_LIMIT:
			raise PermissionError('too many new accounts from this address; try again later')
		MADE[ip].append(now)

	try:
		return make()
	except Exception:
		with FAILS_LOCK:
			MADE[ip].remove(now)
		raise


def forgive(ip: str, at: float):
	'''
	Give back a sign-in slot taken up front, for a sign-in that did not fail on the password.

	:param ip: Client address
	:param at: The slot's time
	'''

	with FAILS_LOCK:
		if at in FAILS.get(ip, []):
			FAILS[ip].remove(at)
		if not FAILS.get(ip):
			FAILS.pop(ip, None)


@app.post('/api/logout')
def api_logout() -> Response:
	'''End the session and clear the cookie.'''

	accounts.session_delete(request.cookies.get(COOKIE))
	resp = Response('{"ok": true}', mimetype='application/json')
	resp.delete_cookie(COOKIE)

	return resp


@app.get('/api/me')
def api_me() -> dict:
	'''Return the signed-in user with their unread notification count, whether passwords work on this board, and how this session signed in.'''

	return dict(g.user, unread=accounts.notifications(g.user)['unread'], ntfy_token_set=accounts.ntfy_token_set(g.user['id']), password_set=accounts.password_set(g.user['id']), passwords=accounts.PASSWORDS, signed_in_with=accounts.session_method(request.cookies.get(COOKIE)))


@app.put('/api/me/avatar')
def api_me_avatar() -> dict:
	'''Set the signed-in user's picture from an uploaded image (field "file").'''

	f = request.files.get('file')

	if not f:
		raise ValueError('no image uploaded')

	return accounts.avatar_set(g.user, f.read(), f.mimetype)


@app.delete('/api/me/avatar')
def api_me_avatar_delete() -> dict:
	'''Remove the signed-in user's picture.'''

	return accounts.avatar_set(g.user, b'', '')


@app.post('/api/me/test')
def api_me_test() -> dict:
	'''Send a test push to the signed-in user's own ntfy topic.'''

	with kanban.connect() as db:
		user = dict(db.execute(f'SELECT {notify.PUSH_COLS} FROM users WHERE id = ?', (g.user['id'],)).fetchone())

	if not user['ntfy_topic']:
		raise ValueError('set your ntfy topic first')

	try:
		notify.send(user, 'kanopy test', 'Your notifications are working.', tags='tada')
	except Exception as exc:
		raise ValueError(f'ntfy push failed: {exc}') from None

	return {'ok': True}


@app.patch('/api/me')
def api_me_update() -> dict:
	'''Update the signed-in user's password, ntfy topic or notification toggles.'''

	user = accounts.user_update(g.user, json_body(), None if 'X-Key' in request.headers else request.cookies.get(COOKIE))

	return dict(user, ntfy_token_set=accounts.ntfy_token_set(user['id']), password_set=accounts.password_set(user['id']))


@app.get('/api/me/sessions')
def api_sessions() -> dict:
	'''List the signed-in user's sessions.'''

	return {'sessions': accounts.sessions(g.user, request.cookies.get(COOKIE))}


@app.delete('/api/me/sessions')
def api_sessions_end() -> dict:
	'''Sign out every session of the signed-in user but this one.'''

	return {'sessions': accounts.sessions_end(g.user, request.cookies.get(COOKIE))}


@app.delete('/api/me/sessions/<session>')
def api_session_end(session: str) -> dict:
	'''Sign out one of the signed-in user's other sessions.'''

	return {'sessions': accounts.sessions_end(g.user, request.cookies.get(COOKIE), session)}


@app.get('/api/me/2fa')
def api_2fa() -> dict:
	'''Return the signed-in user's second factors: authenticator on, passkeys, recovery codes left.'''

	return twofactor.status(g.user)


@app.post('/api/me/2fa/totp')
def api_2fa_totp() -> dict:
	'''Start setting up an authenticator app; returns its secret and otpauth:// link.'''

	return twofactor.totp_begin(g.user, json_body().get('password'))


@app.post('/api/me/2fa/totp/confirm')
def api_2fa_totp_confirm() -> dict:
	'''Turn the authenticator app on with a code from it.'''

	return twofactor.totp_confirm(g.user, json_body().get('code'))


@app.delete('/api/me/2fa/totp')
def api_2fa_totp_off() -> dict:
	'''Turn the authenticator app off.'''

	return twofactor.totp_disable(g.user, json_body().get('password'))


@app.post('/api/me/2fa/recovery')
def api_2fa_recovery() -> dict:
	'''Replace the recovery codes; the new ones are only shown in this response.'''

	return twofactor.recovery_regenerate(g.user, json_body().get('password'))


@app.post('/api/me/2fa/passkeys/options')
def api_2fa_passkey_options() -> dict:
	'''Return the browser options for adding a passkey.'''

	return twofactor.passkey_options(g.user, json_body().get('password'), site()[0])


@app.post('/api/me/2fa/passkeys')
def api_2fa_passkey_add() -> dict:
	'''Store a passkey the browser just made.'''

	body = json_body()

	return twofactor.passkey_add(g.user, body.get('name'), body.get('credential'), *site())


@app.delete('/api/me/2fa/passkeys/<int:passkey_id>')
def api_2fa_passkey_remove(passkey_id: int) -> dict:
	'''Remove a passkey.'''

	return twofactor.passkey_remove(g.user, passkey_id, json_body().get('password'))


@app.get('/api/me/sso')
def api_me_sso() -> dict:
	'''Return the GitHub and Google sign-ins the signed-in user can link or has linked.'''

	return {'providers': sso.linked(g.user)}


@app.delete('/api/me/sso/<name>')
def api_me_sso_unlink(name: str) -> dict:
	'''Unlink a GitHub or Google sign-in from the signed-in user.'''

	return {'providers': sso.unlink(g.user, name)}


@app.get('/api/notifications')
def api_notifications() -> dict:
	'''Return the signed-in user's inbox.'''

	return accounts.notifications(g.user)


@app.post('/api/notifications/read')
def api_notifications_read() -> dict:
	'''Mark notifications read (all when no ids are given).'''

	accounts.notifications_read(g.user, json_body().get('ids'))

	return accounts.notifications(g.user)


@app.get('/api/projects/<int:project_id>/shares')
def api_shares(project_id: int) -> dict:
	'''List who a project is shared with.'''

	return {'shares': accounts.shares(project_id)}


@app.get('/api/projects/<int:project_id>/people')
def api_people(project_id: int) -> dict:
	'''List who can see a project, the most recently active first.'''

	return {'people': accounts.people(project_id)}


@app.post('/api/projects/<int:project_id>/shares')
def api_share_add(project_id: int) -> dict:
	'''Share a project with a user or team.'''

	body = json_body()

	return {'shares': accounts.share_add(project_id, body.get('role', 'viewer'), body.get('username'), body.get('team'))}


@app.delete('/api/shares/<int:share_id>')
def api_share_remove(share_id: int) -> dict:
	'''Remove a share.'''

	return {'shares': accounts.share_remove(share_id)}


@app.get('/api/setup')
def api_setup_needed() -> dict:
	'''Say whether the first admin still has to be created, whether anyone may sign up, whether passwords work, and which sign-in providers are on.'''

	return {'needed': accounts.setup_needed(), 'signup': notify.settings()['signup'], 'passwords': accounts.PASSWORDS, 'sso': [{'provider': name, 'label': sso.PROVIDERS[name]['label']} for name in sso.enabled()]}


@app.post('/api/setup')
def api_setup() -> Response:
	'''Create the first admin on an empty board and sign in.'''

	body  = json_body()
	return session_response(accounts.setup(body.get('username'), body.get('password'), body.get('token')))


@app.post('/api/signup')
def api_signup() -> Response:
	'''Create an account from an invite link, or without one when signup is open, and sign in.'''

	if not accounts.PASSWORDS:
		raise PermissionError('password signup is turned off on this board; use a sign-up button')

	body = json_body()

	return session_response(new_account(lambda: accounts.signup(body.get('token', ''), body.get('username'), body.get('password'))))


@app.get('/api/sso/<name>')
def api_sso_start(name: str) -> Response:
	'''Send the browser to GitHub, Google or the OpenID Connect provider to sign in, sign up (?invite=token) or link the signed-in account (?link=1).'''

	if request.args.get('link') and not g.user:
		return sso_redirect('error', 'sign in first, then link the account in Settings')

	try:
		url, state = sso.start(name, g.user if request.args.get('link') else None, request.args.get('invite', ''))
	except LookupError as exc:
		return sso_redirect('error', str(exc))

	resp = Response(status=302, headers={'Location': url})
	resp.set_cookie(SSO_COOKIE, state, max_age=sso.FLOW_SECONDS, httponly=True, samesite='Lax', secure=request.is_secure, path='/api/sso/')

	return resp


@app.get('/api/sso/<name>/callback')
def api_sso_callback(name: str) -> Response:
	'''Where the provider sends the browser back: sign in, link, or go on to pick a username for a new account.'''

	if request.args.get('error'):
		resp = sso_redirect('error', 'the sign-in was cancelled' if request.args['error'] == 'access_denied' else f'the sign-in failed: {request.args["error"]}')
	else:
		try:
			done = sso.finish(name, request.args.get('state'), request.cookies.get(SSO_COOKIE), request.args.get('code', ''))
		except (LookupError, PermissionError, ValueError) as exc:
			done = {'error': str(exc)}
		if 'user' in done:
			resp = sso_redirect() # two-factor guards password sign-in; a provider does its own
			resp.set_cookie(COOKIE, accounts.session_create(done['user'], name), max_age=accounts.SESSION_DAYS * 86400, httponly=True, samesite='Lax', secure=request.is_secure)
		elif 'linked' in done:
			resp = sso_redirect('linked', done['linked'])
		elif 'signup' in done:
			resp = sso_redirect('signup', done['signup'], name=done['name'], username=done['username'])
		else:
			resp = sso_redirect('error', done['error'])

	resp.delete_cookie(SSO_COOKIE, path='/api/sso/')

	return resp


@app.post('/api/sso/signup')
def api_sso_signup() -> Response:
	'''Create the account a provider sign-in is waiting on, with the username picked, and sign in.'''

	body = json_body()

	return session_response(new_account(lambda: sso.signup(body.get('ticket'), body.get('username'))))


def sso_redirect(key: str = None, value: str = '', **extra) -> Response:
	'''
	Send the browser back to the page after a GitHub or Google sign-in, with the outcome in the address's #fragment (never sent to servers or logs).

	:param key: error, linked or signup; None goes straight to the board
	:param value: Its value
	:param extra: More fragment fields
	'''

	where = f'{URL}/#/sso?' + urllib.parse.urlencode({key: value, **extra}) if key else f'{URL}/#/board/all'

	return Response(status=302, headers={'Location': where})


@app.get('/api/teams')
def api_teams() -> dict:
	'''List the signed-in user's teams.'''

	return {'teams': accounts.teams(g.user)}


@app.post('/api/teams')
def api_team_create() -> dict:
	'''Create a team.'''

	return {'teams': accounts.team_create(g.user, json_body().get('name'))}


@app.delete('/api/teams/<int:team_id>')
def api_team_delete(team_id: int) -> dict:
	'''Delete a team.'''

	return {'teams': accounts.team_delete(g.user, team_id)}


@app.post('/api/teams/<int:team_id>/members')
def api_team_member_add(team_id: int) -> dict:
	'''Add a member by username.'''

	return {'teams': accounts.team_member_add(g.user, team_id, json_body().get('username'))}


@app.delete('/api/teams/<int:team_id>/members/<int:user_id>')
def api_team_member_remove(team_id: int, user_id: int) -> dict:
	'''Remove a member, or leave.'''

	return {'teams': accounts.team_member_remove(g.user, team_id, user_id)}


@app.patch('/api/teams/<int:team_id>/members/<int:user_id>')
def api_team_member_role(team_id: int, user_id: int) -> dict:
	'''Promote or demote a team owner.'''

	return {'teams': accounts.team_member_role(g.user, team_id, user_id, json_body().get('owner'))}


@app.put('/api/teams/<int:team_id>/webhook')
def api_team_webhook(team_id: int) -> dict:
	'''Set or clear the team's webhook URL.'''

	return {'teams': accounts.team_webhook(g.user, team_id, json_body().get('url'))}


@app.get('/api/tokens')
def api_tokens() -> dict:
	'''List the signed-in user's API tokens.'''

	return {'tokens': accounts.tokens(g.user)}


@app.post('/api/tokens')
def api_token_create() -> dict:
	'''Create an API token; the secret is only shown in this response.'''

	body = json_body()

	return accounts.token_create(g.user, body.get('name'), body.get('role') or 'owner', body.get('projects'), body.get('days'))


@app.delete('/api/tokens/<int:token_id>')
def api_token_delete(token_id: int) -> dict:
	'''Revoke an API token.'''

	accounts.token_delete(g.user, token_id)

	return {'ok': True}


@app.get('/api/users')
def api_users() -> dict:
	'''List the users the signed-in user may see (for assigning, sharing and mentions): everyone for an admin, else people they work with.'''

	return {'users': accounts.users_visible(g.user)}


@app.get('/api/users/<int:user_id>/avatar')
def api_user_avatar(user_id: int) -> Response:
	'''Return a user's picture.'''

	data, mime = accounts.avatar_get(user_id)

	return Response(data, mimetype=mime, headers={'Cache-Control': 'private, max-age=86400', 'X-Content-Type-Options': 'nosniff'})


@app.get('/api/users/<int:user_id>/footprint')
def api_user_footprint(user_id: int) -> dict:
	'''What deleting a user would remove (admin).'''

	return accounts.user_footprint(g.user, user_id)


@app.delete('/api/users/<int:user_id>')
def api_user_delete(user_id: int) -> dict:
	'''Delete a user and their projects (admin); keep_labels keeps their labels as yours.'''

	accounts.user_delete(g.user, user_id, keep_labels=json_body().get('keep_labels', True) is not False)

	return {'users': accounts.users()}


@app.delete('/api/users/<int:user_id>/2fa')
def api_user_2fa_reset(user_id: int) -> dict:
	'''Turn off a locked-out user's second factors (admin).'''

	twofactor.reset(g.user, user_id)

	return {'ok': True}


@app.post('/api/users/<int:user_id>/password')
def api_user_reset(user_id: int) -> dict:
	'''Set a user's password (admin).'''

	accounts.user_reset(g.user, user_id, json_body().get('password', ''))

	return {'ok': True}


@app.post('/api/tasks/<int:task_id>/attachments')
def api_attachment_add(task_id: int) -> dict:
	'''Attach one or more uploaded files to a task.'''

	files = request.files.getlist('file')

	if not files:
		raise ValueError('no file uploaded')

	for f in files:
		kanban.attachment_add(task_id, f.filename, f.mimetype, f.read())

	return kanban.task(task_id)


@app.delete('/api/attachments/<int:attachment_id>')
def api_attachment_delete(attachment_id: int) -> dict:
	'''Delete an attachment.'''

	return kanban.attachment_delete(attachment_id)


@app.get('/api/attachments/<int:attachment_id>')
def api_attachment_get(attachment_id: int) -> Response:
	'''Return an attachment's contents.'''

	row = kanban.attachment_get(attachment_id)

	return Response(row['data'], mimetype=row['mime'], headers={'Content-Disposition': f"attachment; filename*=UTF-8''{urllib.parse.quote(row['name'])}", 'X-Content-Type-Options': 'nosniff'})


@app.post('/api/tasks/bulk')
def api_bulk() -> dict:
	'''Apply one change to many tasks.'''

	body    = json_body()
	ids     = [int(i) for i in body.get('ids', [])]
	watch   = notify.webhook_tasks(ids) # only tasks a team webhook will hear about need before/after copies
	before  = {task_id: kanban.task(task_id) for task_id in watch}
	changed = kanban.bulk(ids, body)

	notify.webhook_bulk('deleted' if body.get('delete') else 'updated', before, {} if body.get('delete') else {task_id: kanban.task(task_id) for task_id in watch})

	return {'changed': changed}


@app.post('/api/tasks/<int:task_id>/comments')
def api_comment(task_id: int) -> dict:
	'''Add a comment to a task from the web UI.'''

	body = json_body().get('body', '')
	task = kanban.comment_add(task_id, g.user['username'], body)
	notify.task_event(task, task, body)

	return task


@app.get('/api/context')
def api_context() -> Response:
	'''Plain-text briefing for an agent session: the project mapped to ?cwd= and its open tasks, empty when none matches.'''

	return Response(mcp_server.context(request.args.get('cwd', '')), mimetype='text/plain')


@app.post('/api/labels')
def api_label_create() -> dict:
	'''Create a personal label, or a global one when the body has global (admin only).'''

	body = json_body()
	kanban.label_create(body.get('name', ''), body.get('color'), bool(body.get('global')))

	return {'ok': True}


@app.delete('/api/labels')
def api_label_delete() -> dict:
	'''Delete a label everywhere.'''

	kanban.label_delete(request.args.get('name', ''))

	return {'ok': True}


@app.patch('/api/labels')
def api_label_update() -> dict:
	'''Rename (merging into an existing label) and/or recolor a label.'''

	body = json_body()
	kanban.label_update(body.get('name', ''), body.get('new_name'), body.get('color'))

	return {'ok': True}


@app.get('/api/labels')
def api_labels() -> dict:
	'''Return the global labels and the user's own, with usage counts.'''

	return {'labels': kanban.labels()}


@app.post('/api/tasks/<int:task_id>/links')
def api_link_add(task_id: int) -> dict:
	'''Link a task to another task.'''

	body = json_body()

	return kanban.link_add(task_id, body.get('kind'), int(body.get('other') or 0))


@app.delete('/api/tasks/<int:task_id>/links')
def api_link_remove(task_id: int) -> dict:
	'''Remove a link between two tasks.'''

	return kanban.link_remove(task_id, request.args.get('kind'), int(request.args.get('other') or 0))


@app.get('/api/projects/<int:project_id>/activity')
def api_project_activity(project_id: int) -> dict:
	'''Return task history across a project and its sub-projects, newest first, a page at a time.'''

	return {'events': kanban.activity(project_id, request.args.get('before', 0, type=int))}


@app.post('/api/projects')
def api_project_create() -> dict:
	'''Create a project by path.'''

	body = json_body()

	return kanban.project_save(body.get('path'), description=body.get('description'), folder=body.get('folder'))


@app.delete('/api/projects/<int:project_id>')
def api_project_delete(project_id: int) -> dict:
	'''Delete an empty project.'''

	kanban.project_delete(project_id)

	return {'ok': True}


@app.post('/api/projects/order')
def api_project_order() -> dict:
	'''Set the parent and order of a group of sibling projects.'''

	body = json_body()
	kanban.project_order(body.get('parent_id'), [int(i) for i in body.get('ids', [])])

	return {'ok': True}


@app.patch('/api/projects/<int:project_id>')
def api_project_update(project_id: int) -> dict:
	'''Rename/move, describe, archive or color a project.'''

	body = json_body()

	return kanban.project_save(body.get('path'), project_id, body.get('description'), body.get('archived'), body.get('color'), body.get('folder'))


@app.get('/api/projects')
def api_projects() -> dict:
	'''Return every project with paths and open counts.'''

	return {'projects': kanban.projects()}


@app.post('/api/reorder')
def api_reorder() -> dict:
	'''Set the status and order of the tasks in one column.'''

	body = json_body()
	kanban.reorder(body.get('status'), [int(i) for i in body.get('ids', [])])

	return {'ok': True}


@app.get('/api/repeats')
def api_repeats() -> dict:
	'''Return future dates of repeating tasks between from and to (YYYY-MM-DD), for the calendar.'''

	return {'dates': kanban.repeat_dates(request.args.get('from', ''), request.args.get('to', ''))}


@app.get('/api/search')
def api_search() -> dict:
	'''Search task titles, descriptions and comments.'''

	args     = request.args
	statuses = [v for v in args.get('status', '').split(',') if v]
	fields   = [v for v in args.get('fields', '').split(',') if v]

	results, total = kanban.search(args.get('q', ''), args.get('project', type=int), statuses, args.get('label') or None, args.get('priority', 0, type=int), args.get('due', ''), fields, args.get('sort', 'updated'), args.get('assignee') or None, limit=300)

	return {'results': results, 'total': total}


@app.get('/api/revision')
def api_revision() -> dict:
	'''Return the board's change counter; open pages poll it and reload when it moves.'''

	return {'revision': kanban.revision()}


@app.get('/api/version')
def api_version() -> dict:
	'''Return the running version and the newest GitHub release, for the admin's update notice.'''

	accounts.need_admin(g.user)
	latest = latest_release()

	return {'current': __version__, 'latest': latest, 'outdated': bool(latest) and version_key(latest) > version_key(__version__), 'check': UPDATE_CHECK}


@app.get('/api/settings')
def api_settings() -> dict:
	'''Return the board's notification times, default timezone and auto-archive setting.'''

	accounts.need_admin(g.user)

	return notify.settings()


@app.put('/api/settings')
def api_settings_save() -> dict:
	'''Save the board's notification times, default timezone and auto-archive setting.'''

	accounts.need_admin(g.user)
	notify.save(json_body())
	housekeep()

	return api_settings()


@app.get('/api/tasks/<int:task_id>')
def api_task(task_id: int) -> dict:
	'''Return a full task.'''

	return kanban.task(task_id)


@app.post('/api/tasks')
def api_task_create() -> dict:
	'''Create a task.'''

	task = kanban.task_create(json_body())
	notify.task_event(None, task)

	return task


@app.delete('/api/tasks/<int:task_id>')
def api_task_delete(task_id: int) -> dict:
	'''Move a task to the trash.'''

	task = kanban.task(task_id)
	kanban.task_delete(task_id)
	notify.webhook('deleted', None, task)

	return {'ok': True}


@app.patch('/api/tasks/<int:task_id>')
def api_task_update(task_id: int) -> dict:
	'''Update task fields.'''

	before = kanban.task(task_id)
	body   = json_body()
	was    = body.pop('description_was', None) # the text the web editor started from

	if was is not None and 'description' in body and was != before['description']:
		return {'error': 'the description changed while you were editing it', 'description': before['description']}, 409

	after = kanban.task_update(task_id, body)
	notify.task_event(before, after)

	return after


@app.get('/api/tasks')
def api_tasks() -> dict:
	'''Return task cards for all projects or one project subtree; done_limit keeps only that many finished tasks, newest first, and reports how many there are; brief=1 returns slim rows.'''

	project = request.args.get('project', type=int)
	limit   = request.args.get('done_limit', type=int)

	if request.args.get('brief'): # id, title, project and status only, for the link box
		return {'tasks': kanban.tasks(project, brief=True)}

	if limit is None:
		return {'tasks': kanban.tasks(project)}

	return {'tasks': kanban.tasks(project, done_limit=limit), 'done_total': kanban.done_count(project)}


@app.get('/api/trash')
def api_trash() -> dict:
	'''Return the deleted tasks the user can restore.'''

	return {'trash': kanban.trash_list(), 'days': kanban.TRASH_DAYS}


@app.post('/api/trash/<int:trash_id>/restore')
def api_trash_restore(trash_id: int) -> dict:
	'''Restore a deleted task.'''

	return kanban.trash_restore(trash_id)


@app.before_request
def auth():
	'''Identify the user from an API token (X-Key header) or the session cookie; the MCP endpoint takes tokens only. Everything under /api except OPEN needs a user.'''

	g.user = None
	path   = request.path

	if not (path.startswith('/api/') or path == '/mcp'):
		return

	if path.startswith('/api/') and request.method not in ('GET', 'HEAD', 'OPTIONS') and not request.headers.get('X-Key'): # cookie-signed writes only
		origin = request.headers.get('Origin')
		if (origin and origin not in (request.host_url.rstrip('/'), URL)) or request.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site'):
			return {'error': 'cross-site request refused'}, 403
		if request.content_length and request.mimetype not in ('application/json', 'multipart/form-data'):
			return {'error': 'requests must send JSON'}, 415

	if 'X-Key' in request.headers or path == '/mcp':
		g.user = accounts.user_by_token(request.headers.get('X-Key', '')) # a sent key is the only credential, so a bad one never falls back to the cookie
	else:
		g.user = accounts.user_by_session(request.cookies.get(COOKIE), request.headers.get('User-Agent', ''))

	body = request.get_json(silent=True) if path == '/mcp' and 'X-Key' not in request.headers else None
	if not g.user and isinstance(body, dict) and body.get('method') in mcp_server.OPEN_METHODS:
		return # no token: the handshake and tool list only; every tool call needs one

	if not g.user and not path.startswith(OPEN):
		return {'error': 'sign in first'}, 401

	if g.user and 'X-Key' in request.headers and TOKEN_DENY.match(path):
		return {'error': 'API tokens can only use the board; sign in to manage your account'}, 403

	if g.user and g.user.get('read_only') and path.startswith('/api/') and request.method not in ('GET', 'HEAD', 'OPTIONS'):
		return {'error': 'this API token is read-only'}, 403

	kanban.ACTOR.set(g.user)


@app.after_request
def count_change(resp: Response) -> Response:
	'''Bump the revision after any successful write, and tell every API response the current one (writes also send the one before).'''

	path = request.path

	if path.startswith('/api/') or path == '/mcp':
		write = request.method not in ('GET', 'HEAD', 'OPTIONS') and resp.status_code < 400 and not path.startswith(('/api/login', '/api/logout', '/api/notifications/read'))
		if path == '/mcp':
			write = resp.status_code < 400 and g.get('mcp_write', False) # set by the endpoint: a tool call that succeeded and can change something
		resp.headers['X-Revision'] = str(kanban.revision_bump() if write else kanban.revision())
		if write:
			resp.headers['X-Revision-Was'] = str(int(resp.headers['X-Revision']) - 1) # the page only skips a reload when this write was the sole change since its last load

	return resp


@app.teardown_request
def auth_end(exc: Exception = None):
	'''Forget the signed-in user and agent once the request is done.'''

	kanban.ACTOR.set(None)
	kanban.AGENT.set(None)
	kanban.SESSION.set(None)


def housekeep():
	'''Write the daily database backup, archive tasks done longer than the archive_days setting and empty old trash.'''

	kanban.backup()
	kanban.trash_purge()
	notify.sent_purge()
	days = int(notify.settings()['archive_days'])

	if days and kanban.archive_done(days):
		kanban.revision_bump()


def housekeep_loop():
	'''Run housekeep() every hour forever; meant for a daemon thread.'''

	while True:
		try:
			housekeep()
		except Exception as exc:
			logging.warning('housekeeping failed: %s', exc)
		time.sleep(3600)


def latest_release() -> str:
	'''Return the newest release tag on GitHub, asked at most every 12 hours (every hour after a failure), or None.'''

	if not UPDATE_CHECK:
		return None

	now = time.monotonic()

	if now - LATEST['at'] < (43200 if LATEST['tag'] else 3600):
		return LATEST['tag']

	LATEST['at'] = now
	req = urllib.request.Request(RELEASES, headers={'User-Agent': notify.USER_AGENT, 'Accept': 'application/vnd.github+json'})

	try:
		with urllib.request.urlopen(req, timeout=5) as resp:
			LATEST['tag'] = json.load(resp).get('tag_name') or None
	except Exception as exc:
		logging.warning('update check failed: %s', exc)

	return LATEST['tag']


def version_key(tag: str) -> tuple:
	'''Turn v1.1.10 or 1.1.10 into (1, 1, 10) so versions compare as numbers.'''

	return tuple(int(part) for part in re.findall(r'\d+', tag)[:3])


def json_body() -> dict:
	'''Return the request's JSON object, or {} when there is no body; anything but an object is a 400.'''

	body = (request.get_json(force=True) or {}) if request.get_data() else {}

	if not isinstance(body, dict):
		raise ValueError('send a JSON object')

	return body


@app.errorhandler(LookupError)
@app.errorhandler(PermissionError)
@app.errorhandler(ValueError)
@app.errorhandler(TypeError)
@app.errorhandler(AttributeError)
def error(exc: Exception) -> tuple:
	'''Return lookup errors as 404, permission errors as 403, unique-rule clashes as 409 and validation errors (bad values or types, like a number where text belongs) as 400.'''

	return {'error': str(exc)}, 404 if isinstance(exc, LookupError) else 403 if isinstance(exc, PermissionError) else 409 if isinstance(exc, database.Duplicate) else 400


@app.get('/api/export')
def api_export() -> Response:
	'''Download a project (?project=id) and everything under it, or everything you can see, as JSON.'''

	project = request.args.get('project', type=int)
	data    = dict(kanopy=__version__, exported=kanban.now(), **kanban.export(project))
	name    = 'kanopy-' + (re.sub(r'[^a-z0-9]+', '-', data['projects'][0]['path'].lower()).strip('-') if project and data['projects'] else 'export') + '.json'

	return Response(json.dumps(data, indent='\t', ensure_ascii=False), mimetype='application/json', headers={'Content-Disposition': f'attachment; filename="{name}"'})


@app.get('/api/export/stats')
def api_export_stats() -> dict:
	'''Count what the full export holds and how big its file is, for the Data tab.'''

	data = dict(kanopy=__version__, exported=kanban.now(), **kanban.export())

	return dict(kanban.export_stats(), bytes=len(json.dumps(data, indent='\t', ensure_ascii=False).encode()))


@app.get('/health')
def health() -> tuple:
	'''Answer ok when the database responds, for Docker and uptime monitors; no sign-in needed.'''

	try:
		with kanban.connect() as db:
			db.execute('SELECT 1').fetchone()
	except Exception as exc:
		return f'database unreachable: {type(exc).__name__}', 503, {'Content-Type': 'text/plain'}

	return 'ok', 200, {'Content-Type': 'text/plain'}


@app.after_request
def security_headers(resp: Response) -> Response:
	'''No embedding in other sites, no MIME sniffing, and no full URLs leaked to other sites in Referer.'''

	resp.headers.setdefault('X-Frame-Options', 'DENY')
	resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
	resp.headers.setdefault('Referrer-Policy', 'same-origin')

	return resp


@app.get('/')
def index():
	'''Serve the single page app, with a Content-Security-Policy that runs only its own scripts and the one inline theme script, by hash.'''

	page   = (STATIC / 'index.html').read_text().replace('{{BASE}}', notify.BASE_URL)
	inline = [base64.b64encode(hashlib.sha256(code.encode()).digest()).decode() for code in re.findall(r'<script>(.*?)</script>', page, re.S)]
	policy = f"default-src 'self'; script-src 'self' {' '.join(f"'sha256-{h}'" for h in inline)}; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"

	return Response(page, mimetype='text/html', headers={'Content-Security-Policy': policy})


@app.post('/mcp')
def mcp() -> tuple:
	'''MCP endpoint (streamable HTTP, JSON responses, stateless). The X-Agent header tags comments.'''

	msg     = request.get_json(force=True)
	if not isinstance(msg, dict): # batches and other shapes are not supported
		return {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'send one JSON-RPC request object'}}, 400
	session = secrets.token_hex(3) if msg.get('method') == 'initialize' else re.sub(r'[^a-zA-Z0-9]', '', request.headers.get('Mcp-Session-Id', ''))[:16] # clients send back the id they were given, so each session can claim tasks as itself
	agent   = re.sub(r'[^a-z0-9_-]', '', request.headers.get('X-Agent', 'agent').lower())[:32] or 'agent'
	kanban.AGENT.set(agent)
	kanban.SESSION.set(session or None)
	if g.user:
		agent = f'{agent} ({g.user["username"]})'
		reply = mcp_server.handle(msg, agent, bool(g.user.get('read_only')), g.user.get('token_level', 4))
	else: # only mcp_server.OPEN_METHODS get here without a token
		reply = mcp_server.handle(msg, agent, anonymous=True)
	params  = msg.get('params') if isinstance(msg.get('params'), dict) else {}
	g.mcp_write = bool(reply) and msg.get('method') == 'tools/call' and not reply.get('result', {}).get('isError') and not mcp_server.reads_only(params.get('name'), params.get('arguments') if isinstance(params.get('arguments'), dict) else {})
	resp    = Response(json.dumps(reply), mimetype='application/json') if reply else Response('', 202)

	if session:
		resp.headers['Mcp-Session-Id'] = session

	return resp


def site() -> tuple:
	'''Return (host name, origin) passkeys are bound to: KANOPY_URL when set, else the address the request came to.'''

	url = urllib.parse.urlsplit(URL or request.host_url)

	return url.hostname, f'{url.scheme}://{url.netloc}'


def session_response(token: str) -> Response:
	'''
	Return {ok: true} with the session cookie set.

	:param token: Raw session token
	'''

	resp = Response('{"ok": true}', mimetype='application/json')
	resp.set_cookie(COOKIE, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True, samesite='Lax', secure=request.is_secure)

	return resp


@app.get('/<path:name>')
def static_file(name: str):
	'''Serve a static asset.'''

	return send_from_directory(STATIC, name)



if __name__ == '__main__':
	kanban.init()
	if accounts.setup_needed():
		print(f'kanopy has no admin yet; create one at {notify.BASE_URL}/#/setup/{accounts.SETUP_KEY}', flush=True)
	threading.Thread(target=notify.loop, daemon=True).start()
	threading.Thread(target=housekeep_loop, daemon=True).start()
	serve(app, host=HOST, port=PORT, threads=THREADS)
