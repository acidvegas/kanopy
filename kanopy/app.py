#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/app.py

import asyncio
import base64
import gzip
import html
import hashlib
import json
import logging
import os
import re
import secrets
import signal
import time
import urllib.parse

from pathlib import Path

try:
	import aiohttp
except ImportError:
	raise ImportError('missing aiohttp library (pip install aiohttp)')

try:
	from quart import Quart, Response, g, request, send_from_directory
	from werkzeug.exceptions import HTTPException
except ImportError:
	raise ImportError('missing quart library (pip install quart)')

try:
	import hypercorn.asyncio
	import hypercorn.config
	from hypercorn.middleware import ProxyFixMiddleware
except ImportError:
	raise ImportError('missing hypercorn library (pip install hypercorn)')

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
DEVICE_COOKIE = 'kb_device' # set by a password sign-in, so this browser can still sign in while others' wrong guesses have paused the account
SIGNUP_COOKIE = 'kb_sso_signup' # the signup ticket from a provider sign-in, so only the browser that signed in at the provider can pick the username
FAILS       = {} # client ip -> monotonic times of recent failed sign-ins
FAIL_LIMIT  = 5
FAIL_WINDOW = 900 # seconds
ACCOUNT_FAILS = {} # username -> monotonic times of recent wrong passwords for it, from any address
ACCOUNT_LIMIT = 10 # wrong passwords per account per FAIL_WINDOW before its password sign-in pauses
CODE_FAILS    = {} # user id -> monotonic times of recent wrong second-factor codes for it, from any address
MADE        = {} # client ip -> monotonic times of accounts it made recently
MADE_LIMIT  = 5 # new accounts per address per MADE_WINDOW, so open signup cannot be flooded
MADE_WINDOW = 3600 # seconds
STARTS      = {} # client ip -> monotonic times of GitHub, Google or OIDC sign-ins it started recently
START_LIMIT = 30 # sign-in starts per address per START_WINDOW, so a script cannot fill the pending sign-ins
START_WINDOW = 600 # seconds
HOST   = os.environ.get('KANOPY_HOST', '127.0.0.1')
TOKEN_DENY = re.compile(r'^/api/(invites|me|tokens|teams|shares|users|settings|version|sso|projects/\d+/(shares|people))(/|$)') # account and admin endpoints: API tokens get the board only, so one can never mint another
OPEN   = ('/api/login', '/api/logout', '/api/setup', '/api/signup', '/api/invites/check', '/api/sso/') # API paths that work signed out
PORT   = int(os.environ.get('KANOPY_PORT', '8000'))
STATIC = Path(__file__).parent.parent / 'static'
URL    = os.environ.get('KANOPY_URL', '').rstrip('/') # public address when behind a reverse proxy
RELEASES     = 'https://api.github.com/repos/acidvegas/kanopy/releases/latest'
UPDATE_CHECK = os.environ.get('KANOPY_UPDATE_CHECK', '1') != '0' # 0 turns off the admin's "update available" check
LATEST       = {'tag': None, 'at': -1e9} # newest release tag and when it was last asked for (monotonic)
INDEX        = None # the page and its Content-Security-Policy, built on the first request
ERROR_PAGE   = None # static/error.html, read on the first error page
ERRORS       = { # status -> (title, text) for the error pages people see in a browser
	400: ('Bad request', 'kanopy could not make sense of that request.'),
	403: ('No access', 'You do not have access to this page.'),
	404: ('Not found', 'There is nothing at this address. Boards and tasks live on the main page, at addresses like /#/task/123.'),
	405: ('Not allowed', 'This address does not take that kind of request.'),
	413: ('Too large', 'That request is bigger than kanopy accepts.'),
	500: ('Something broke', 'kanopy hit an unexpected error. It is in the server log; try again, and if it keeps happening, check the log.'),
	503: ('Unavailable', 'kanopy cannot reach its database right now. Try again in a moment.'),
}
WATCH        = {'revision': None, 'wake': None, 'task': None, 'closing': False} # the board's change counter as last read, the event open streams wait on, the task reading it, and whether kanopy is shutting down
WATCH_EVERY  = 1   # seconds between reads of the change counter, which catch writes from other processes (stdio MCP, other replicas)
KEEPALIVE    = 25  # seconds of quiet before an event stream sends a comment, so proxies keep it open
BACKGROUND   = set() # running fire-and-forget tasks, held so they are not garbage collected

notify.BASE_URL = URL or f'http://{"127.0.0.1" if HOST in ("0.0.0.0", "::") else HOST}:{PORT}' # bound to every address (as in Docker): links still need a real one
notify.ICON     = os.environ.get('KANOPY_NTFY_ICON', '')

app = Quart(__name__, static_folder=None)
app.json.sort_keys = False # sorting every reply's keys nearly doubled the cost of encoding the task list
app.config['MAX_CONTENT_LENGTH'] = 4 * kanban.MAX_FILE # the most any route takes; BODY_MAX is the usual limit
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0 # static files revalidate on every load (a 304 when unchanged), so a deploy shows up as soon as the app reopens

BODY_MAX  = 2 * 1024 * 1024 # bytes in a request body, checked before anything else so a signed-out client cannot make kanopy buffer 100 MB
BODY_BIG  = {'/api/tasks/<int:task_id>/attachments': 4 * kanban.MAX_FILE, '/api/me/avatar': 1024 * 1024} # the routes that take more

if URL:
	app.asgi_app = ProxyFixMiddleware(app.asgi_app, mode='legacy', trusted_hops=1) # the proxy's X-Forwarded-For/-Proto give the real client ip (sign-in limit) and https (Secure cookie)


@app.get('/api/invites')
async def api_invites() -> dict:
	'''List invites (admin).'''

	return {'invites': await accounts.invites(g.user)}


@app.get('/api/invites/check/<token>')
async def api_invite_check(token: str) -> dict:
	'''Say whether an invite link can still be used.'''

	await accounts.invite_check(token)

	return {'ok': True}


@app.post('/api/invites')
async def api_invite_create() -> dict:
	'''Create a single-use invite link (admin).'''

	invite = await accounts.invite_create(g.user)

	return dict(invite, url=f'{notify.BASE_URL}/#/invite/{invite["token"]}')


@app.delete('/api/invites/<int:invite_id>')
async def api_invite_delete(invite_id: int) -> dict:
	'''Revoke an unused invite (admin).'''

	await accounts.invite_delete(g.user, invite_id)

	return {'ok': True}


@app.post('/api/login')
async def api_login() -> Response:
	'''Sign in and set the session cookie.'''

	if not accounts.PASSWORDS:
		raise PermissionError('password sign-in is turned off on this board; use a sign-in button')

	body    = await json_body()
	ip, now = attempt()
	name    = str(body.get('username') or '').strip().lower()

	ACCOUNT_FAILS[name] = [t for t in ACCOUNT_FAILS.get(name, []) if now - t < FAIL_WINDOW]
	paused = len(ACCOUNT_FAILS[name]) >= ACCOUNT_LIMIT

	if paused and not await accounts.device_ok(name, request.cookies.get(DEVICE_COOKIE)): # many addresses guessing one account: pause its password sign-in for everyone but a browser it signed in on before, the same for unknown names so it reveals nothing
		raise PermissionError('too many wrong passwords for this account; password sign-in for it is paused for a few minutes')

	try:
		user_id = await accounts.password_user(body.get('username'), body.get('password'))
	except PermissionError:
		await account_failed(name, now)
		raise # a wrong password keeps its slot
	except Exception:
		forgive(ip, now)
		raise

	forgive(ip, now)

	if not paused: # a trusted browser getting in leaves the pause on for everyone else
		ACCOUNT_FAILS.pop(name, None)

	if ways := await twofactor.methods(user_id):
		return {'two_factor': ways, 'ticket': twofactor.ticket_new(user_id)}

	return await password_signed_in(user_id)


@app.post('/api/login/2fa')
async def api_login_2fa() -> Response:
	'''Finish signing in with an authenticator code, a recovery code or a passkey, and set the session cookie.'''

	body    = await json_body()
	ip, now = attempt()
	rp_id, origin = site()

	try:
		owner = twofactor.ticket_get(body.get('ticket'))['user']
	except PermissionError:
		owner = None

	CODE_FAILS[owner] = [t for t in CODE_FAILS.get(owner, []) if now - t < FAIL_WINDOW]
	if owner and len(CODE_FAILS[owner]) >= ACCOUNT_LIMIT: # someone with the password guessing codes from many addresses
		raise PermissionError('too many wrong codes for this account; sign-in for it is paused for a few minutes')

	try:
		user_id = await twofactor.ticket_finish(body.get('ticket'), body.get('code'), body.get('passkey'), rp_id, origin)
	except PermissionError:
		if owner:
			await code_failed(owner, now)
		raise # a wrong code keeps its slot
	except Exception:
		forgive(ip, now)
		raise

	forgive(ip, now)
	CODE_FAILS.pop(user_id, None)
	return await password_signed_in(user_id)


@app.post('/api/login/passkey')
async def api_login_passkey() -> dict:
	'''Return the browser options for finishing a sign-in with a passkey.'''

	return await twofactor.ticket_passkey((await json_body()).get('ticket'), site()[0])


def attempt() -> tuple:
	'''Take a sign-in slot for the client's address up front, so parallel guesses cannot all slip past the limit; returns (ip, the slot's time).'''

	ip  = request.remote_addr or ''
	now = time.monotonic()

	for old in [key for key, times in FAILS.items() if key != ip and all(now - t >= FAIL_WINDOW for t in times)]:
		del FAILS[old] # addresses whose failures have all expired
	FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < FAIL_WINDOW]
	if len(FAILS[ip]) >= FAIL_LIMIT:
		raise PermissionError('too many failed sign-ins, try again in a few minutes')
	FAILS[ip].append(now)

	return ip, now


async def account_failed(name: str, at: float):
	'''
	Count a wrong password for an account; the one that pauses it pushes a warning to its owner.

	:param name: Username as typed, lowercased
	:param at: When (monotonic)
	'''

	for old in [key for key, times in ACCOUNT_FAILS.items() if key != name and all(at - t >= FAIL_WINDOW for t in times)]:
		del ACCOUNT_FAILS[old]
	ACCOUNT_FAILS.setdefault(name, []).append(at)
	paused = len(ACCOUNT_FAILS[name]) == ACCOUNT_LIMIT

	if paused:
		async with kanban.connect() as db:
			user = (await db.execute(f'SELECT {notify.PUSH_COLS} FROM users WHERE username = ?', (name,))).fetchone()
		if user and user['ntfy_topic']:
			background(account_warn(dict(user), f'{ACCOUNT_LIMIT} wrong passwords for your account in {FAIL_WINDOW // 60} minutes, from any address. Password sign-in is paused for a few minutes; if this was not you, change your password.'))


async def code_failed(user_id: int, at: float):
	'''
	Count a wrong second-factor code for an account; the one that pauses it pushes a warning to its owner, since whoever is guessing already has the password.

	:param user_id: Account id
	:param at: When (monotonic)
	'''

	for old in [key for key, times in CODE_FAILS.items() if key != user_id and all(at - t >= FAIL_WINDOW for t in times)]:
		del CODE_FAILS[old]
	CODE_FAILS.setdefault(user_id, []).append(at)

	if len(CODE_FAILS[user_id]) == ACCOUNT_LIMIT:
		async with kanban.connect() as db:
			user = (await db.execute(f'SELECT {notify.PUSH_COLS} FROM users WHERE id = ?', (user_id,))).fetchone()
		if user and user['ntfy_topic']:
			background(account_warn(dict(user), f'{ACCOUNT_LIMIT} wrong sign-in codes for your account in {FAIL_WINDOW // 60} minutes, after a correct password. Sign-in is paused for a few minutes; someone may have your password, so change it.'))


async def account_warn(user: dict, message: str, title: str = 'kanopy sign-in paused'):
	'''
	Push a sign-in warning to an account's owner; a failed push is only logged.

	:param user: Owner, with the push columns
	:param message: What happened and what to do
	:param title: Push title
	'''

	try:
		await notify.send(user, title, message)
	except Exception as exc:
		logging.warning('sign-in warning push failed: %s', exc)


async def new_account(make):
	'''
	Make an account through make(), allowing MADE_LIMIT per client address per MADE_WINDOW; a failed try gives its slot back.

	:param make: Callable returning the awaitable that creates the account and returns its session token
	'''

	ip  = request.remote_addr or ''
	now = time.monotonic()

	for old in [key for key, times in MADE.items() if key != ip and all(now - t >= MADE_WINDOW for t in times)]:
		del MADE[old]
	MADE[ip] = [t for t in MADE.get(ip, []) if now - t < MADE_WINDOW]
	if len(MADE[ip]) >= MADE_LIMIT:
		raise PermissionError('too many new accounts from this address; try again later')
	MADE[ip].append(now)

	try:
		return await make()
	except Exception:
		MADE[ip].remove(now)
		raise


def forgive(ip: str, at: float):
	'''
	Give back a sign-in slot taken up front, for a sign-in that did not fail on the password.

	:param ip: Client address
	:param at: The slot's time
	'''

	if at in FAILS.get(ip, []):
		FAILS[ip].remove(at)
	if not FAILS.get(ip):
		FAILS.pop(ip, None)


@app.post('/api/logout')
async def api_logout() -> Response:
	'''End the session and clear the cookie.'''

	await accounts.session_delete(request.cookies.get(COOKIE))
	resp = Response('{"ok": true}', mimetype='application/json')
	resp.delete_cookie(COOKIE)

	return resp


@app.get('/api/me')
async def api_me() -> dict:
	'''Return the signed-in user with their unread notification count, whether passwords work on this board, and how this session signed in.'''

	return dict(g.user, unread=(await accounts.notifications(g.user))['unread'], ntfy_token_set=await accounts.ntfy_token_set(g.user['id']), password_set=await accounts.password_set(g.user['id']), passwords=accounts.PASSWORDS, signed_in_with=await accounts.session_method(request.cookies.get(COOKIE)))


@app.put('/api/me/avatar')
async def api_me_avatar() -> dict:
	'''Set the signed-in user's picture from an uploaded image (field "file").'''

	f = (await request.files).get('file')

	if not f:
		raise ValueError('no image uploaded')

	return await accounts.avatar_set(g.user, f.read(), f.mimetype)


@app.delete('/api/me/avatar')
async def api_me_avatar_delete() -> dict:
	'''Remove the signed-in user's picture.'''

	return await accounts.avatar_set(g.user, b'', '')


@app.post('/api/me/test')
async def api_me_test() -> dict:
	'''Send a test push to the signed-in user's own ntfy topic.'''

	async with kanban.connect() as db:
		user = dict((await db.execute(f'SELECT {notify.PUSH_COLS} FROM users WHERE id = ?', (g.user['id'],))).fetchone())

	if not user['ntfy_topic']:
		raise ValueError('set your ntfy topic first')

	try:
		await notify.send(user, 'kanopy test', 'Your notifications are working.')
	except Exception as exc:
		logging.warning('test push for %s failed: %s', g.user['username'], exc)
		if g.user['is_admin']:
			raise ValueError(f'ntfy push failed: {exc}') from None
		raise ValueError('ntfy push failed; check the server address, topic and access token') from None # no connection details, so it cannot be used to probe which ports answer

	return {'ok': True}


@app.patch('/api/me')
async def api_me_update() -> dict:
	'''Update the signed-in user's password, ntfy topic or notification toggles.'''

	user = await accounts.user_update(g.user, await json_body(), None if 'X-Key' in request.headers else request.cookies.get(COOKIE))

	return dict(user, ntfy_token_set=await accounts.ntfy_token_set(user['id']), password_set=await accounts.password_set(user['id']))


@app.get('/api/me/sessions')
async def api_sessions() -> dict:
	'''List the signed-in user's sessions.'''

	return {'sessions': await accounts.sessions(g.user, request.cookies.get(COOKIE))}


@app.delete('/api/me/sessions')
async def api_sessions_end() -> dict:
	'''Sign out every session of the signed-in user but this one.'''

	return {'sessions': await accounts.sessions_end(g.user, request.cookies.get(COOKIE))}


@app.delete('/api/me/sessions/<session>')
async def api_session_end(session: str) -> dict:
	'''Sign out one of the signed-in user's other sessions.'''

	return {'sessions': await accounts.sessions_end(g.user, request.cookies.get(COOKIE), session)}


@app.get('/api/me/2fa')
async def api_2fa() -> dict:
	'''Return the signed-in user's second factors: authenticator on, passkeys, recovery codes left.'''

	return await twofactor.status(g.user)


@app.post('/api/me/2fa/totp')
async def api_2fa_totp() -> dict:
	'''Start setting up an authenticator app; returns its secret and otpauth:// link.'''

	return await twofactor.totp_begin(g.user, (await json_body()).get('password'))


@app.post('/api/me/2fa/totp/confirm')
async def api_2fa_totp_confirm() -> dict:
	'''Turn the authenticator app on with a code from it.'''

	return await twofactor.totp_confirm(g.user, (await json_body()).get('code'))


@app.delete('/api/me/2fa/totp')
async def api_2fa_totp_off() -> dict:
	'''Turn the authenticator app off.'''

	return await twofactor.totp_disable(g.user, (await json_body()).get('password'))


@app.post('/api/me/2fa/recovery')
async def api_2fa_recovery() -> dict:
	'''Replace the recovery codes; the new ones are only shown in this response.'''

	return await twofactor.recovery_regenerate(g.user, (await json_body()).get('password'))


@app.post('/api/me/2fa/passkeys/options')
async def api_2fa_passkey_options() -> dict:
	'''Return the browser options for adding a passkey.'''

	return await twofactor.passkey_options(g.user, (await json_body()).get('password'), site()[0])


@app.post('/api/me/2fa/passkeys')
async def api_2fa_passkey_add() -> dict:
	'''Store a passkey the browser just made.'''

	body = await json_body()

	return await twofactor.passkey_add(g.user, body.get('name'), body.get('credential'), *site())


@app.delete('/api/me/2fa/passkeys/<int:passkey_id>')
async def api_2fa_passkey_remove(passkey_id: int) -> dict:
	'''Remove a passkey.'''

	return await twofactor.passkey_remove(g.user, passkey_id, (await json_body()).get('password'))


@app.get('/api/me/sso')
async def api_me_sso() -> dict:
	'''Return the GitHub and Google sign-ins the signed-in user can link or has linked.'''

	return {'providers': await sso.linked(g.user)}


@app.post('/api/me/sso/<name>')
async def api_me_sso_link(name: str) -> Response:
	'''Start linking a sign-in provider to the signed-in user: needs their current password, or a fresh sign-in on an account without one. Returns the provider URL to send the browser to.'''

	await accounts.reauth(g.user, (await json_body()).get('password'), request.cookies.get(COOKIE))

	if start_limited():
		raise PermissionError('too many sign-ins started from here, try again in a few minutes')

	url, state = await sso.start(name, g.user)

	resp = Response(json.dumps({'url': url}), mimetype='application/json')
	resp.set_cookie(SSO_COOKIE, state, max_age=sso.FLOW_SECONDS, httponly=True, samesite='Lax', secure=request.is_secure, path='/api/sso/')

	return resp


@app.delete('/api/me/sso/<name>')
async def api_me_sso_unlink(name: str) -> dict:
	'''Unlink a GitHub or Google sign-in from the signed-in user.'''

	return {'providers': await sso.unlink(g.user, name)}


@app.get('/api/notifications')
async def api_notifications() -> dict:
	'''Return the signed-in user's inbox.'''

	return await accounts.notifications(g.user)


@app.post('/api/notifications/read')
async def api_notifications_read() -> dict:
	'''Mark notifications read (all when no ids are given).'''

	await accounts.notifications_read(g.user, (await json_body()).get('ids'))

	return await accounts.notifications(g.user)


@app.get('/api/projects/<int:project_id>/shares')
async def api_shares(project_id: int) -> dict:
	'''List who a project is shared with.'''

	return {'shares': await accounts.shares(project_id)}


@app.get('/api/projects/<int:project_id>/people')
async def api_people(project_id: int) -> dict:
	'''List who can see a project, the most recently active first.'''

	return {'people': await accounts.people(project_id)}


@app.post('/api/projects/<int:project_id>/shares')
async def api_share_add(project_id: int) -> dict:
	'''Share a project with a user or team.'''

	body = await json_body()

	return {'shares': await accounts.share_add(project_id, body.get('role', 'viewer'), body.get('username'), body.get('team'))}


@app.delete('/api/shares/<int:share_id>')
async def api_share_remove(share_id: int) -> dict:
	'''Remove a share.'''

	return {'shares': await accounts.share_remove(share_id)}


@app.get('/api/setup')
async def api_setup_needed() -> dict:
	'''Say whether the first admin still has to be created, whether anyone may sign up, whether passwords work, and which sign-in providers are on.'''

	return {'needed': await accounts.setup_needed(), 'signup': (await notify.settings())['signup'], 'passwords': accounts.PASSWORDS, 'sso': [{'provider': name, 'label': sso.PROVIDERS[name]['label']} for name in sso.enabled()]}


@app.post('/api/setup')
async def api_setup() -> Response:
	'''Create the first admin on an empty board and sign in.'''

	body  = await json_body()
	return session_response(await accounts.setup(body.get('username'), body.get('password'), body.get('token')))


@app.post('/api/signup')
async def api_signup() -> Response:
	'''Create an account from an invite link, or without one when signup is open, and sign in.'''

	if not accounts.PASSWORDS:
		raise PermissionError('password signup is turned off on this board; use a sign-up button')

	body = await json_body()

	return session_response(await new_account(lambda: accounts.signup(body.get('token', ''), body.get('username'), body.get('password'))))


@app.get('/api/sso/<name>')
async def api_sso_start(name: str) -> Response:
	'''Send the browser to GitHub, Google or the OpenID Connect provider to sign in or sign up (?invite=token). Linking starts at POST /api/me/sso/<name>.'''

	if start_limited():
		return sso_redirect('error', 'too many sign-ins started from here, try again in a few minutes')

	try:
		url, state = await sso.start(name, None, request.args.get('invite', ''))
	except LookupError as exc:
		return sso_redirect('error', str(exc))

	resp = Response(status=302, headers={'Location': url})
	resp.set_cookie(SSO_COOKIE, state, max_age=sso.FLOW_SECONDS, httponly=True, samesite='Lax', secure=request.is_secure, path='/api/sso/')

	return resp


@app.get('/api/sso/<name>/callback')
async def api_sso_callback(name: str) -> Response:
	'''Where the provider sends the browser back: sign in, link, or go on to pick a username for a new account.'''

	if request.args.get('error'):
		resp = sso_redirect('error', 'the sign-in was cancelled' if request.args['error'] == 'access_denied' else f'the sign-in failed: {request.args["error"]}')
	else:
		try:
			done = await sso.finish(name, request.args.get('state'), request.cookies.get(SSO_COOKIE), request.args.get('code', ''))
		except (LookupError, PermissionError, ValueError) as exc:
			done = {'error': str(exc)}
		if 'user' in done:
			resp = sso_redirect() # two-factor guards password sign-in; a provider does its own
			resp.set_cookie(COOKIE, await accounts.session_create(done['user'], name), max_age=accounts.SESSION_DAYS * 86400, httponly=True, samesite='Lax', secure=request.is_secure)
		elif 'linked' in done:
			resp = sso_redirect('linked', done['linked'])
			async with kanban.connect() as db:
				owner = dict((await db.execute(f'SELECT {notify.PUSH_COLS} FROM users WHERE id = ?', (done['owner'],))).fetchone())
			if owner['ntfy_topic']:
				background(account_warn(owner, f'{done["linked"]} account {done["account"]} was linked to your kanopy account and can now sign in to it. If this was not you, unlink it in Settings and change your password.', 'kanopy sign-in linked'))
		elif 'signup' in done:
			resp = sso_redirect('signup', done['signup'], name=done['name'], username=done['username'])
			resp.set_cookie(SIGNUP_COOKIE, done['signup'], max_age=sso.FLOW_SECONDS, httponly=True, samesite='Lax', secure=request.is_secure, path='/api/sso/')
		else:
			resp = sso_redirect('error', done['error'])

	resp.delete_cookie(SSO_COOKIE, path='/api/sso/')

	return resp


@app.post('/api/sso/signup')
async def api_sso_signup() -> Response:
	'''Create the account a provider sign-in is waiting on, with the username picked, and sign in.'''

	body   = await json_body()
	ticket = str(body.get('ticket') or '')

	if not secrets.compare_digest(ticket, request.cookies.get(SIGNUP_COOKIE, '')): # a ticket sent from another browser could plant someone else's provider account on the new one
		raise PermissionError('finish the sign-up in the browser that signed in, or start again')

	resp = session_response(await new_account(lambda: sso.signup(ticket, body.get('username'))))
	resp.delete_cookie(SIGNUP_COOKIE, path='/api/sso/')

	return resp


def start_limited() -> bool:
	'''Count a GitHub, Google or OIDC sign-in started from the client address; True when it has started too many lately.'''

	ip, now = request.remote_addr or '', time.monotonic()
	for old in [key for key, times in STARTS.items() if key != ip and all(now - t >= START_WINDOW for t in times)]:
		del STARTS[old]
	STARTS[ip] = [t for t in STARTS.get(ip, []) if now - t < START_WINDOW]
	if len(STARTS[ip]) >= START_LIMIT:
		return True
	STARTS[ip].append(now)

	return False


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
async def api_teams() -> dict:
	'''List the signed-in user's teams.'''

	return {'teams': await accounts.teams(g.user)}


@app.post('/api/teams')
async def api_team_create() -> dict:
	'''Create a team.'''

	return {'teams': await accounts.team_create(g.user, (await json_body()).get('name'))}


@app.delete('/api/teams/<int:team_id>')
async def api_team_delete(team_id: int) -> dict:
	'''Delete a team.'''

	return {'teams': await accounts.team_delete(g.user, team_id)}


@app.post('/api/teams/<int:team_id>/members')
async def api_team_member_add(team_id: int) -> dict:
	'''Add a member by username.'''

	return {'teams': await accounts.team_member_add(g.user, team_id, (await json_body()).get('username'))}


@app.delete('/api/teams/<int:team_id>/members/<int:user_id>')
async def api_team_member_remove(team_id: int, user_id: int) -> dict:
	'''Remove a member, or leave.'''

	return {'teams': await accounts.team_member_remove(g.user, team_id, user_id)}


@app.patch('/api/teams/<int:team_id>/members/<int:user_id>')
async def api_team_member_role(team_id: int, user_id: int) -> dict:
	'''Promote or demote a team owner.'''

	return {'teams': await accounts.team_member_role(g.user, team_id, user_id, (await json_body()).get('owner'))}


@app.put('/api/teams/<int:team_id>/webhook')
async def api_team_webhook(team_id: int) -> dict:
	'''Set or clear the team's webhook URL and its message format.'''

	body = await json_body()

	return {'teams': await accounts.team_webhook(g.user, team_id, body.get('url'), body.get('format') or '')}


@app.post('/api/teams/<int:team_id>/webhook/test')
async def api_team_webhook_test(team_id: int) -> dict:
	'''Send a sample message to the team's webhook now and report whether it arrived.'''

	async with kanban.connect() as db:
		await accounts.team_owner(db, g.user, team_id)
		url = (await db.execute('SELECT webhook FROM teams WHERE id = ?', (team_id,))).fetchone()['webhook']

	if not url:
		raise ValueError('set a webhook first')

	sample = {'event': 'created', 'actor': g.user['username'], 'agent': None, 'task': {'id': 0, 'title': 'Test message from kanopy', 'project': 'kanopy', 'status': 'todo', 'priority': 0, 'due': None, 'assignees': [], 'labels': [], 'url': f'{notify.BASE_URL}/'}, 'changes': [], 'comment': ''}

	try:
		await notify.webhook_send(url, sample)
	except Exception as exc:
		await notify.webhook_status(url, str(exc)[:200] or type(exc).__name__)
		raise ValueError(f'the test failed: {exc}') from None

	await notify.webhook_status(url, '')

	return {'ok': True}


@app.get('/api/tokens')
async def api_tokens() -> dict:
	'''List the signed-in user's API tokens.'''

	return {'tokens': await accounts.tokens(g.user)}


@app.post('/api/tokens')
async def api_token_create() -> dict:
	'''Create an API token; the secret is only shown in this response.'''

	body = await json_body()

	return await accounts.token_create(g.user, body.get('name'), body.get('role') or 'owner', body.get('projects'), body.get('days'))


@app.delete('/api/tokens/<int:token_id>')
async def api_token_delete(token_id: int) -> dict:
	'''Revoke an API token.'''

	await accounts.token_delete(g.user, token_id)

	return {'ok': True}


@app.get('/api/users')
async def api_users() -> dict:
	'''List the users the signed-in user may see (for assigning, sharing and mentions): everyone for an admin, else people they work with.'''

	return {'users': await accounts.users_visible(g.user)}


@app.get('/api/users/<username>/profile')
async def api_user_profile(username: str) -> dict:
	'''Return someone's profile (themselves, people they share a project or team with, or anyone for an admin): status, location, social accounts, PGP key, and the projects, teams, open tasks and recent changes the two share.'''

	return await accounts.profile(g.user, username)


@app.get('/api/users/<int:user_id>/avatar')
async def api_user_avatar(user_id: int) -> Response:
	'''Return the picture of a user the signed-in one may see (themselves, people they share a project or team with, or anyone for an admin).'''

	if user_id != g.user['id'] and not g.user['is_admin'] and user_id not in {u['id'] for u in await accounts.users_visible(g.user)}:
		raise LookupError('no such user')

	data, mime = await accounts.avatar_get(user_id)

	return Response(data, mimetype=mime, headers={'Cache-Control': 'private, max-age=86400', 'X-Content-Type-Options': 'nosniff'})


@app.get('/api/users/<int:user_id>/footprint')
async def api_user_footprint(user_id: int) -> dict:
	'''What deleting a user would remove (admin).'''

	return await accounts.user_footprint(g.user, user_id)


@app.delete('/api/users/<int:user_id>')
async def api_user_delete(user_id: int) -> dict:
	'''Delete a user and their projects (admin); keep_labels keeps their labels as yours.'''

	await accounts.user_delete(g.user, user_id, keep_labels=(await json_body()).get('keep_labels', True) is not False)

	return {'users': await accounts.users()}


@app.delete('/api/users/<int:user_id>/2fa')
async def api_user_2fa_reset(user_id: int) -> dict:
	'''Turn off a locked-out user's second factors (admin).'''

	await twofactor.reset(g.user, user_id)

	return {'ok': True}


@app.post('/api/users/<int:user_id>/password')
async def api_user_reset(user_id: int) -> dict:
	'''Set a user's password (admin).'''

	await accounts.user_reset(g.user, user_id, (await json_body()).get('password', ''))

	return {'ok': True}


@app.post('/api/tasks/<int:task_id>/attachments')
async def api_attachment_add(task_id: int) -> dict:
	'''Attach one or more uploaded files to a task.'''

	files = (await request.files).getlist('file')

	if not files:
		raise ValueError('no file uploaded')

	for f in files:
		await kanban.attachment_add(task_id, f.filename, f.mimetype, f.read())

	return await kanban.task(task_id)


@app.delete('/api/attachments/<int:attachment_id>')
async def api_attachment_delete(attachment_id: int) -> dict:
	'''Delete an attachment.'''

	return await kanban.attachment_delete(attachment_id)


@app.get('/api/attachments/<int:attachment_id>')
async def api_attachment_get(attachment_id: int) -> Response:
	'''Return an attachment's contents.'''

	row = await kanban.attachment_get(attachment_id)

	return Response(row['data'], mimetype=row['mime'], headers={'Content-Disposition': f"attachment; filename*=UTF-8''{urllib.parse.quote(row['name'])}", 'X-Content-Type-Options': 'nosniff'})


@app.post('/api/tasks/bulk')
async def api_bulk() -> dict:
	'''Apply one change to many tasks.'''

	body    = await json_body()
	ids     = [int(i) for i in body.get('ids', [])]
	watch   = await notify.webhook_tasks(ids) # only tasks a team webhook will hear about need before/after copies
	before  = {task_id: await kanban.task(task_id) for task_id in watch}
	changed = await kanban.bulk(ids, body)

	await notify.webhook_bulk('deleted' if body.get('delete') else 'updated', before, {} if body.get('delete') else {task_id: await kanban.task(task_id) for task_id in watch})

	return {'changed': changed}


@app.post('/api/tasks/<int:task_id>/comments')
async def api_comment(task_id: int) -> dict:
	'''Add a comment to a task from the web UI.'''

	body = (await json_body()).get('body', '')
	task = await kanban.comment_add(task_id, g.user['username'], body)
	await notify.task_event(task, task, body)

	return task


@app.get('/api/context')
async def api_context() -> Response:
	'''Plain-text briefing for an agent session: the project mapped to ?cwd= and its open tasks, empty when none matches. With ?commit=message, the after-commit note instead (?first=1 on the session's first commit, ?format=claude wraps it for a Claude Code hook).'''

	if 'commit' not in request.args:
		return Response(await mcp_server.context(request.args.get('cwd', '')), mimetype='text/plain')

	text = await mcp_server.commit_context(request.args.get('cwd', ''), request.args['commit'][:10_000], request.args.get('first') == '1')

	if request.args.get('format') == 'claude' and text:
		return Response(json.dumps({'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': text}}), mimetype='application/json')

	return Response(text, mimetype='text/plain')


@app.post('/api/labels')
async def api_label_create() -> dict:
	'''Create a personal label, or a global one when the body has global (admin only).'''

	body = await json_body()
	await kanban.label_create(body.get('name', ''), body.get('color'), bool(body.get('global')))

	return {'ok': True}


@app.delete('/api/labels')
async def api_label_delete() -> dict:
	'''Delete a label everywhere.'''

	await kanban.label_delete(request.args.get('name', ''))

	return {'ok': True}


@app.patch('/api/labels')
async def api_label_update() -> dict:
	'''Rename (merging into an existing label) and/or recolor a label.'''

	body = await json_body()
	await kanban.label_update(body.get('name', ''), body.get('new_name'), body.get('color'))

	return {'ok': True}


@app.get('/api/labels')
async def api_labels() -> dict:
	'''Return the global labels and the user's own, with usage counts.'''

	return {'labels': await kanban.labels()}


@app.post('/api/tasks/<int:task_id>/links')
async def api_link_add(task_id: int) -> dict:
	'''Link a task to another task.'''

	body = await json_body()

	return await kanban.link_add(task_id, body.get('kind'), int(body.get('other') or 0))


@app.delete('/api/tasks/<int:task_id>/links')
async def api_link_remove(task_id: int) -> dict:
	'''Remove a link between two tasks.'''

	return await kanban.link_remove(task_id, request.args.get('kind'), int(request.args.get('other') or 0))


@app.get('/api/projects/<int:project_id>/activity')
async def api_project_activity(project_id: int) -> dict:
	'''Return task history across a project and its sub-projects, newest first, a page at a time.'''

	return {'events': await kanban.activity(project_id, request.args.get('before', 0, type=int))}


@app.post('/api/projects')
async def api_project_create() -> dict:
	'''Create a project by path.'''

	body = await json_body()

	return await kanban.project_save(body.get('path'), description=body.get('description'), folder=body.get('folder'))


@app.delete('/api/projects/<int:project_id>')
async def api_project_delete(project_id: int) -> dict:
	'''Delete an empty project.'''

	await kanban.project_delete(project_id)

	return {'ok': True}


@app.post('/api/projects/order')
async def api_project_order() -> dict:
	'''Set the parent and order of a group of sibling projects.'''

	body = await json_body()
	await kanban.project_order(body.get('parent_id'), [int(i) for i in body.get('ids', [])])

	return {'ok': True}


@app.patch('/api/projects/<int:project_id>')
async def api_project_update(project_id: int) -> dict:
	'''Rename/move, describe, archive or color a project.'''

	body = await json_body()

	return await kanban.project_save(body.get('path'), project_id, body.get('description'), body.get('archived'), body.get('color'), body.get('folder'))


@app.get('/api/projects')
async def api_projects() -> dict:
	'''Return every project with paths and open counts.'''

	return {'projects': await kanban.projects()}


@app.post('/api/reorder')
async def api_reorder() -> dict:
	'''Set the status and order of the tasks in one column.'''

	body = await json_body()
	await kanban.reorder(body.get('status'), [int(i) for i in body.get('ids', [])])

	return {'ok': True}


@app.get('/api/repeats')
async def api_repeats() -> dict:
	'''Return future dates of repeating tasks between from and to (YYYY-MM-DD), for the calendar.'''

	return {'dates': await kanban.repeat_dates(request.args.get('from', ''), request.args.get('to', ''))}


@app.get('/api/search')
async def api_search() -> dict:
	'''Search task titles, descriptions and comments.'''

	args     = request.args
	statuses = [v for v in args.get('status', '').split(',') if v]
	fields   = [v for v in args.get('fields', '').split(',') if v]

	results, total = await kanban.search(args.get('q', ''), args.get('project', type=int), statuses, args.get('label') or None, args.get('priority', 0, type=int), args.get('due', ''), fields, args.get('sort', 'updated'), args.get('assignee') or None, limit=300)

	return {'results': results, 'total': total}


@app.get('/api/revision')
async def api_revision() -> dict:
	'''Return the board's change counter; open pages reload when it moves.'''

	return {'revision': await revision()}


@app.get('/api/events')
async def api_events() -> Response:
	'''Stream the board's change counter as server-sent events: the current one at once, then each new one as it happens, so open pages reload without polling.'''

	if not WATCH['task'] or WATCH['task'].done():
		WATCH.update(revision=None, wake=asyncio.Event(), task=asyncio.get_running_loop().create_task(revision_watch()))

	async def stream():
		last = await revision()
		yield f'data: {last}\n\n'.encode()
		while not WATCH['closing']: # ends at shutdown, since an open stream would hold the server up; the page reconnects by itself
			if WATCH['revision'] is not None and WATCH['revision'] != last: # checked before every wait, so a change made while the last message was sending is not missed
				last = WATCH['revision']
				yield f'data: {last}\n\n'.encode()
				continue
			try:
				await asyncio.wait_for(WATCH['wake'].wait(), KEEPALIVE)
			except TimeoutError:
				yield b': keepalive\n\n'

	resp         = Response(stream(), mimetype='text/event-stream', headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'}) # no-buffer header for nginx
	resp.timeout = None # streams stay open until the page closes them

	return resp


@app.get('/api/version')
async def api_version() -> dict:
	'''Return the running version and the newest GitHub release, for the admin's update notice.'''

	accounts.need_admin(g.user)
	latest = await latest_release()

	return {'current': __version__, 'latest': latest, 'outdated': bool(latest) and version_key(latest) > version_key(__version__), 'check': UPDATE_CHECK}


@app.get('/api/settings')
async def api_settings() -> dict:
	'''Return the board's notification times, default timezone and auto-archive setting.'''

	accounts.need_admin(g.user)

	return await notify.settings()


@app.put('/api/settings')
async def api_settings_save() -> dict:
	'''Save the board's notification times, default timezone and auto-archive setting.'''

	accounts.need_admin(g.user)
	await notify.save(await json_body())
	await housekeep()

	return await api_settings()


@app.get('/api/tasks/<int:task_id>')
async def api_task(task_id: int) -> dict:
	'''Return a full task.'''

	return await kanban.task(task_id)


@app.post('/api/tasks')
async def api_task_create() -> dict:
	'''Create a task.'''

	task = await kanban.task_create(await json_body())
	await notify.task_event(None, task)

	return task


@app.delete('/api/tasks/<int:task_id>')
async def api_task_delete(task_id: int) -> dict:
	'''Move a task to the trash.'''

	task = await kanban.task(task_id)
	await kanban.task_delete(task_id)
	await notify.webhook('deleted', None, task)

	return {'ok': True}


@app.patch('/api/tasks/<int:task_id>')
async def api_task_update(task_id: int) -> dict:
	'''Update task fields.'''

	before = await kanban.task(task_id)
	body   = await json_body()
	was    = body.pop('description_was', None) # the text the web editor started from

	if was is not None and 'description' in body and was != before['description']:
		return {'error': 'the description changed while you were editing it', 'description': before['description']}, 409

	after = await kanban.task_update(task_id, body)
	await notify.task_event(before, after)

	return after


@app.get('/api/tasks')
async def api_tasks() -> dict:
	'''Return task cards for all projects or one project subtree; done_limit keeps only that many finished tasks, newest first, and reports how many there are; brief=1 returns slim rows.'''

	project = request.args.get('project', type=int)
	limit   = request.args.get('done_limit', type=int)

	if request.args.get('brief'): # id, title, project and status only, for the link box
		return {'tasks': await kanban.tasks(project, brief=True)}

	if limit is None:
		return {'tasks': await kanban.tasks(project)}

	return {'tasks': await kanban.tasks(project, done_limit=limit), 'done_total': await kanban.done_count(project)}


@app.get('/api/trash')
async def api_trash() -> dict:
	'''Return the deleted tasks the user can restore.'''

	return {'trash': await kanban.trash_list(), 'days': kanban.TRASH_DAYS}


@app.post('/api/trash/<int:trash_id>/restore')
async def api_trash_restore(trash_id: int) -> dict:
	'''Restore a deleted task.'''

	return await kanban.trash_restore(trash_id)


@app.before_request
async def auth():
	'''Identify the user from an API token (X-Key header) or the session cookie; the MCP endpoint takes tokens only. Everything under /api except OPEN needs a user.'''

	g.user = None
	path   = request.path
	limit  = BODY_BIG.get(request.url_rule.rule if request.url_rule else '', BODY_MAX)

	if (request.content_length or 0) > limit:
		return {'error': f'request is over {limit // 1024 // 1024} MB'}, 413
	request.body._max_content_length = limit # caps chunked bodies too; Quart has no public per-route limit

	if not (path.startswith('/api/') or path == '/mcp'):
		return

	if path.startswith('/api/') and request.method not in ('GET', 'HEAD', 'OPTIONS') and not request.headers.get('X-Key'): # cookie-signed writes only
		origin = request.headers.get('Origin')
		if (origin and origin not in (request.host_url.rstrip('/'), URL)) or request.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site'):
			return {'error': 'cross-site request refused'}, 403
		if (request.content_length or 'Transfer-Encoding' in request.headers) and request.mimetype not in ('application/json', 'multipart/form-data'):
			return {'error': 'requests must send JSON'}, 415

	if 'X-Key' in request.headers or path == '/mcp':
		g.user = await accounts.user_by_token(request.headers.get('X-Key', '')) # a sent key is the only credential, so a bad one never falls back to the cookie
	else:
		g.user = await accounts.user_by_session(request.cookies.get(COOKIE), request.headers.get('User-Agent', ''))

	body = await request.get_json(silent=True) if path == '/mcp' and 'X-Key' not in request.headers else None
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
async def count_change(resp: Response) -> Response:
	'''Bump the revision after any successful write, and tell every API response the current one (writes also send the one before).'''

	path = request.path

	if path.startswith('/api/') or path == '/mcp':
		write = request.method not in ('GET', 'HEAD', 'OPTIONS') and resp.status_code < 400 and not path.startswith(('/api/login', '/api/logout', '/api/notifications/read'))
		if path == '/mcp':
			write = resp.status_code < 400 and g.get('mcp_write', False) # set by the endpoint: a tool call that succeeded and can change something
		resp.headers['X-Revision'] = str(await kanban.revision_bump() if write else await revision())
		if write:
			changed(int(resp.headers['X-Revision']))
		if write:
			resp.headers['X-Revision-Was'] = str(int(resp.headers['X-Revision']) - 1) # the page only skips a reload when this write was the sole change since its last load

	return resp


@app.teardown_request
async def auth_end(exc: Exception = None):
	'''Forget the signed-in user and agent once the request is done.'''

	kanban.ACTOR.set(None)
	kanban.AGENT.set(None)
	kanban.SESSION.set(None)


async def housekeep():
	'''Write the daily database backup, archive tasks done longer than the archive_days setting and empty old trash; each step runs even when another fails (a full disk stopping the backup still lets old trash go).'''

	async def archive():
		days = int((await notify.settings())['archive_days'])
		if days and await kanban.archive_done(days):
			await kanban.revision_bump()

	for step in (kanban.backup, kanban.trash_purge, notify.sent_purge, archive):
		try:
			await step()
		except Exception as exc:
			logging.warning('housekeeping %s failed: %s', step.__name__, exc)


async def housekeep_loop():
	'''Run housekeep() every hour forever; meant for a background task.'''

	while True:
		await housekeep()
		await asyncio.sleep(3600)


async def latest_release() -> str:
	'''Return the newest release tag on GitHub, asked at most every 12 hours (every hour after a failure), or None.'''

	if not UPDATE_CHECK:
		return None

	now = time.monotonic()

	if now - LATEST['at'] < (43200 if LATEST['tag'] else 3600):
		return LATEST['tag']

	LATEST['at'] = now

	try:
		LATEST['tag'] = (await release_tag()) or None
	except Exception as exc:
		logging.warning('update check failed: %s', exc)

	return LATEST['tag']


async def release_tag() -> str:
	'''Ask GitHub for the newest release and return its tag.'''

	async with notify.session().get(RELEASES, headers={'Accept': 'application/vnd.github+json'}, timeout=aiohttp.ClientTimeout(total=5)) as resp:
		resp.raise_for_status()
		return (await resp.json(content_type=None)).get('tag_name')


def version_key(tag: str) -> tuple:
	'''Turn v1.1.10 or 1.1.10 into (1, 1, 10) so versions compare as numbers.'''

	return tuple(int(part) for part in re.findall(r'\d+', tag)[:3])


async def json_body() -> dict:
	'''Return the request's JSON object, or {} when there is no body; anything but an object is a 400.'''

	body = (await request.get_json(force=True) or {}) if await request.get_data() else {}

	if not isinstance(body, dict):
		raise ValueError('send a JSON object')

	return body


@app.errorhandler(LookupError)
@app.errorhandler(PermissionError)
@app.errorhandler(ValueError)
@app.errorhandler(TypeError)
@app.errorhandler(AttributeError)
async def error(exc: Exception) -> tuple:
	'''Return lookup errors as 404, permission errors as 403, unique-rule clashes as 409 and validation errors (bad values or types, like a number where text belongs) as 400.'''

	return {'error': str(exc)}, 404 if isinstance(exc, LookupError) else 403 if isinstance(exc, PermissionError) else 409 if isinstance(exc, database.Duplicate) else 400


@app.errorhandler(HTTPException)
async def http_error(exc: HTTPException) -> Response:
	'''Answer unknown addresses, wrong methods and the like as JSON for the API and MCP, and as a themed page for browsers.'''

	return error_page(exc.code or 500, (exc.name or 'error').lower()) # 'not found', 'method not allowed'


@app.errorhandler(Exception)
async def crash(exc: Exception) -> Response:
	'''Log an unexpected error with its traceback and answer 500, as JSON for the API and MCP and as a page for browsers, never with internals.'''

	logging.exception('unhandled error on %s %s', request.method, request.path)

	return error_page(500, 'internal error')


def error_page(code: int, detail: str) -> Response:
	'''
	Build an error reply: {"error": detail} under /api/ and /mcp, else static/error.html with the visitor's theme.

	:param code: HTTP status
	:param detail: Short reason for API clients
	'''

	global ERROR_PAGE

	if request.path.startswith('/api/') or request.path == '/mcp':
		return Response(json.dumps({'error': detail}), status=code, mimetype='application/json')

	ERROR_PAGE  = ERROR_PAGE or (STATIC / 'error.html').read_text()
	title, text = ERRORS.get(code, ERRORS[500] if code >= 500 else ERRORS[400])
	theme       = request.cookies.get('kb_theme', '')
	page        = ERROR_PAGE.replace('{{THEME}}', theme if re.fullmatch(r'[a-z]{1,20}', theme) else '').replace('{{CODE}}', str(code)).replace('{{TITLE}}', html.escape(title)).replace('{{TEXT}}', html.escape(text))

	return Response(page, status=code, mimetype='text/html', headers={'Cache-Control': 'no-store', 'Content-Security-Policy': "default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"})


@app.get('/api/export')
async def api_export() -> Response:
	'''Download a project (?project=id) and everything under it, or everything you can see, as JSON.'''

	project = request.args.get('project', type=int)
	data    = dict(kanopy=__version__, exported=kanban.now(), **await kanban.export(project))
	name    = 'kanopy-' + (re.sub(r'[^a-z0-9]+', '-', data['projects'][0]['path'].lower()).strip('-') if project and data['projects'] else 'export') + '.json'

	return Response(json.dumps(data, indent='\t', ensure_ascii=False), mimetype='application/json', headers={'Content-Disposition': f'attachment; filename="{name}"'})


@app.get('/api/export/stats')
async def api_export_stats() -> dict:
	'''Count what the full export holds and how big its file is, for the Data tab.'''

	data = dict(kanopy=__version__, exported=kanban.now(), **await kanban.export())

	return dict(await kanban.export_stats(), bytes=len(json.dumps(data, indent='\t', ensure_ascii=False).encode()))


@app.get('/health')
async def health() -> tuple:
	'''Answer ok when the database responds, for Docker and uptime monitors; no sign-in needed.'''

	try:
		async with kanban.connect() as db:
			(await db.execute('SELECT 1')).fetchone()
	except Exception as exc:
		return f'database unreachable: {type(exc).__name__}', 503, {'Content-Type': 'text/plain'}

	return 'ok', 200, {'Content-Type': 'text/plain'}


@app.after_request
async def compress(resp: Response) -> Response:
	'''Gzip JSON replies to GETs over 1 KB when the browser accepts it, so each live reload sends about a fourteenth of the bytes. Only GETs, so the one-time secrets writes return are never compressed next to attacker-chosen text.'''

	if request.method != 'GET' or resp.status_code != 200 or resp.mimetype != 'application/json' or 'Content-Encoding' in resp.headers or 'gzip' not in request.headers.get('Accept-Encoding', ''):
		return resp

	data = await resp.get_data()

	if len(data) > 1024:
		resp.set_data(gzip.compress(data, 1))
		resp.headers['Content-Encoding'] = 'gzip'
		resp.vary.add('Accept-Encoding')

	return resp


@app.after_request
async def security_headers(resp: Response) -> Response:
	'''No embedding in other sites, no MIME sniffing, and no full URLs leaked to other sites in Referer.'''

	resp.headers.setdefault('X-Frame-Options', 'DENY')
	resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
	resp.headers.setdefault('Referrer-Policy', 'same-origin')

	return resp


@app.get('/')
async def index():
	'''Serve the single page app, with a Content-Security-Policy that runs only its own scripts and the one inline theme script, by hash.'''

	global INDEX

	if not INDEX:
		page   = (STATIC / 'index.html').read_text().replace('{{BASE}}', notify.BASE_URL)
		inline = [base64.b64encode(hashlib.sha256(code.encode()).digest()).decode() for code in re.findall(r'<script>(.*?)</script>', page, re.S)]
		INDEX  = (page, f"default-src 'self'; script-src 'self' {' '.join(f"'sha256-{h}'" for h in inline)}; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")

	return Response(INDEX[0], mimetype='text/html', headers={'Content-Security-Policy': INDEX[1]})


@app.post('/mcp')
async def mcp() -> tuple:
	'''MCP endpoint (streamable HTTP, JSON responses, stateless). The X-Agent header tags comments.'''

	msg     = await request.get_json(force=True)
	if not isinstance(msg, dict): # batches and other shapes are not supported
		return {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'send one JSON-RPC request object'}}, 400
	session = secrets.token_hex(3) if msg.get('method') == 'initialize' else re.sub(r'[^a-zA-Z0-9]', '', request.headers.get('Mcp-Session-Id', ''))[:16] # clients send back the id they were given, so each session can claim tasks as itself
	agent   = re.sub(r'[^a-z0-9_-]', '', request.headers.get('X-Agent', 'agent').lower())[:32] or 'agent'
	kanban.AGENT.set(agent)
	kanban.SESSION.set(session or None)
	if g.user:
		agent = f'{agent} ({g.user["username"]})'
		reply = await mcp_server.handle(msg, agent, bool(g.user.get('read_only')))
	else: # only mcp_server.OPEN_METHODS get here without a token
		reply = await mcp_server.handle(msg, agent, anonymous=True)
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


async def password_signed_in(user_id: int) -> Response:
	'''
	Open a session after a password sign-in, and mark this browser as a trusted device for the account.

	:param user_id: User id
	'''

	resp = session_response(await accounts.session_create(user_id))
	resp.set_cookie(DEVICE_COOKIE, await accounts.device_cookie(user_id), max_age=365 * 86400, httponly=True, samesite='Lax', secure=request.is_secure, path='/api/login')

	return resp


def session_response(token: str) -> Response:
	'''
	Return {ok: true} with the session cookie set.

	:param token: Raw session token
	'''

	resp = Response('{"ok": true}', mimetype='application/json')
	resp.set_cookie(COOKIE, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True, samesite='Lax', secure=request.is_secure)

	return resp


@app.get('/<path:name>')
async def static_file(name: str):
	'''Serve a static asset.'''

	return await send_from_directory(STATIC, name)



async def revision() -> int:
	'''Return the board's change counter: as last read by the watcher while one runs (saving a database read per request), else from the database.'''

	if WATCH['task'] and not WATCH['task'].done() and WATCH['revision'] is not None:
		return WATCH['revision']

	return await kanban.revision()


async def revision_watch():
	'''Read the change counter every WATCH_EVERY seconds forever and wake the open event streams when it moves; one reader serves every open page, and it sees writes made by other processes too.'''

	while True:
		try:
			changed(await kanban.revision())
		except Exception as exc:
			logging.warning('revision watch failed: %s', exc)
		await asyncio.sleep(WATCH_EVERY)


def changed(rev: int):
	'''
	Record the newest change counter and wake every open event stream if it moved.

	:param rev: Change counter
	'''

	if WATCH['revision'] is not None and rev <= WATCH['revision']:
		return

	WATCH['revision'] = rev

	if WATCH['wake']:
		wake, WATCH['wake'] = WATCH['wake'], asyncio.Event()
		wake.set()


def background(job):
	'''
	Run a coroutine as a task nobody waits on, holding it until it finishes.

	:param job: Coroutine
	'''

	task = asyncio.get_running_loop().create_task(job)
	BACKGROUND.add(task)
	task.add_done_callback(BACKGROUND.discard)


async def main():
	'''Create the database, start the notification and housekeeping loops, and serve until SIGINT or SIGTERM, letting open requests finish.'''

	await kanban.init()

	if await accounts.setup_needed():
		print(f'kanopy has no admin yet; create one at {notify.BASE_URL}/#/setup/{accounts.SETUP_KEY}', flush=True)

	background(notify.loop())
	background(housekeep_loop())

	config           = hypercorn.config.Config()
	config.bind      = [f'[{HOST}]:{PORT}' if ':' in HOST else f'{HOST}:{PORT}']
	config.accesslog = None

	stop = asyncio.Event()

	def stopping():
		'''Begin shutting down: end the open event streams, which would otherwise keep their connections open and hold the shutdown up, and let other requests finish.'''

		WATCH['closing'] = True
		if WATCH['wake']:
			WATCH['wake'].set()
		stop.set()

	for sig in (signal.SIGINT, signal.SIGTERM):
		asyncio.get_running_loop().add_signal_handler(sig, stopping)

	await hypercorn.asyncio.serve(app, config, shutdown_trigger=stop.wait)

	loops = [task for task in (*BACKGROUND, WATCH['task']) if task] # the push, housekeeping and revision loops, stopped before what they use is closed
	for task in loops:
		task.cancel()
	await asyncio.gather(*loops, return_exceptions=True)
	await notify.webhook_drain(5) # within docker stop's 10 seconds
	await database.pools_close()
	await notify.session_close()



if __name__ == '__main__':
	asyncio.run(main())
