"""``alembic upgrade head`` on an empty database and on the committed seed.

The refreshed seed is already stamped at head (``b6e2c84a1f09``) and
already contains the guidance columns and ``disclosure_checked_at``.
Upgrade on a copy must be a no-op for every stored row, and must still
add those columns when they are absent. The committed ``tickerlens.db``
is only read.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED_DB = REPO_ROOT / "tickerlens.db"
HEAD = "b6e2c84a1f09"
PREVIOUS_HEAD = "04ce7a6b3d14"
GUIDANCE_COLUMNS = (
    "management_guidance",
    "management_guidance_source",
    "transcript_excerpts",
    "transcript_source",
)


def _upgrade(db_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # Absolute SQLite URL. Overrides any DATABASE_URL loaded from .env,
    # so this never points Alembic at another database.
    env["DATABASE_URL"] = f"sqlite:///{db_path.resolve()}"
    env.setdefault("EDGAR_USER_AGENT", "Tickerlens Test test@example.com")
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _connect(db_path: Path) -> sqlite3.Connection:
    # Read-only so a check against the committed seed cannot rewrite it.
    return sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)


def _version(db_path: Path) -> str | None:
    connection = _connect(db_path)
    try:
        row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        connection.close()
    return None if row is None else row[0]


def _columns(db_path: Path, table: str) -> list[str]:
    connection = _connect(db_path)
    try:
        return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
    finally:
        connection.close()


def _payload(db_path: Path) -> dict[str, tuple[tuple[str, ...], tuple[tuple, ...]]]:
    """Column names and rows for every table except the Alembic stamp."""
    connection = _connect(db_path)
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        payload: dict[str, tuple[tuple[str, ...], tuple[tuple, ...]]] = {}
        for table in tables:
            if table == "alembic_version":
                continue
            columns = tuple(
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            )
            rows = tuple(
                connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
            )
            payload[table] = (columns, rows)
        return payload
    finally:
        connection.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _table_names(db_path: Path) -> set[str]:
    connection = _connect(db_path)
    try:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        connection.close()


def _counts(db_path: Path, tables: tuple[str, ...]) -> dict[str, int]:
    connection = _connect(db_path)
    try:
        return {
            table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in tables
        }
    finally:
        connection.close()


def test_upgrade_head_on_empty_database(tmp_path: Path) -> None:
    database = tmp_path / "empty.db"
    seed_hash = _sha256(SEED_DB)

    result = _upgrade(database)
    assert result.returncode == 0, result.stderr
    assert _version(database) == HEAD

    quarterly = _columns(database, "quarterly_financials")
    for name in GUIDANCE_COLUMNS:
        assert name in quarterly
    assert "disclosure_checked_at" in quarterly
    assert "press_release_highlights" in quarterly
    assert "total_assets" in quarterly
    companies = _columns(database, "companies")
    assert "description" in companies
    assert "risk_factors" in companies
    watchlist = _columns(database, "watchlist")
    assert "note" in watchlist
    assert "tags" in watchlist
    # valuation_history is created by the app, not by these migrations.
    assert "valuation_history" not in _table_names(database)
    assert _counts(
        database, ("companies", "quarterly_financials", "watchlist")
    ) == {
        "companies": 0,
        "quarterly_financials": 0,
        "watchlist": 0,
    }

    again = _upgrade(database)
    assert again.returncode == 0, again.stderr
    assert _version(database) == HEAD
    assert _sha256(SEED_DB) == seed_hash


def test_upgrade_head_on_committed_seed_preserves_rows(tmp_path: Path) -> None:
    database = tmp_path / "seed.db"
    seed_hash = _sha256(SEED_DB)
    shutil.copy2(SEED_DB, database)

    assert _version(database) == HEAD
    before_columns = _columns(database, "quarterly_financials")
    for name in GUIDANCE_COLUMNS:
        assert name in before_columns
    # Later model-only columns must survive the upgrade too.
    for name in ("ffo", "redeemable_nci", "temporary_equity"):
        assert name in before_columns
    before = _payload(database)
    before_counts = _counts(
        database,
        ("companies", "quarterly_financials", "watchlist", "valuation_history"),
    )
    assert before_counts["companies"] == 314
    assert before_counts["quarterly_financials"] == 2856
    assert before_counts["valuation_history"] == 130

    result = _upgrade(database)
    assert result.returncode == 0, result.stderr
    assert _version(database) == HEAD
    assert _columns(database, "quarterly_financials") == before_columns
    assert _payload(database) == before
    assert _counts(
        database,
        ("companies", "quarterly_financials", "watchlist", "valuation_history"),
    ) == before_counts

    again = _upgrade(database)
    assert again.returncode == 0, again.stderr
    assert _version(database) == HEAD
    assert _payload(database) == before
    assert _sha256(SEED_DB) == seed_hash
    assert _version(SEED_DB) == HEAD


def test_upgrade_adds_disclosure_checked_at_without_rewriting_rows(tmp_path: Path) -> None:
    """A seed stamped at the previous head, without the new column, gains
    one nullable column. Every previously stored value stays put."""
    database = tmp_path / "seed.db"
    shutil.copy2(SEED_DB, database)
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "ALTER TABLE quarterly_financials DROP COLUMN disclosure_checked_at"
        )
        connection.execute(
            "UPDATE alembic_version SET version_num = ?", (PREVIOUS_HEAD,)
        )
        connection.commit()
    finally:
        connection.close()

    before = _payload(database)
    result = _upgrade(database)
    assert result.returncode == 0, result.stderr
    assert _version(database) == HEAD
    assert "disclosure_checked_at" in _columns(database, "quarterly_financials")

    after = _payload(database)
    for table, (columns, rows) in before.items():
        after_columns, after_rows = after[table]
        if table != "quarterly_financials":
            assert after_columns == columns
            assert after_rows == rows
            continue
        assert "disclosure_checked_at" not in columns
        assert after_columns == columns + ("disclosure_checked_at",)
        assert len(after_rows) == len(rows)
        for old, new in zip(rows, after_rows):
            assert new[:-1] == old
            assert new[-1] is None

    again = _upgrade(database)
    assert again.returncode == 0, again.stderr
    assert _payload(database) == after


def test_upgrade_skips_disclosure_checked_at_when_column_exists(tmp_path: Path) -> None:
    """ensure_schema may add the column before Alembic runs. Upgrade must
    not raise duplicate-column and must not rewrite the rows."""
    database = tmp_path / "seed.db"
    shutil.copy2(SEED_DB, database)
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE alembic_version SET version_num = ?", (PREVIOUS_HEAD,)
        )
        connection.commit()
    finally:
        connection.close()

    before = _payload(database)
    assert "disclosure_checked_at" in before["quarterly_financials"][0]
    result = _upgrade(database)
    assert result.returncode == 0, result.stderr
    assert _version(database) == HEAD
    assert _payload(database) == before
