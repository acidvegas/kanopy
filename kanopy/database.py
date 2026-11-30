#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# kanopy/database.py

import asyncio
import contextlib
import re
import sqlite3
import time


BUSY_SECONDS = 10 # how long an SQLite statement keeps retrying while another connection holds the write lock
ID_TABLES    = {'projects', 'tasks', 'attachments', 'labels', 'comments', 'users', 'tokens', 'invites', 'teams', 'shares', 'task_events', 'notifications', 'trash', 'passkeys', 'recovery_codes', 'identities'} # tables with an id primary key, so an INSERT can report it
POOL_SIZE    = 8 # idle connections kept per database
POOLS        = {} # target -> list of idle connections
WRITE_RE     = re.compile(r'\s*(INSERT|UPDATE|DELETE|REPLACE)\b', re.I)


class Connection:
	'''
	One database connection with the interface kanban.py is written against: await execute() with ? placeholders, rows readable by name or index, lastrowid, and use as an async context manager that commits or rolls back, then goes back to a pool.
	SQLite runs on the event loop itself, which costs microseconds where a thread hop per statement costs a tenth of a millisecond; it never waits on a lock, it retries with an async sleep.
	Writes begin with BEGIN IMMEDIATE, so a transaction takes the write lock up front and a retry is always safe. PostgreSQL connections are fully async (psycopg) and translated on the fly.
	'''

	def __init__(self, target: str):
		'''
		Name the database; it opens on entering the async with block.

		:param target: SQLite file path, or a postgresql:// URL
		'''

		self.target   = str(target)
		self.postgres = is_postgres(self.target)
		self.raw      = None


	async def __aenter__(self):
		pool     = POOLS.setdefault(self.target, [])
		self.raw = pool.pop() if pool else await pg_connect(self.target) if self.postgres else sqlite_connect(self.target)

		return self


	async def __aexit__(self, kind, value, trace):
		try:
			if kind:
				await self.rollback()
			else:
				await self.commit()
		finally:
			await self.close()

		return False


	async def close(self):
		'''Put the connection back in the pool, or close it when the pool is full or the connection broke.'''

		raw, self.raw = self.raw, None
		pool          = POOLS.setdefault(self.target, [])

		if self.postgres:
			if not raw.closed:
				await raw.rollback() # anything left uncommitted belongs to nobody now
				if len(pool) < POOL_SIZE:
					pool.append(raw)
					return
			await raw.close()
			return

		if raw.in_transaction:
			raw.rollback()
		if len(pool) < POOL_SIZE:
			pool.append(raw)
		else:
			raw.close()


	async def execute(self, sql: str, params: tuple = ()) -> 'Cursor':
		'''
		Run one statement; its rows are read before returning.

		:param sql: SQL written for SQLite
		:param params: Positional parameters
		'''

		check(params)

		if not self.postgres:
			await self.begin(sql)
			with duplicates():
				cur  = await busy(self.raw.execute, sql, params)
				rows = cur.fetchall()
			return Cursor(rows, cur.lastrowid, cur.rowcount)

		sql, returning = translate(sql)
		cur            = self.raw.cursor()
		with duplicates():
			await cur.execute(sql, tuple(params) if params else None)
		rows = await cur.fetchall() if cur.description else []
		last = rows[0][0] if returning and rows else None # no row when ON CONFLICT DO NOTHING skipped the insert

		return Cursor([] if returning else rows, last, cur.rowcount)


	async def executemany(self, sql: str, rows: list) -> 'Cursor':
		'''
		Run one statement for each parameter row.

		:param sql: SQL written for SQLite
		:param rows: Parameter tuples
		'''

		rows = list(rows)
		for row in rows:
			check(row)

		if not self.postgres:
			await self.begin(sql)
			with duplicates():
				cur = await busy(self.raw.executemany, sql, rows)
			return Cursor([], None, cur.rowcount)

		sql, returning = translate(sql)
		cur            = self.raw.cursor()
		with duplicates():
			await cur.executemany(re.sub(r' RETURNING id$', '', sql) if returning else sql, rows)

		return Cursor([], None, cur.rowcount)


	async def executescript(self, script: str):
		'''
		Run a script of statements without parameters.

		:param script: SQL statements separated by semicolons
		'''

		if not self.postgres:
			await busy(self.raw.executescript, script)
		else:
			await self.raw.execute(script)


	async def batches(self, sql: str, size: int):
		'''
		Yield a query's rows a batch at a time, so a big table never sits in memory whole.

		:param sql: SELECT written for SQLite, without parameters
		:param size: Rows per batch
		'''

		if not self.postgres:
			cur = await busy(self.raw.execute, sql)
			while rows := cur.fetchmany(size):
				yield rows
			return

		async with self.raw.cursor(name='kanopy_batches') as cur: # a named cursor stays on the server and sends a batch per fetch; a plain one downloads the whole result at execute
			await cur.execute(translate(sql)[0])
			while rows := await cur.fetchmany(size):
				yield rows


	async def begin(self, sql: str):
		'''
		Start an SQLite write transaction with the write lock, before the first write of this connection (or an explicit BEGIN IMMEDIATE).

		:param sql: The statement about to run
		'''

		if self.raw.in_transaction:
			return

		if sql.strip() == 'BEGIN IMMEDIATE':
			return # the statement itself takes the lock

		if WRITE_RE.match(sql):
			await busy(self.raw.execute, 'BEGIN IMMEDIATE')


	async def commit(self):
		'''Commit the open transaction.'''

		if self.postgres:
			await self.raw.commit()
		elif self.raw.in_transaction:
			await busy(self.raw.commit)


	async def rollback(self):
		'''Roll back the open transaction.'''

		if self.postgres:
			await self.raw.rollback()
		elif self.raw.in_transaction:
			self.raw.rollback()


async def busy(call, *args):
	'''
	Run an SQLite call, retrying with a short async sleep while another connection holds the lock, for up to BUSY_SECONDS.

	:param call: sqlite3 method
	:param args: Its arguments
	'''

	wait  = 0.001
	until = time.monotonic() + BUSY_SECONDS

	while True:
		try:
			return call(*args)
		except sqlite3.OperationalError as exc:
			if 'locked' not in str(exc) and 'busy' not in str(exc) or time.monotonic() > until:
				raise
		await asyncio.sleep(wait)
		wait = min(wait * 2, 0.05)


async def pools_close():
	'''Close every idle pooled connection, at shutdown (and between tests, whose event loops the PostgreSQL ones belong to).'''

	for target, pool in POOLS.items():
		while pool:
			raw = pool.pop()
			if is_postgres(target):
				await raw.close()
			else:
				raw.close()


def sqlite_connect(path: str) -> sqlite3.Connection:
	'''
	Open an SQLite connection that never waits on a lock itself (busy() retries instead), manages its own transactions, enforces foreign keys and returns rows readable by name.

	:param path: Database file
	'''

	raw = sqlite3.connect(path, timeout=0, isolation_level=None)
	raw.row_factory = sqlite3.Row
	raw.execute('PRAGMA foreign_keys = ON')
	raw.execute('PRAGMA synchronous = NORMAL') # with WAL a commit no longer waits for a disk sync, which would hold up the event loop; a power cut can lose the last few commits but never corrupts the file
	raw.create_function('LOWER', 1, lambda v: v.lower() if isinstance(v, str) else v, deterministic=True) # SQLite's own LOWER only knows A-Z; search lowercases with Python

	return raw


class Cursor:
	'''The result of one statement: its rows, read already, the id an INSERT made, and how many rows it changed.'''

	def __init__(self, rows: list, lastrowid: int, rowcount: int):
		self.rows      = rows
		self.lastrowid = lastrowid
		self.rowcount  = rowcount


	def __iter__(self):
		return iter(self.rows)


	def fetchall(self) -> list:
		return self.rows


	def fetchone(self):
		return self.rows[0] if self.rows else None


class Row(tuple):
	'''A result row readable by column name or index, like sqlite3.Row.'''

	def __new__(cls, values: tuple, names: tuple):
		row       = super().__new__(cls, values)
		row.names = names
		return row


	def __getitem__(self, key):
		return super().__getitem__(self.names.index(key) if isinstance(key, str) else key)


	def keys(self) -> list:
		return list(self.names)


async def columns(db: Connection, table: str) -> list:
	'''
	Return a table's column names.

	:param db: Open connection
	:param table: Table name
	'''

	if db.postgres:
		return [r[0] for r in await db.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ? ORDER BY ordinal_position", (table,))]

	return [r['name'] for r in await db.execute(f'PRAGMA table_info({table})')]


def is_postgres(target: str) -> bool:
	'''
	Say whether a database target is a PostgreSQL URL.

	:param target: SQLite path or URL
	'''

	return str(target).startswith(('postgresql://', 'postgres://'))


async def pg_connect(url: str):
	'''
	Open a new PostgreSQL connection that returns Row results.

	:param url: postgresql:// URL
	'''

	try:
		import psycopg
	except ImportError:
		raise ImportError('PostgreSQL needs the psycopg library (pip install "psycopg[binary]")')

	def rows(cursor):
		names = tuple(c.name for c in cursor.description or ())
		return lambda values: Row(values, names)

	return await psycopg.AsyncConnection.connect(url, row_factory=rows)


def schema(script: str, postgres: bool) -> str:
	'''
	Return the schema script for a backend; the source is written for SQLite.

	:param script: CREATE statements in SQLite form
	:param postgres: Translate for PostgreSQL
	'''

	if not postgres:
		return script

	script = script.replace('INTEGER PRIMARY KEY,', 'INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,')
	script = re.sub(r'\bBLOB\b', 'BYTEA', script)
	script = re.sub(r'\bREAL\b', 'DOUBLE PRECISION', script)

	return script


class Duplicate(ValueError):
	'''A write hit a unique rule, like two people creating the same name at once.'''


@contextlib.contextmanager
def duplicates():
	'''Turn either backend's unique-constraint error into Duplicate.'''

	try:
		yield
	except sqlite3.IntegrityError as exc:
		if 'UNIQUE' not in str(exc):
			raise
		raise Duplicate('that already exists') from exc
	except Exception as exc:
		if type(exc).__name__ != 'UniqueViolation': # psycopg.errors.UniqueViolation, without importing psycopg for SQLite boards
			raise
		raise Duplicate('that already exists') from exc


def check(params):
	'''
	Raise TypeError for a value no column holds (a list or object from request JSON) and ValueError for a whole number past 64 bits, so bad input is a 400 on both backends instead of a database error.

	:param params: Positional parameters
	'''

	for value in params or ():
		if isinstance(value, int) and not -2**63 <= value < 2**63:
			raise ValueError('number out of range')
		if value is not None and not isinstance(value, (str, int, float, bytes, memoryview)):
			raise TypeError(f'expected text or a number, not {type(value).__name__}')


def translate(sql: str) -> tuple:
	'''
	Rewrite one SQLite statement for PostgreSQL; returns (sql, adds RETURNING id).

	:param sql: Statement with ? placeholders
	'''

	if sql.strip() == 'BEGIN IMMEDIATE': # the critical sections that took SQLite's write lock serialize on one advisory lock instead
		return 'SELECT pg_advisory_xact_lock(7243)', False

	ignore = bool(re.match(r'\s*INSERT OR IGNORE\b', sql))
	sql    = re.sub(r'^\s*INSERT OR IGNORE\b', 'INSERT', sql)
	sql    = sql.replace('%', '%%')
	sql    = re.sub(r'\bIS NOT \?', 'IS DISTINCT FROM ?', sql)
	sql    = re.sub(r'\bIS \?', 'IS NOT DISTINCT FROM ?', sql)
	sql    = sql.replace('?', '%s')

	if ignore:
		sql += ' ON CONFLICT DO NOTHING'

	table     = re.match(r'\s*INSERT INTO (\w+)', sql)
	returning = bool(table and table[1] in ID_TABLES)

	if returning:
		sql += ' RETURNING id'

	return sql, returning
