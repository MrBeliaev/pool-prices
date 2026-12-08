import argparse
import asyncio
import sys
from pathlib import Path

import asyncpg
from pydantic_settings import BaseSettings, SettingsConfigDict

LOCK_KEY = 0x706F6F6C  # arbitrary constant: only one migrator at a time

CREATE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version    TEXT PRIMARY KEY,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
"""


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str


def migration_files(sql_dir: Path) -> list[tuple[str, Path]]:
    files = sorted((sql_dir / "migrations").glob("*.sql"))
    versions = [path.name.split("_", 1)[0] for path in files]
    if len(set(versions)) != len(versions):
        raise SystemExit(f"duplicate migration versions in {sql_dir / 'migrations'}")
    return list(zip(versions, files, strict=True))


async def applied_versions(conn: asyncpg.Connection) -> set[str]:
    rows = await conn.fetch("SELECT version FROM schema_migrations")
    return {row["version"] for row in rows}


async def upgrade(conn: asyncpg.Connection, sql_dir: Path) -> list[str]:
    done = await applied_versions(conn)
    applied: list[str] = []
    for version, path in migration_files(sql_dir):
        if version in done:
            continue
        async with conn.transaction():
            await conn.execute(path.read_text())
            await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", version)
        applied.append(version)
    return applied


async def init(conn: asyncpg.Connection, sql_dir: Path) -> None:
    if await conn.fetchval("SELECT to_regclass('dexes')") is not None:
        raise SystemExit("database already has tables: use `mark` and then upgrade")
    async with conn.transaction():
        await conn.execute((sql_dir / "schema.sql").read_text())
        await mark(conn, [version for version, _ in migration_files(sql_dir)])


async def mark(conn: asyncpg.Connection, versions: list[str]) -> None:
    await conn.executemany(
        "INSERT INTO schema_migrations (version) VALUES ($1) ON CONFLICT DO NOTHING",
        [(version,) for version in versions],
    )


async def run(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m pool_prices.migrate")
    parser.add_argument(
        "command", nargs="?", default="upgrade", choices=["upgrade", "init", "mark", "status"]
    )
    parser.add_argument("versions", nargs="*")
    parser.add_argument("--sql-dir", type=Path, default=Path("sql"))
    args = parser.parse_args(argv)

    conn = await asyncpg.connect(DatabaseSettings().database_url)
    try:
        await conn.execute(CREATE_TABLE_SQL)
        await conn.execute("SELECT pg_advisory_lock($1)", LOCK_KEY)
        if args.command == "init":
            await init(conn, args.sql_dir)
            print("initialized from schema.sql")
        elif args.command == "mark":
            if not args.versions:
                raise SystemExit("mark: give at least one version, e.g. `mark 001 002`")
            await mark(conn, args.versions)
            print("marked:", ", ".join(args.versions))
        elif args.command == "status":
            done = await applied_versions(conn)
            for version, path in migration_files(args.sql_dir):
                print(f"{'applied' if version in done else 'pending'}  {path.name}")
        else:
            applied = await upgrade(conn, args.sql_dir)
            print("applied:", ", ".join(applied) if applied else "nothing to do")
    finally:
        await conn.close()  # also releases the advisory lock


def main() -> None:
    try:
        asyncio.run(run())
    except asyncpg.PostgresError as error:
        sys.exit(f"migration failed: {type(error).__name__}: {error}")


if __name__ == "__main__":
    main()
