import sqlite3
import unittest
import tempfile
from pathlib import Path
from threading import Thread
import types

from ai_agent_fabric.memory import MEMORY_SCHEMA_VERSION, SCHEMA, migrate_connection
from ai_agent_fabric.task_export_contract import collect


class TaskExportContractTests(unittest.TestCase):
    def test_migrated_015_fixture_is_accepted(self):
        source = (Path(__file__).parent / 'fixtures/memory-0.1.35.py').read_bytes()
        old = types.ModuleType('ai_agent_fabric.historical_export_fixture')
        old.__package__ = 'ai_agent_fabric'
        exec(compile(source, 'historical-memory.py', 'exec'), old.__dict__)
        db = sqlite3.connect(':memory:')
        try:
            db.executescript(old.SCHEMA)
            db.execute('PRAGMA user_version=15')
            db.execute("INSERT INTO sessions(id,title) VALUES ('one','One')")
            db.execute("INSERT INTO task_lifecycles(session_id,task_package,status,next_action) VALUES ('one','specs/active/one','active','review')")
            db.commit()
            db.row_factory = sqlite3.Row
            migrate_connection(db)
            db.commit()
            db.row_factory = None
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], MEMORY_SCHEMA_VERSION)
            self.assertEqual(collect(db, {'one':'specs/active/one'})['lifecycle'][0]['next_action'], 'review')
        finally:
            db.close()

    def fixture(self):
        db = sqlite3.connect(':memory:')
        db.executescript(SCHEMA)
        db.execute('PRAGMA user_version=17')
        db.execute("INSERT INTO sessions(id,title) VALUES ('one','Fixture')")
        db.execute("INSERT INTO task_lifecycles(session_id,task_package,status,next_action) VALUES ('one','specs/active/one','active','review')")
        db.execute("INSERT INTO guard_failures(idempotency_key,session_id,incident_id,taxonomy,guard,evidence_artifact,policy,status) VALUES ('one','one','a','a','a','private','block','open')")
        db.commit()
        return db

    def test_collect_minimal_record_and_end_transaction(self):
        db = self.fixture()
        try:
            export = collect(db, {'one': 'specs/active/one'})
            self.assertEqual(export['lifecycle'][0]['next_action'], 'review')
            self.assertIsNone(export['lifecycle'][0]['recorded_at'])
            self.assertEqual(export['guards'][0]['status'], 'open')
            self.assertNotIn('private', str(export))
            self.assertFalse(db.in_transaction)
        finally:
            db.close()

    def test_mismatched_binding_fails_closed(self):
        db = self.fixture()
        try:
            with self.assertRaises(ValueError):
                collect(db, {'one': 'specs/active/other'})
            self.assertFalse(db.in_transaction)
        finally:
            db.close()

    def test_writer_interaction_in_rollback_and_wal(self):
        for mode in ('DELETE', 'WAL'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'fixture.db'
                db = sqlite3.connect(path)
                db.executescript(SCHEMA)
                db.execute('PRAGMA user_version=16')
                db.execute('PRAGMA journal_mode=' + mode)
                db.execute("INSERT INTO sessions(id,title) VALUES ('one','One')")
                db.execute("INSERT INTO task_lifecycles(session_id,task_package,status,next_action) VALUES ('one','specs/active/one','active','review')")
                db.commit()
                db.close()
                reader = sqlite3.connect(path, timeout=0.05)
                result = []

                def writer():
                    other = sqlite3.connect(path, timeout=0.05)
                    try:
                        other.execute("UPDATE task_lifecycles SET next_action='validation' WHERE session_id='one'")
                        other.commit()
                        result.append('committed')
                    except sqlite3.OperationalError:
                        result.append('busy')
                    finally:
                        other.close()

                class Interleaved:
                    def __getattr__(self, name):
                        return getattr(reader, name)
                    def execute(self, sql, *args):
                        cursor = reader.execute(sql, *args)
                        if sql == 'SELECT count(*) FROM sqlite_master':
                            thread = Thread(target=writer)
                            thread.start()
                            thread.join(2)
                            if thread.is_alive():
                                raise AssertionError('fixture writer did not finish')
                        return cursor

                try:
                    collected = collect(Interleaved(), {'one': 'specs/active/one'})
                    self.assertEqual(collected['lifecycle'][0]['next_action'], 'review')
                    self.assertEqual(result, ['committed' if mode == 'WAL' else 'busy'])
                finally:
                    reader.close()

    def test_wal_checkpoint_cannot_finish_past_reader_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'fixture.db'
            writer = sqlite3.connect(path)
            writer.executescript(SCHEMA)
            writer.execute('PRAGMA user_version=16')
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('PRAGMA wal_autocheckpoint=0')
            writer.execute("INSERT INTO sessions(id,title) VALUES ('one','One')")
            writer.execute("INSERT INTO task_lifecycles(session_id,task_package,status,next_action) VALUES ('one','specs/active/one','active','review')")
            writer.commit()
            writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            reader = sqlite3.connect(path)
            observed = []

            class Interleaved:
                def __getattr__(self, name):
                    return getattr(reader, name)
                def execute(self, sql, *args):
                    cursor = reader.execute(sql, *args)
                    if sql == 'SELECT count(*) FROM sqlite_master':
                        writer.execute("UPDATE task_lifecycles SET next_action='validation' WHERE session_id='one'")
                        writer.commit()
                        observed.append(writer.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone())
                        observed.append((Path(str(path)+'-wal').exists(), Path(str(path)+'-shm').exists()))
                    return cursor

            try:
                result = collect(Interleaved(), {'one':'specs/active/one'})
                self.assertEqual(result['lifecycle'][0]['next_action'], 'review')
                self.assertGreater(observed[0][1], observed[0][2])
                self.assertEqual(observed[1], (True, True))
            finally:
                reader.close()
                writer.close()


if __name__ == '__main__':
    unittest.main()
