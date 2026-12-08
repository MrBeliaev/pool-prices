"""Stage 7.3: python -m pool_prices.migrate (init / upgrade / mark / status)."""

import asyncio
import os
import re
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest

from pool_prices import migrate

DSN = os.environ.get("TEST_DATABASE_URL")

ROOT = Path(__file__).parent.parent
PROJECT_SQL = ROOT / "sql"


# --- migration discovery (no database needed) ---


def make_sql_dir(tmp_path: Path, migrations: dict[str, str], schema: str = "") -> Path:
    (tmp_path / "migrations").mkdir(parents=True)
    for name, sql in migrations.items():
        (tmp_path / "migrations" / name).write_text(sql)
    (tmp_path / "schema.sql").write_text(schema)
    return tmp_path


def test_migration_files_are_sorted_and_versioned(tmp_path: Path) -> None:
    sql_dir = make_sql_dir(
        tmp_path, {"010_c.sql": "", "002_b.sql": "", "001_a.sql": "", "notes.txt": ""}
    )

    found = migrate.migration_files(sql_dir)

    assert [(version, path.name) for version, path in found] == [
        ("001", "001_a.sql"),
        ("002", "002_b.sql"),
        ("010", "010_c.sql"),
    ]


def test_duplicate_versions_are_rejected(tmp_path: Path) -> None:
    sql_dir = make_sql_dir(tmp_path, {"001_a.sql": "", "001_b.sql": ""})

    with pytest.raises(SystemExit, match="duplicate"):
        migrate.migration_files(sql_dir)


def test_project_migrations_have_unique_versions() -> None:
    versions = [version for version, _ in migrate.migration_files(PROJECT_SQL)]

    assert versions == sorted(set(versions))
    assert versions[:3] == ["001", "002", "003"]


def test_project_migrations_do_not_manage_transactions() -> None:
    """The runner wraps every file in a transaction; BEGIN/COMMIT inside would break that."""
    statement = re.compile(
        r"^\s*(BEGIN|COMMIT|ROLLBACK|START\s+TRANSACTION)\b[^;\n]*;", re.IGNORECASE | re.MULTILINE
    )
    for _, path in migrate.migration_files(PROJECT_SQL):
        assert not statement.search(path.read_text()), path.name


def test_settings_need_only_the_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CHAINS", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost/db")

    assert migrate.DatabaseSettings(_env_file=None).database_url.endswith("/db")


# --- against a real database, inside a throwaway schema ---


@pytest.fixture
async def schema() -> AsyncIterator[str]:
    if DSN is None:
        pytest.skip("TEST_DATABASE_URL is not set")
    name = f"pp_migrate_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(DSN)
    await admin.execute(f'CREATE SCHEMA "{name}"')
    try:
        yield name
    finally:
        await admin.execute(f'DROP SCHEMA "{name}" CASCADE')
        await admin.close()


@pytest.fixture
async def conn(schema: str) -> AsyncIterator[asyncpg.Connection]:
    assert DSN is not None
    connection = await asyncpg.connect(DSN, server_settings={"search_path": schema})
    await connection.execute(migrate.CREATE_TABLE_SQL)
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture
def cli_env(schema: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """DATABASE_URL for `run()`, pointing at the throwaway schema."""
    assert DSN is not None
    url = f"{DSN}{'&' if '?' in DSN else '?'}search_path={schema}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.delenv("CHAINS", raising=False)
    return url


async def tables(conn: asyncpg.Connection) -> set[str]:
    rows = await conn.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    )
    return {r["table_name"] for r in rows}


TWO_MIGRATIONS = {
    "001_create.sql": "CREATE TABLE things (id INT PRIMARY KEY);",
    "002_fill.sql": "INSERT INTO things VALUES (1), (2);",
}


async def test_upgrade_applies_pending_migrations_in_order_once(
    conn: asyncpg.Connection, tmp_path: Path
) -> None:
    sql_dir = make_sql_dir(tmp_path, TWO_MIGRATIONS)

    assert await migrate.upgrade(conn, sql_dir) == ["001", "002"]
    assert await migrate.upgrade(conn, sql_dir) == []

    assert await conn.fetchval("SELECT count(*) FROM things") == 2
    assert await migrate.applied_versions(conn) == {"001", "002"}


async def test_upgrade_applies_only_new_migrations(
    conn: asyncpg.Connection, tmp_path: Path
) -> None:
    sql_dir = make_sql_dir(tmp_path, TWO_MIGRATIONS)
    await migrate.upgrade(conn, sql_dir)
    (sql_dir / "migrations" / "003_more.sql").write_text("INSERT INTO things VALUES (3);")

    assert await migrate.upgrade(conn, sql_dir) == ["003"]
    assert await conn.fetchval("SELECT count(*) FROM things") == 3


async def test_failed_migration_is_rolled_back_and_not_recorded(
    conn: asyncpg.Connection, tmp_path: Path
) -> None:
    sql_dir = make_sql_dir(
        tmp_path,
        {
            **TWO_MIGRATIONS,
            "003_broken.sql": "INSERT INTO things VALUES (3); INSERT INTO things VALUES (1);",
        },
    )

    with pytest.raises(asyncpg.UniqueViolationError):
        await migrate.upgrade(conn, sql_dir)

    assert await migrate.applied_versions(conn) == {"001", "002"}
    assert await conn.fetchval("SELECT count(*) FROM things") == 2  # the 3 was rolled back


async def test_mark_records_versions_idempotently(conn: asyncpg.Connection, tmp_path: Path) -> None:
    sql_dir = make_sql_dir(tmp_path, TWO_MIGRATIONS)

    await migrate.mark(conn, ["001"])
    await migrate.mark(conn, ["001"])

    assert await migrate.applied_versions(conn) == {"001"}
    with pytest.raises(asyncpg.UndefinedTableError):
        await migrate.upgrade(conn, sql_dir)  # 002 runs, but 001 was only marked


async def test_init_builds_schema_and_marks_every_migration(
    conn: asyncpg.Connection, tmp_path: Path
) -> None:
    sql_dir = make_sql_dir(
        tmp_path,
        TWO_MIGRATIONS,
        schema="CREATE TABLE dexes (id INT); CREATE TABLE things (id INT);",
    )

    await migrate.init(conn, sql_dir)

    assert {"dexes", "things", "schema_migrations"} <= await tables(conn)
    assert await migrate.applied_versions(conn) == {"001", "002"}
    assert await migrate.upgrade(conn, sql_dir) == []


async def test_init_refuses_a_database_that_already_has_tables(
    conn: asyncpg.Connection, tmp_path: Path
) -> None:
    sql_dir = make_sql_dir(tmp_path, TWO_MIGRATIONS, schema="CREATE TABLE dexes (id INT);")
    await migrate.init(conn, sql_dir)

    with pytest.raises(SystemExit, match="already has tables"):
        await migrate.init(conn, sql_dir)


async def test_init_with_project_sql_then_upgrade_has_nothing_to_do(
    conn: asyncpg.Connection,
) -> None:
    await migrate.init(conn, PROJECT_SQL)

    assert {"dexes", "tokens", "pools", "pool_tokens"} <= await tables(conn)
    assert await migrate.upgrade(conn, PROJECT_SQL) == []


# --- the command line ---


async def test_cli_upgrade_status_and_mark(
    cli_env: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sql_dir = make_sql_dir(tmp_path, TWO_MIGRATIONS)
    (sql_dir / "migrations" / "003_more.sql").write_text("INSERT INTO things VALUES (3);")
    args = ["--sql-dir", str(sql_dir)]

    await migrate.run(["mark", "003", *args])
    await migrate.run(["status", *args])
    status = capsys.readouterr().out
    await migrate.run(args)
    first = capsys.readouterr().out
    await migrate.run(["upgrade", *args])
    second = capsys.readouterr().out

    assert "marked: 003" in status
    assert "pending  001_create.sql" in status
    assert "pending  002_fill.sql" in status
    assert "applied  003_more.sql" in status
    assert "applied: 001, 002" in first
    assert "nothing to do" in second


async def test_cli_default_sql_dir_is_sql_in_working_directory(
    cli_env: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(ROOT)

    await migrate.run(["init"])
    await migrate.run([])

    assert "nothing to do" in capsys.readouterr().out


async def test_cli_mark_requires_versions(cli_env: str, tmp_path: Path) -> None:
    sql_dir = make_sql_dir(tmp_path, TWO_MIGRATIONS)

    with pytest.raises(SystemExit, match="mark"):
        await migrate.run(["mark", "--sql-dir", str(sql_dir)])


async def test_cli_output_never_contains_the_dsn(
    cli_env: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sql_dir = make_sql_dir(tmp_path, TWO_MIGRATIONS)

    await migrate.run(["--sql-dir", str(sql_dir)])
    await migrate.run(["status", "--sql-dir", str(sql_dir)])

    captured = capsys.readouterr()
    assert cli_env not in captured.out + captured.err
    assert DSN is not None and DSN not in captured.out + captured.err


async def test_concurrent_migrators_wait_for_the_advisory_lock(
    cli_env: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert DSN is not None
    sql_dir = make_sql_dir(tmp_path, TWO_MIGRATIONS)
    holder = await asyncpg.connect(DSN)
    try:
        await holder.execute("SELECT pg_advisory_lock($1)", migrate.LOCK_KEY)
        blocked = asyncio.create_task(migrate.run(["--sql-dir", str(sql_dir)]))
        await asyncio.sleep(0.5)
        assert not blocked.done(), "migrator must wait while another one holds the lock"
        await holder.execute("SELECT pg_advisory_unlock($1)", migrate.LOCK_KEY)
        await asyncio.wait_for(blocked, timeout=10)
    finally:
        await holder.close()

    assert "applied: 001, 002" in capsys.readouterr().out
