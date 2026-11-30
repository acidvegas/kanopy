#!/usr/bin/env python3
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# tests/test_migrate.py

import unittest

from pathlib import Path

from kanopy import accounts
from kanopy import kanban
from kanopy import migrate

from .base import Base, POSTGRES


class TestMigrate(Base):
	'''Copying a board between databases.'''

	async def fill(self):
		'''Put one of everything on the current board.'''

		ann = await self.user('ann', admin=True)
		bob = await self.user('bob')
		self.act(ann)
		child = (await kanban.project_save('Top/child', folder='~/c'))['id']
		await kanban.project_save('Later')
		await kanban.project_save('Later/Top', next(p['id'] for p in await kanban.projects() if p['path'] == 'Top')) # parent now has a higher id than its child
		a = await self.task('Later/Top/child', 'a', description='- [ ] x', labels=['host:pi'], assignees=['ann'], due='2030-01-01', repeat='weekly')
		b = await self.task('Later/Top/child', 'b')
		await kanban.link_add(a['id'], 'blocked', b['id'])
		await kanban.comment_add(a['id'], 'ann', 'note')
		await kanban.attachment_add(a['id'], 'f.bin', 'application/pdf', b'\x00\x01\x02')
		await kanban.task_update(a['id'], {'description': '- [x] x'})
		await accounts.share_add(child, 'viewer', 'bob')
		await accounts.team_create(ann, 'crew')
		await accounts.token_create(bob, 'claude')
		await kanban.task_delete((await self.task('Later', 'gone'))['id'])
		self.act(None)
		return a, b


	async def snapshot(self, target: str) -> dict:
		'''
		Every table's rows, sorted, from one database.

		:param target: Database path or URL
		'''

		async with kanban.connect(target) as db:
			return {t: sorted(tuple(bytes(v) if isinstance(v, memoryview) else v for v in r) for r in await db.execute(f'SELECT * FROM {t}')) for t in migrate.TABLES}


	async def round_trip(self, other: str):
		'''
		Copy the board to another database and back, checking nothing changed either way.

		:param other: The second database
		'''

		a, b  = await self.fill()
		first = await self.snapshot(kanban.DATABASE)
		await migrate.copy(kanban.DATABASE, other, log=lambda *x: None)
		self.assertEqual(await self.snapshot(other), first)
		back = str(Path(self.dir.name) / 'back.db')
		await migrate.copy(other, back, log=lambda *x: None)
		self.assertEqual(await self.snapshot(back), first)
		kanban.DATABASE = other # the copy works as a live board, and new ids continue after the copied ones
		new = await self.task('Later', 'after')
		self.assertGreater(new['id'], b['id'])
		self.assertEqual((await kanban.task(a['id']))['links'][0]['id'], b['id'])


	async def test_sqlite_to_sqlite(self):
		'''A SQLite board copies to a new SQLite file unchanged.'''

		await self.round_trip(str(Path(self.dir.name) / 'copy.db'))


	async def test_small_batches(self):
		'''Tables bigger than one batch copy whole, a batch at a time.'''

		old, migrate.BATCH = migrate.BATCH, 2
		try:
			await self.round_trip(str(Path(self.dir.name) / 'copy.db'))
		finally:
			migrate.BATCH = old


	@unittest.skipUnless(POSTGRES, 'needs KANOPY_TEST_DATABASE')
	async def test_postgres_and_sqlite(self):
		'''A board survives PostgreSQL to SQLite and back to PostgreSQL.'''

		a, b  = await self.fill()
		first = await self.snapshot(POSTGRES)
		lite  = str(Path(self.dir.name) / 'copy.db')
		await migrate.copy(POSTGRES, lite, log=lambda *x: None)
		self.assertEqual(await self.snapshot(lite), first)
		async with kanban.connect() as db:
			await db.executescript('DROP SCHEMA public CASCADE; CREATE SCHEMA public;')
		await migrate.copy(lite, POSTGRES, log=lambda *x: None)
		self.assertEqual(await self.snapshot(POSTGRES), first)
		self.assertGreater((await self.task('Later', 'after'))['id'], b['id'])
		self.assertEqual(bytes((await kanban.attachment_get((await kanban.task(a['id']))['attachments'][0]['id']))['data']), b'\x00\x01\x02')


	async def test_refuses_non_empty_destination(self):
		'''The destination must be a new board.'''

		await self.fill()
		other = str(Path(self.dir.name) / 'copy.db')
		await migrate.copy(kanban.DATABASE, other, log=lambda *x: None)
		with self.assertRaises(ValueError):
			await migrate.copy(kanban.DATABASE, other, log=lambda *x: None)
		with self.assertRaises(ValueError):
			await migrate.copy(kanban.DATABASE, kanban.DATABASE, log=lambda *x: None)



if __name__ == '__main__':
	unittest.main()
