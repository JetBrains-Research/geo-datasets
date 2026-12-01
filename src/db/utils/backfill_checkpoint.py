import datetime
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

INITIAL_DATE = datetime.date(2024, 3, 6)
OVERLAP = datetime.timedelta(days=2)


def _connect(geometadb_path: str) -> sqlite3.Connection:
    """
    Open an existing geometadb database, creating the checkpoint table if needed.

    :param geometadb_path: Path to the geometadb sqlite database.
    :return: Open database connection.
    """
    connection = sqlite3.connect(f"{Path(geometadb_path).absolute().as_uri()}?mode=rw", uri=True)
    with connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS backfill_checkpoint "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), last_success TEXT NOT NULL)"
        )
    return connection


def update_geometadb(
        geometadb_path: str,
        backfill: Callable[[datetime.datetime, datetime.datetime], object],
        end_date: datetime.date | None = None,
) -> None:
    """
    Backfill geometadb from its last successful update and record the new checkpoint in the database.

    :param geometadb_path: Path to the geometadb sqlite database.
    :param backfill: Function backfilling datasets updated between the given start and end dates.
    :param end_date: Inclusive end date. Defaults to today.
    """
    with closing(_connect(geometadb_path)) as connection:
        row = connection.execute("SELECT last_success FROM backfill_checkpoint WHERE id = 1").fetchone()

    start_date = datetime.date.fromisoformat(row[0]) - OVERLAP if row else INITIAL_DATE
    end_date = end_date or datetime.date.today()
    backfill(datetime.datetime.combine(start_date, datetime.time.min),
             datetime.datetime.combine(end_date, datetime.time.min))

    with closing(_connect(geometadb_path)) as connection, connection:
        connection.execute(
            "INSERT INTO backfill_checkpoint (id, last_success) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET last_success = excluded.last_success",
            (end_date.isoformat(),),
        )
