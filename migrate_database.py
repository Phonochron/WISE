"""Prepare PostgreSQL for WISE AI, optionally copying an existing SQLite database."""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from psycopg import connect, sql

from wise_ai.config import is_postgres_url
from wise_ai.data_store import TEAM_SCHEMA_LOCK, initialize_postgres


TABLES = (
    "dataset_imports", "product_records", "recommendation_reviews", "review_events",
    "product_outcomes", "outcome_events", "users", "signup_requests",
    "import_model_versions", "model_evaluations", "team_invites", "team_profiles",
)
IDENTITY_TABLES = {
    "dataset_imports", "review_events", "outcome_events", "users", "signup_requests", "model_evaluations",
}


def copy_sqlite(source_path: Path, target) -> None:
    with closing(sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        existing = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not set(TABLES).intersection(existing):
            raise ValueError("Source has no WISE AI tables")
        tables = sql.SQL(", ").join(map(sql.Identifier, TABLES))
        target.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(tables))
        for table in TABLES:
            query = sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table))
            if target.execute(query).fetchone():
                raise ValueError("SQLite migration requires an empty PostgreSQL database")
        with target.cursor() as cursor:
            for table in TABLES:
                if table not in existing:
                    continue
                rows = source.execute(f'SELECT * FROM "{table}"')
                columns = [column[0] for column in rows.description]
                names = sql.SQL(", ").join(map(sql.Identifier, columns))
                table_name = sql.Identifier(table)
                insert = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    table_name, names, sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                )
                while batch := rows.fetchmany(500):
                    cursor.executemany(insert, batch)
                if table in IDENTITY_TABLES:
                    next_id = cursor.execute(
                        sql.SQL("SELECT COALESCE(MAX(id), 0) + 1 FROM {}").format(table_name)
                    ).fetchone()[0]
                    cursor.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN id RESTART WITH {}").format(
                        table_name, sql.Literal(next_id),
                    ))


def prepare_database(database_url: str, source_path: Path | None = None) -> None:
    with connect(database_url, prepare_threshold=None) as target:
        target.execute("SELECT pg_advisory_xact_lock(%s)", (TEAM_SCHEMA_LOCK,))
        initialize_postgres(target)
        if source_path is not None:
            copy_sqlite(source_path, target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-sqlite", type=Path, help="Copy a SQLite database into empty PostgreSQL tables")
    args = parser.parse_args()
    database_url = os.getenv("WISE_DATABASE_URL", "")
    if not is_postgres_url(database_url):
        parser.error("Set WISE_DATABASE_URL to the PostgreSQL connection URL")
    try:
        prepare_database(database_url, args.from_sqlite)
    except (ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    print("PostgreSQL WISE AI siap.")


if __name__ == "__main__":
    main()
