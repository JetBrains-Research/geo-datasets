import asyncio
import datetime
import runpy
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from src.db.utils.backfill_checkpoint import update_geometadb


def create_database(path: Path) -> None:
    """Create an empty sqlite database at the given path."""
    sqlite3.connect(path).close()


def read_checkpoint(path: Path) -> str | None:
    """Read the stored backfill checkpoint, if any."""
    with closing(sqlite3.connect(path)) as connection:
        if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'backfill_checkpoint'").fetchone():
            return None
        row = connection.execute("SELECT last_success FROM backfill_checkpoint").fetchone()
    return row[0] if row else None


def write_checkpoint(path: Path, value: str) -> None:
    """Store a backfill checkpoint value without validating it."""
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS backfill_checkpoint "
                           "(id INTEGER PRIMARY KEY CHECK (id = 1), last_success TEXT NOT NULL)")
        connection.execute("INSERT OR REPLACE INTO backfill_checkpoint (id, last_success) VALUES (1, ?)", (value,))


class TestBackfillCheckpoint(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(self.directory) / "custom.sqlite"
        create_database(self.database)
        self.end_date = datetime.date(2025, 2, 5)
        self.backfill = Mock()

    def update(self):
        update_geometadb(str(self.database), self.backfill, self.end_date)

    def test_initial_update_and_resume_use_database_checkpoint(self):
        self.update()
        self.backfill.assert_called_once_with(datetime.datetime(2024, 3, 6), datetime.datetime(2025, 2, 5))
        self.assertEqual("2025-02-05", read_checkpoint(self.database))

        self.backfill.reset_mock()
        self.end_date = datetime.date(2025, 2, 6)
        self.update()
        self.backfill.assert_called_once_with(datetime.datetime(2025, 2, 3), datetime.datetime(2025, 2, 6))
        self.assertEqual("2025-02-06", read_checkpoint(self.database))
        self.assertEqual([self.database], list(Path(self.directory).iterdir()))

    def test_failure_does_not_advance_checkpoint(self):
        write_checkpoint(self.database, "2025-01-03")
        self.backfill.side_effect = RuntimeError("failed")
        with self.assertRaises(RuntimeError):
            self.update()
        self.assertEqual("2025-01-03", read_checkpoint(self.database))

    def test_invalid_checkpoint_fails_before_backfill(self):
        write_checkpoint(self.database, "invalid")
        with self.assertRaises(ValueError):
            self.update()
        self.backfill.assert_not_called()
        self.assertEqual("invalid", read_checkpoint(self.database))

    def test_missing_database_is_not_created(self):
        self.database.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.update()
        self.backfill.assert_not_called()
        self.assertFalse(self.database.exists())


class TestBackfillCommand(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(self.directory) / "database.sqlite"
        create_database(self.database)
        config = Mock(geometadb_path=str(self.database))
        self.accessions = Mock(return_value=[])
        self.modules = {}
        for name, attributes in {
            "aiohttp": {},
            "sqlalchemy": {},
            "sqlalchemy.exc": {"SQLAlchemyError": Exception, "DBAPIError": Exception},
            "tqdm": {},
            "tqdm.asyncio": {"tqdm_asyncio": Mock()},
            "src.config.config": {"Config": Mock(return_value=config)},
            "src.config.configure_log_file": {"configure_log_file": Mock()},
            "src.db.models": {"GSE": object},
            "src.db.repositories.gse_repository": {"GSERepository": Mock()},
            "src.db.repositories.gsm_repository": {"GSMRepository": Mock()},
            "src.db.utils.get_geo_accessions_for_dates": {"get_gse_ids_by_last_update_date": self.accessions},
            "src.db.utils.gse_archive_downloader": {"GSEArchiveDownloader": Mock()},
            "src.db.utils.gse_archive_parser": {"GSEArchiveParser": Mock()},
            "src.exception.disk_space_error": {"DiskSpaceError": Exception},
        }.items():
            module = types.ModuleType(name)
            module.__dict__.update(attributes)
            self.modules[name] = module

    @staticmethod
    def close_coroutine(coroutine, **kwargs):
        coroutine.close()
        return []

    def run_command(self, *args):
        with patch.dict(sys.modules, self.modules), patch.object(sys, "argv", ["backfill", *args]), \
                patch.object(asyncio, "run", side_effect=self.close_coroutine):
            runpy.run_module("src.db.utils.backfill_geometadb", run_name="__main__")

    def test_update_command_uses_checkpoint_and_advances_it(self):
        write_checkpoint(self.database, "2025-01-03")
        self.run_command("--update")
        self.assertEqual(datetime.datetime(2025, 1, 1), self.accessions.call_args.args[0])
        self.assertEqual(datetime.date.today().isoformat(), read_checkpoint(self.database))

    def test_explicit_dates_do_not_modify_checkpoint(self):
        write_checkpoint(self.database, "2025-01-03")
        self.run_command("2024-01-01", "2024-02-01")
        self.accessions.assert_called_once_with(datetime.datetime(2024, 1, 1), datetime.datetime(2024, 2, 1))
        self.assertEqual("2025-01-03", read_checkpoint(self.database))

    def test_update_command_failure_does_not_advance_checkpoint(self):
        write_checkpoint(self.database, "2025-01-03")
        self.accessions.side_effect = RuntimeError("failed")
        with self.assertRaises(RuntimeError):
            self.run_command("--update")
        self.assertEqual("2025-01-03", read_checkpoint(self.database))

    def test_update_rejects_dates_and_ignored_failures(self):
        for args in (("--update", "2024-01-01"), ("--update", "--ignore-failures"), ()):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.run_command(*args)
            self.assertEqual(2, error.exception.code)
        self.assertIsNone(read_checkpoint(self.database))
        self.accessions.assert_not_called()