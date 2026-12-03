#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/sso.py

'''
Optional sign-in with GitHub (OAuth), Google or any OpenID Connect provider such as Gitea, each on only when its client id and secret are set.
All use the authorization code flow with state and PKCE. A provider account is matched by its stable user id, never by email.
'''

import base64
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse

from . import accounts
from . import kanban
from . import notify


FLOW_SECONDS = 600 # a sign-in at the provider, or picking a username after it, must finish within this
FLOW_MAX     = 10_000 # pending sign-ins kept at once; past it the oldest is dropped, so a flood of starts cannot grow memory
FLOWS        = {}  # digest of state -> {'provider', 'verifier', 'user', 'invite', 'expires'}
SIGNUPS      = {}  # digest of signup ticket -> {'provider', 'subject', 'name', 'invite', 'expires'}
PROVIDERS    = {
	'github': {
		'label'    : 'GitHub',
		'id'       : os.environ.get('KANOPY_GITHUB_ID', ''),
		'secret'   : os.environ.get('KANOPY_GITHUB_SECRET', ''),
		'authorize': 'https://github.com/login/oauth/authorize',
		'token'    : 'https://github.com/login/oauth/access_token',
		'scope'    : ''
	},
	'google': {
		'label'    : 'Google',
		'id'       : os.environ.get('KANOPY_GOOGLE_ID', ''),
		'secret'   : os.environ.get('KANOPY_GOOGLE_SECRET', ''),
		'authorize': 'https://accounts.google.com/o/oauth2/v2/auth',
		'token'    : 'https://oauth2.googleapis.com/token',
		'scope'    : 'openid email'
	},
	'oidc': {
		'label'    : os.environ.get('KANOPY_OIDC_LABEL', '') or 'OpenID Connect',
		'id'       : os.environ.get('KANOPY_OIDC_ID', ''),
		'secret'   : os.environ.get('KANOPY_OIDC_SECRET', ''),
		'issuer'   : os.environ.get('KANOPY_OIDC_ISSUER', '').rstrip('/'),
		'authorize': '', # authorize and token come from the issuer's discovery document on first use
		'token'    : '',
		'scope'    : 'openid profile'
	}
}


def enabled() -> list:
	'''Return the providers with a client id and secret set.'''

	return [name for name, p in PROVIDERS.items() if p['id'] and p['secret'] and (name != 'oidc' or p['issuer'])]


async def provider(name: str) -> dict:
	'''
	Return a configured provider or raise LookupError.

	:param name: github, google or oidc
	'''

	if name not in enabled():
		raise LookupError('that sign-in provider is not set up on this board')

	p = PROVIDERS[name]

	if name == 'oidc' and not p['token']:
		try:
			found = await call(p['issuer'] + '/.well-known/openid-configuration')
			p.update(authorize=found['authorization_endpoint'], token=found['token_endpoint'], found_issuer=found['issuer'])
		except Exception as exc:
			raise LookupError(f'{p["label"]} sign-in is not reachable: {exc}') from None

	return p


def callback_url(name: str) -> str:
	'''
	Return the address the provider sends the browser back to; register this with the provider.

	:param name: Provider name
	'''

	return f'{notify.BASE_URL}/api/sso/{name}/callback'


def prune(store: dict):
	'''
	Drop expired entries.

	:param store: FLOWS or SIGNUPS
	'''

	now = time.monotonic()

	while store and next(iter(store.values()))['expires'] < now: # every entry lives the same time, so the oldest come first
		del store[next(iter(store))]


async def start(name: str, user: dict = None, invite: str = '') -> tuple:
	'''
	Begin a sign-in, signup or link; returns (provider URL to send the browser to, state to keep in a cookie).

	:param name: Provider name
	:param user: Signed-in user linking this provider to their account, else None
	:param invite: Raw invite token when signing up from an invite link
	'''

	p         = await provider(name)
	state     = secrets.token_urlsafe(32)
	verifier  = secrets.token_urlsafe(48)
	challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()

	prune(FLOWS)
	while len(FLOWS) >= FLOW_MAX:
		del FLOWS[next(iter(FLOWS))]
	FLOWS[accounts.digest(state)] = {'provider': name, 'verifier': verifier, 'user': user['id'] if user else None, 'invite': (invite or '')[:64], 'expires': time.monotonic() + FLOW_SECONDS} # invite tokens are 43 characters

	query = {'client_id': p['id'], 'redirect_uri': callback_url(name), 'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256', 'response_type': 'code'}

	if p['scope']:
		query['scope'] = p['scope']

	return p['authorize'] + '?' + urllib.parse.urlencode(query), state


async def call(url: str, data: dict = None, token: str = None) -> dict:
	'''
	POST a form (with data) or GET (without), and return the JSON reply.

	:param url: Provider endpoint
	:param data: Form fields to POST
	:param token: Bearer access token
	'''

	headers = {'Accept': 'application/json', 'User-Agent': notify.USER_AGENT}

	if token:
		headers['Authorization'] = f'Bearer {token}'

	async with notify.session().request('POST' if data else 'GET', url, data=data, headers=headers) as resp:
		resp.raise_for_status()
		return await resp.json(content_type=None)


async def identify(name: str, code: str, verifier: str) -> tuple:
	'''
	Trade the provider's code for who signed in; returns (subject id, display name, suggested username).

	:param name: Provider name
	:param code: Code from the callback
	:param verifier: PKCE verifier from the start
	'''

	p = PROVIDERS[name]

	try:
		reply = await call(p['token'], {'client_id': p['id'], 'client_secret': p['secret'], 'code': code, 'redirect_uri': callback_url(name), 'grant_type': 'authorization_code', 'code_verifier': verifier})
	except Exception as exc:
		raise PermissionError(f'{p["label"]} sign-in failed: {exc}') from None

	if name == 'github':
		if not reply.get('access_token'):
			raise PermissionError(f'GitHub sign-in failed: {reply.get("error_description") or reply.get("error") or "no access token"}')
		try:
			me = await call('https://api.github.com/user', token=reply['access_token'])
		except Exception as exc:
			raise PermissionError(f'GitHub sign-in failed: {exc}') from None
		return str(me['id']), me['login'], me['login']

	if not reply.get('id_token'):
		raise PermissionError(f'{p["label"]} sign-in failed: {reply.get("error_description") or reply.get("error") or "no id token"}')

	body   = reply['id_token'].split('.')[1]
	claims = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4))) # straight from the provider's token endpoint over TLS, so OpenID Connect needs no signature check here
	issuer = (p['found_issuer'],) if name == 'oidc' else ('https://accounts.google.com', 'accounts.google.com')
	aud    = claims.get('aud')

	if p['id'] not in (aud if isinstance(aud, list) else [aud]) or claims.get('iss') not in issuer:
		raise PermissionError(f'{p["label"]} sign-in failed: the token was not issued for this board')

	if name == 'oidc':
		user = claims.get('preferred_username') or claims.get('name') or str(claims['sub'])
		return f'{claims["iss"]}|{claims["sub"]}', user, user # the issuer keeps one provider's user ids from matching another's if the issuer changes

	email = claims.get('email', '')

	return str(claims['sub']), email, email.split('@')[0]


async def finish(name: str, state: str, cookie: str, code: str) -> dict:
	'''
	Complete a flow at the callback. Returns one of {'user': id} to sign in, {'linked': label, 'owner': user id, 'account': provider account name} after linking, or {'signup': ticket, 'name', 'username'} when a new account needs a username.

	:param name: Provider name
	:param state: State from the callback
	:param cookie: State this browser kept when it started, so another browser cannot finish it
	:param code: Code from the callback
	'''

	p = await provider(name)

	flow = FLOWS.pop(accounts.digest(str(state or '')), None)

	if not flow or flow['expires'] < time.monotonic() or flow['provider'] != name or not cookie or not secrets.compare_digest(str(cookie), str(state)):
		raise PermissionError('the sign-in expired or was started in another browser; try again')

	subject, label, suggest = await identify(name, code, flow['verifier'])

	async with kanban.connect() as db:
		row = (await db.execute('SELECT user_id FROM identities WHERE provider = ? AND subject = ?', (name, subject))).fetchone()
		if flow['user']:
			if row and row['user_id'] != flow['user']:
				raise ValueError(f'that {p["label"]} account is linked to another kanopy user')
			if not row:
				if (await db.execute('SELECT 1 FROM identities WHERE user_id = ? AND provider = ?', (flow['user'], name))).fetchone():
					raise ValueError(f'you already have a {p["label"]} account linked; unlink it first')
				await db.execute('INSERT INTO identities (user_id, provider, subject, name, created) VALUES (?, ?, ?, ?, ?)', (flow['user'], name, subject, label, kanban.now()))
			return {'linked': p['label'], 'owner': flow['user'], 'account': label}

	if row:
		return {'user': row['user_id']}

	if flow['invite']:
		await accounts.invite_check(flow['invite'])
	elif not await accounts.signup_open():
		raise PermissionError(f'no kanopy account is linked to that {p["label"]} account; sign in with your password and link it in Settings, or ask an admin for an invite link')

	ticket = secrets.token_urlsafe(32)

	prune(SIGNUPS)
	SIGNUPS[accounts.digest(ticket)] = {'provider': name, 'subject': subject, 'name': label, 'invite': flow['invite'], 'expires': time.monotonic() + FLOW_SECONDS}

	return {'signup': ticket, 'name': label, 'username': re.sub(r'[^a-z0-9_-]', '', suggest.lower())[:32]}


async def signup(ticket: str, username: str) -> str:
	'''
	Create the account a provider sign-in is waiting on, with the username picked; returns the raw session token.

	:param ticket: Signup ticket from finish
	:param username: Username picked
	'''

	entry = SIGNUPS.get(accounts.digest(str(ticket or '')))

	if not entry or entry['expires'] < time.monotonic():
		raise PermissionError('the sign-up expired; start again')

	token = await accounts.signup(entry['invite'], username, None, (entry['provider'], entry['subject'], entry['name']))

	SIGNUPS.pop(accounts.digest(str(ticket)), None)

	return token


async def linked(user: dict) -> list:
	'''
	Return the providers a user can link or has linked: name, label, whether linked and the provider account's name.

	:param user: User dict
	'''

	async with kanban.connect() as db:
		have = {row['provider']: row['name'] for row in await db.execute('SELECT provider, name FROM identities WHERE user_id = ?', (user['id'],))}

	return [{'provider': name, 'label': PROVIDERS[name]['label'], 'linked': name in have, 'name': have.get(name, '')} for name in PROVIDERS if name in have or name in enabled()]


async def unlink(user: dict, name: str) -> list:
	'''
	Unlink a provider from the user's own account; the last way to sign in cannot be removed.

	:param user: User dict
	:param name: Provider name
	'''

	async with kanban.connect() as db:
		if not (await db.execute('SELECT 1 FROM identities WHERE user_id = ? AND provider = ?', (user['id'], name))).fetchone():
			raise LookupError('that provider is not linked')
		others = (await db.execute('SELECT COUNT(*) FROM identities WHERE user_id = ? AND provider != ?', (user['id'], name))).fetchone()[0]
		if not others and not (accounts.PASSWORDS and (await db.execute("SELECT password FROM users WHERE id = ?", (user['id'],))).fetchone()['password']):
			raise ValueError(('set a password or ' if accounts.PASSWORDS else '') + 'link another provider first, or you could not sign in')
		await db.execute('DELETE FROM identities WHERE user_id = ? AND provider = ?', (user['id'], name))

	return await linked(user)
