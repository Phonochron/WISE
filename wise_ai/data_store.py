"""Storage for analyzed imports and their history."""

import json
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

import pandas as pd

from .config import is_postgres_url


SQLITE_TIMESTAMP = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
POSTGRES_TIMESTAMP = """to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"')"""


def _connect(database_path: str | Path):
    if is_postgres_url(database_path):
        from psycopg import connect
        from psycopg.rows import dict_row

        return connect(database_path, autocommit=True, row_factory=dict_row, prepare_threshold=None)
    path = Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


_request_connections = ContextVar("wise_request_connections", default=None)


@contextmanager
def request_database_scope():
    """Share PostgreSQL connections within one request and always close them afterward."""
    connections = {}
    token = _request_connections.set(connections)
    try:
        yield
    finally:
        _request_connections.reset(token)
        for connection in connections.values():
            connection.close()


@contextmanager
def _connection(database_path: str | Path):
    connections = _request_connections.get()
    if connections is None or not is_postgres_url(database_path):
        with closing(_connect(database_path)) as connection:
            yield connection
        return
    if database_path not in connections:
        connections[database_path] = _connect(database_path)
    yield connections[database_path]


TEAM_SCHEMA_LOCK = 8472641
TEAM_SCHEMA = """
        CREATE TABLE IF NOT EXISTS team_invites (
            code_hash TEXT PRIMARY KEY,
            branch TEXT NOT NULL,
            expires_at BIGINT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS team_profiles (
            user_id INTEGER PRIMARY KEY REFERENCES users(id),
            full_name TEXT NOT NULL
        );
"""

SCHEMA = """
        CREATE TABLE IF NOT EXISTS dataset_imports (
            id INTEGER PRIMARY KEY,
            filename TEXT NOT NULL,
            imported_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            row_count INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS product_records (
            import_id INTEGER NOT NULL REFERENCES dataset_imports(id),
            row_number INTEGER NOT NULL,
            analyzed_json TEXT NOT NULL,
            PRIMARY KEY (import_id, row_number)
        );
        CREATE TABLE IF NOT EXISTS recommendation_reviews (
            import_id INTEGER NOT NULL,
            row_number INTEGER NOT NULL,
            action_key TEXT NOT NULL,
            status TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            PRIMARY KEY (import_id, row_number, action_key),
            FOREIGN KEY (import_id, row_number) REFERENCES product_records(import_id, row_number)
        );
        CREATE TABLE IF NOT EXISTS review_events (
            id INTEGER PRIMARY KEY,
            import_id INTEGER NOT NULL,
            row_number INTEGER NOT NULL,
            action_key TEXT NOT NULL,
            status TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            changed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            FOREIGN KEY (import_id, row_number) REFERENCES product_records(import_id, row_number)
        );
        CREATE TABLE IF NOT EXISTS product_outcomes (
            import_id INTEGER NOT NULL,
            row_number INTEGER NOT NULL,
            outcome_date TEXT NOT NULL,
            sold_units INTEGER NOT NULL,
            donated_units INTEGER NOT NULL,
            redistributed_units INTEGER NOT NULL,
            wasted_units INTEGER NOT NULL,
            revenue_value REAL,
            waste_value REAL,
            note TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            PRIMARY KEY (import_id, row_number),
            FOREIGN KEY (import_id, row_number) REFERENCES product_records(import_id, row_number)
        );
        CREATE TABLE IF NOT EXISTS outcome_events (
            id INTEGER PRIMARY KEY,
            import_id INTEGER NOT NULL,
            row_number INTEGER NOT NULL,
            outcome_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            FOREIGN KEY (import_id, row_number) REFERENCES product_records(import_id, row_number)
        );
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'branch')),
            branch TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            CHECK((role = 'admin' AND branch IS NULL) OR (role = 'branch' AND branch IS NOT NULL))
        );
        CREATE TABLE IF NOT EXISTS signup_requests (
            id INTEGER PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            branch TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        );
        CREATE TABLE IF NOT EXISTS import_model_versions (
            import_id INTEGER PRIMARY KEY REFERENCES dataset_imports(id),
            artifact_sha256 TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS model_evaluations (
            id INTEGER PRIMARY KEY,
            evaluated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            source_name TEXT NOT NULL,
            artifact_sha256 TEXT NOT NULL,
            evaluation_kind TEXT NOT NULL,
            metrics_json TEXT NOT NULL
        );
    """


def initialize_postgres(connection) -> None:
    """Create the PostgreSQL schema in the caller's transaction."""
    schema = SCHEMA.replace("\n            id INTEGER PRIMARY KEY,", "\n            id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,")
    schema = schema.replace(SQLITE_TIMESTAMP, POSTGRES_TIMESTAMP).replace(" REAL", " DOUBLE PRECISION")
    for statement in (schema + TEAM_SCHEMA).strip().rstrip(";").split(";"):
        connection.execute(statement)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS auth_attempts (
            rate_key TEXT NOT NULL,
            attempted_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS auth_attempts_time ON auth_attempts (attempted_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS auth_attempts_key ON auth_attempts (rate_key)")


def record_auth_attempt(database_url: str, key: str) -> bool:
    with _connection(database_url) as connection, connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
        connection.execute("DELETE FROM auth_attempts WHERE attempted_at <= now() - interval '5 minutes'")
        count = connection.execute("SELECT COUNT(*) AS total FROM auth_attempts WHERE rate_key = %s", (key,))
        if count.fetchone()["total"] >= 10:
            return False
        connection.execute("INSERT INTO auth_attempts (rate_key) VALUES (%s)", (key,))
        return True


def clear_auth_attempts(database_url: str, key: str) -> None:
    with _connection(database_url) as connection, connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
        connection.execute("DELETE FROM auth_attempts WHERE rate_key = %s", (key,))


def _initialize(connection) -> None:
    if isinstance(connection, sqlite3.Connection):
        connection.executescript(SCHEMA + TEAM_SCHEMA)


def _ensure_team_schema(connection) -> None:
    if isinstance(connection, sqlite3.Connection):
        _initialize(connection)
        return
    query = """SELECT to_regclass('team_invites') IS NOT NULL
                      AND to_regclass('team_profiles') IS NOT NULL AS ready"""
    if connection.execute(query).fetchone()["ready"]:
        return
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (TEAM_SCHEMA_LOCK,))
        for statement in TEAM_SCHEMA.strip().rstrip(";").split(";"):
            connection.execute(statement)


def _transaction(connection):
    if isinstance(connection, sqlite3.Connection):
        return connection
    return connection.transaction()


def _statement(connection, sql: str) -> str:
    return sql if isinstance(connection, sqlite3.Connection) else sql.replace("?", "%s")


def _execute(connection, sql: str, parameters: tuple = ()):
    return connection.execute(_statement(connection, sql), parameters)


def _json_field(connection, name: str) -> str:
    if isinstance(connection, sqlite3.Connection):
        return f"json_extract(p.analyzed_json, '$.{name}')"
    return f"(p.analyzed_json::json ->> '{name}')"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def save_analysis(database_path: str | Path, filename: str, analyzed: pd.DataFrame, model_sha256: str | None = None) -> int:
    records = json.loads(analyzed.to_json(orient="records", double_precision=15))
    with _connection(database_path) as connection:
        _initialize(connection)
        with _transaction(connection):
            cursor = _execute(connection,
                "INSERT INTO dataset_imports (filename, row_count) VALUES (?, ?) RETURNING id",
                (filename, len(records)),
            )
            import_id = cursor.fetchone()["id"]
            insert = "INSERT INTO product_records (import_id, row_number, analyzed_json) VALUES (?, ?, ?)"
            with closing(connection.cursor()) as products:
                products.executemany(
                    _statement(connection, insert),
                    ((import_id, index, json.dumps(record, ensure_ascii=False)) for index, record in enumerate(records)),
                )
            if model_sha256 is not None:
                _execute(connection,
                    "INSERT INTO import_model_versions (import_id, artifact_sha256) VALUES (?, ?)",
                    (import_id, model_sha256),
                )
    return import_id


def list_prediction_summaries(database_path: str | Path, branch: str | None = None, limit: int = 12) -> list[dict]:
    """Aggregate scored import batches without loading every product into Python."""
    batches = list_imports(database_path, branch)[:limit]
    if not batches:
        return []
    with _connection(database_path) as connection:
        _initialize(connection)
        batch_ids = tuple(batch["id"] for batch in batches)
        placeholders = ", ".join("?" for _ in batch_ids)
        branch_filter = f" AND {_json_field(connection, 'Branch')} = ?" if branch is not None else ""
        parameters = batch_ids if branch is None else (branch, *batch_ids)
        risk = _json_field(connection, "risk_level")
        probability = _json_field(connection, "waste_proba")
        rows = _execute(connection,
            f"""SELECT i.id AS import_id, versions.artifact_sha256,
                       AVG(CAST({probability} AS DOUBLE PRECISION)) AS average_probability,
                       SUM(CASE WHEN {risk} = 'High' THEN 1 ELSE 0 END) AS high_count,
                       SUM(CASE WHEN {risk} = 'Medium' THEN 1 ELSE 0 END) AS medium_count,
                       SUM(CASE WHEN {risk} = 'Low' THEN 1 ELSE 0 END) AS low_count
                FROM dataset_imports AS i
                LEFT JOIN product_records AS p ON p.import_id = i.id{branch_filter}
                LEFT JOIN import_model_versions AS versions ON versions.import_id = i.id
                WHERE i.id IN ({placeholders})
                GROUP BY i.id, versions.artifact_sha256""",
            parameters,
        ).fetchall()
        summaries = {row["import_id"]: dict(row) for row in rows}
        for batch in batches:
            row = summaries.get(batch["id"], {})
            average = row.get("average_probability")
            high_count = row.get("high_count", 0)
            batch.update({
                "average_probability": round(average, 4) if average is not None else None,
                "high_count": high_count,
                "medium_count": row.get("medium_count", 0),
                "low_count": row.get("low_count", 0),
                "high_rate": round(high_count / batch["row_count"], 4) if batch["row_count"] else 0.0,
                "model_sha256": row.get("artifact_sha256"),
            })
    return batches


def save_model_evaluation(database_path: str | Path, report: dict) -> int:
    with _connection(database_path) as connection:
        _initialize(connection)
        with _transaction(connection):
            cursor = _execute(connection,
                """INSERT INTO model_evaluations (source_name, artifact_sha256, evaluation_kind, metrics_json)
                   VALUES (?, ?, ?, ?) RETURNING id""",
                (report["file"], report["model_sha256"], report["evaluation_kind"],
                 json.dumps(report["metrics"], ensure_ascii=False)),
            )
            return cursor.fetchone()["id"]


def list_model_evaluations(database_path: str | Path, limit: int = 12) -> list[dict]:
    with _connection(database_path) as connection:
        _initialize(connection)
        rows = _execute(connection,
            """SELECT id, evaluated_at, source_name, artifact_sha256, evaluation_kind, metrics_json
               FROM model_evaluations ORDER BY id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [{**dict(row), "metrics": json.loads(row["metrics_json"])} for row in rows]


def list_imports(database_path: str | Path, branch: str | None = None) -> list[dict]:
    with _connection(database_path) as connection:
        _initialize(connection)
        if branch is None:
            rows = _execute(connection,
                "SELECT id, filename, imported_at, row_count FROM dataset_imports ORDER BY id DESC"
            ).fetchall()
        else:
            branch_field = _json_field(connection, "Branch")
            rows = _execute(connection,
                f"""SELECT i.id, i.imported_at,
                          (SELECT COUNT(*) FROM product_records AS p WHERE p.import_id = i.id
                           AND {branch_field} = ?) AS row_count
                   FROM dataset_imports AS i
                   WHERE EXISTS (SELECT 1 FROM product_records AS p WHERE p.import_id = i.id
                                 AND {branch_field} = ?)
                   ORDER BY i.id DESC""",
                (branch, branch),
            ).fetchall()
    return [dict(row) for row in rows]


def _select_active_import(connection):
    return _execute(connection,
        "SELECT id, filename, imported_at, row_count FROM dataset_imports ORDER BY id DESC LIMIT 1"
    ).fetchone()


def get_active_import(database_path: str | Path) -> dict | None:
    with _connection(database_path) as connection:
        _initialize(connection)
        row = _select_active_import(connection)
    return dict(row) if row else None


def get_import(database_path: str | Path, import_id: int) -> dict | None:
    with _connection(database_path) as connection:
        _initialize(connection)
        row = _execute(connection,
            "SELECT id, filename, imported_at, row_count FROM dataset_imports WHERE id = ?",
            (import_id,),
        ).fetchone()
    return dict(row) if row else None


def load_active_batch(database_path: str | Path) -> tuple[dict, pd.DataFrame] | None:
    """Read metadata and analyzed products for the same import ID."""
    with _connection(database_path) as connection:
        _initialize(connection)
        active = _select_active_import(connection)
        if active is None:
            return None
        rows = _execute(connection,
            "SELECT analyzed_json FROM product_records WHERE import_id = ? ORDER BY row_number",
            (active["id"],),
        ).fetchall()
    return dict(active), pd.DataFrame([json.loads(row["analyzed_json"]) for row in rows])


def load_active_analysis(database_path: str | Path) -> pd.DataFrame | None:
    batch = load_active_batch(database_path)
    if batch is None:
        return None
    _, analysis = batch
    return analysis


def get_product_record(database_path: str | Path, import_id: int, row_number: int) -> dict | None:
    with _connection(database_path) as connection:
        _initialize(connection)
        row = _execute(connection,
            """SELECT p.analyzed_json, i.filename, i.imported_at
               FROM product_records AS p
               JOIN dataset_imports AS i ON i.id = p.import_id
               WHERE p.import_id = ? AND p.row_number = ?""",
            (import_id, row_number),
        ).fetchone()
    if row is None:
        return None
    return {"product": json.loads(row["analyzed_json"]), "filename": row["filename"], "imported_at": row["imported_at"]}


def get_product_reviews(database_path: str | Path, import_id: int, row_number: int) -> tuple[dict, list[dict]]:
    with _connection(database_path) as connection:
        _initialize(connection)
        current = _execute(connection,
            "SELECT action_key, status, note, updated_at FROM recommendation_reviews WHERE import_id = ? AND row_number = ?",
            (import_id, row_number),
        ).fetchall()
        history = _execute(connection,
            """SELECT action_key, status, note, changed_at FROM review_events
               WHERE import_id = ? AND row_number = ? ORDER BY id DESC""",
            (import_id, row_number),
        ).fetchall()
    return {row["action_key"]: dict(row) for row in current}, [dict(row) for row in history]


def save_product_review(
    database_path: str | Path, import_id: int, row_number: int,
    action_key: str, status: str, note: str,
) -> None:
    with _connection(database_path) as connection:
        _initialize(connection)
        with _transaction(connection):
            _execute(connection,
                """INSERT INTO recommendation_reviews (import_id, row_number, action_key, status, note)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(import_id, row_number, action_key) DO UPDATE SET
                   status = excluded.status, note = excluded.note,
                   updated_at = ?""",
                (import_id, row_number, action_key, status, note, _utc_now()),
            )
            _execute(connection,
                "INSERT INTO review_events (import_id, row_number, action_key, status, note) VALUES (?, ?, ?, ?, ?)",
                (import_id, row_number, action_key, status, note),
            )


def get_product_outcome(database_path: str | Path, import_id: int, row_number: int) -> tuple[dict | None, list[dict]]:
    with _connection(database_path) as connection:
        _initialize(connection)
        current = _execute(connection,
            "SELECT * FROM product_outcomes WHERE import_id = ? AND row_number = ?",
            (import_id, row_number),
        ).fetchone()
        history = _execute(connection,
            """SELECT outcome_json, recorded_at FROM outcome_events
               WHERE import_id = ? AND row_number = ? ORDER BY id DESC""",
            (import_id, row_number),
        ).fetchall()
    events = [{**json.loads(row["outcome_json"]), "recorded_at": row["recorded_at"]} for row in history]
    return dict(current) if current else None, events


def save_product_outcome(database_path: str | Path, import_id: int, row_number: int, outcome: dict) -> None:
    columns = ("outcome_date", "sold_units", "donated_units", "redistributed_units", "wasted_units", "revenue_value", "waste_value", "note")
    values = tuple(outcome[column] for column in columns)
    with _connection(database_path) as connection:
        _initialize(connection)
        with _transaction(connection):
            _execute(connection,
                """INSERT INTO product_outcomes
                   (import_id, row_number, outcome_date, sold_units, donated_units, redistributed_units,
                    wasted_units, revenue_value, waste_value, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(import_id, row_number) DO UPDATE SET
                   outcome_date = excluded.outcome_date,
                   sold_units = excluded.sold_units, donated_units = excluded.donated_units,
                   redistributed_units = excluded.redistributed_units, wasted_units = excluded.wasted_units,
                   revenue_value = excluded.revenue_value, waste_value = excluded.waste_value,
                   note = excluded.note,
                   updated_at = ?""",
                (import_id, row_number, *values, _utc_now()),
            )
            _execute(connection,
                "INSERT INTO outcome_events (import_id, row_number, outcome_json) VALUES (?, ?, ?)",
                (import_id, row_number, json.dumps(outcome, ensure_ascii=False)),
            )


def list_outcomes(database_path: str | Path, import_id: int, branch: str | None = None) -> tuple[list[dict], int]:
    with _connection(database_path) as connection:
        _initialize(connection)
        rows = _execute(connection,
            """SELECT o.*, p.analyzed_json FROM product_outcomes AS o
               JOIN product_records AS p ON p.import_id = o.import_id AND p.row_number = o.row_number
               WHERE o.import_id = ? ORDER BY o.outcome_date DESC, o.row_number""",
            (import_id,),
        ).fetchall()
        completed_rows = _execute(connection,
            """SELECT p.analyzed_json FROM recommendation_reviews AS r
               JOIN product_records AS p ON p.import_id = r.import_id AND p.row_number = r.row_number
               WHERE r.import_id = ? AND r.status = 'completed'""",
            (import_id,),
        ).fetchall()
    completed = sum(branch is None or json.loads(row["analyzed_json"]).get("Branch") == branch for row in completed_rows)
    result = []
    for row in rows:
        item = dict(row)
        product = json.loads(item.pop("analyzed_json"))
        if branch is not None and product.get("Branch") != branch:
            continue
        item.update({key: product.get(key) for key in ("Product_ID", "Product_Name", "Branch", "Category")})
        result.append(item)
    return result, completed


def save_user(database_path: str | Path, username: str, password_hash: str, role: str, branch: str | None) -> None:
    with _connection(database_path) as connection:
        _initialize(connection)
        with _transaction(connection):
            _execute(connection,
                """INSERT INTO users (username, password_hash, role, branch) VALUES (?, ?, ?, ?)
                   ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash,
                   role=excluded.role, branch=excluded.branch""",
                (username, password_hash, role, branch),
            )


def create_signup_request(database_path: str | Path, username: str, password_hash: str, branch: str) -> bool:
    """Queue a branch account for review; never grant data access here."""
    with _connection(database_path) as connection:
        _initialize(connection)
        with _transaction(connection):
            if _execute(connection, "SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
                return False
            cursor = _execute(connection,
                """INSERT INTO signup_requests (username, password_hash, branch) VALUES (?, ?, ?)
                   ON CONFLICT(username) DO NOTHING""",
                (username, password_hash, branch),
            )
            return cursor.rowcount == 1


def list_signup_requests(database_path: str | Path) -> list[dict]:
    with _connection(database_path) as connection:
        _initialize(connection)
        rows = _execute(connection,
            "SELECT id, username, branch, created_at FROM signup_requests ORDER BY id"
        ).fetchall()
    return [dict(row) for row in rows]


def resolve_signup_request(database_path: str | Path, request_id: int, approve: bool) -> bool:
    """Atomically approve as a branch user or discard a pending request."""
    with _connection(database_path) as connection:
        _initialize(connection)
        with _transaction(connection):
            lock = "" if isinstance(connection, sqlite3.Connection) else " FOR UPDATE"
            row = _execute(connection,
                "SELECT username, password_hash, branch FROM signup_requests WHERE id = ?" + lock, (request_id,)
            ).fetchone()
            if row is None:
                return False
            if approve:
                cursor = _execute(connection,
                    """INSERT INTO users (username, password_hash, role, branch) VALUES (?, ?, 'branch', ?)
                       ON CONFLICT(username) DO NOTHING""",
                    (row["username"], row["password_hash"], row["branch"]),
                )
                if cursor.rowcount != 1:
                    return False
            _execute(connection, "DELETE FROM signup_requests WHERE id = ?", (request_id,))
    return True


def get_user_by_name(database_path: str | Path, username: str) -> dict | None:
    with _connection(database_path) as connection:
        _initialize(connection)
        row = _execute(connection, "SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    return dict(row) if row else None


def get_user_by_id(database_path: str | Path, user_id: int) -> dict | None:
    with _connection(database_path) as connection:
        _initialize(connection)
        row = _execute(connection, "SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def list_users(database_path: str | Path) -> list[dict]:
    """List account metadata without exposing password hashes to templates."""
    with _connection(database_path) as connection:
        _ensure_team_schema(connection)
        rows = _execute(connection,
            "SELECT u.id, u.username, u.role, u.branch, u.created_at, p.full_name FROM users AS u LEFT JOIN team_profiles AS p ON p.user_id = u.id ORDER BY u.role, u.username"
        ).fetchall()
    return [dict(row) for row in rows]


def count_users(database_path: str | Path, role: str | None = None) -> int:
    with _connection(database_path) as connection:
        _initialize(connection)
        if role is None:
            return _execute(connection, "SELECT COUNT(*) AS total FROM users").fetchone()["total"]
        return _execute(connection, "SELECT COUNT(*) AS total FROM users WHERE role = ?", (role,)).fetchone()["total"]



def save_team_invite(database_path: str | Path, code: str, branch: str, expires_at: int) -> None:
    with _connection(database_path) as connection:
        _ensure_team_schema(connection)
        with _transaction(connection):
            _execute(connection, "INSERT INTO team_invites VALUES (?, ?, ?)",
                     (sha256(code.encode()).hexdigest(), branch, expires_at))


class TeamJoinError(ValueError):
    """A team invitation could not be redeemed."""


def join_team(database_path: str | Path, code: str, username: str, full_name: str,
              password_hash: str, now: int) -> int:
    with _connection(database_path) as connection:
        _ensure_team_schema(connection)
        with _transaction(connection):
            invite = _execute(connection,
                "DELETE FROM team_invites WHERE code_hash = ? AND expires_at > ? RETURNING branch",
                (sha256(code.encode()).hexdigest(), now),
            ).fetchone()
            if invite is None:
                raise TeamJoinError("Kode undangan tidak berlaku atau sudah digunakan.")
            user = _execute(connection,
                """INSERT INTO users (username, password_hash, role, branch) VALUES (?, ?, 'branch', ?)
                   ON CONFLICT(username) DO NOTHING RETURNING id""",
                (username, password_hash, invite["branch"]),
            ).fetchone()
            if user is None:
                raise TeamJoinError("Nama pengguna sudah dipakai. Pilih nama pengguna lain.")
            user_id = user["id"]
            _execute(connection, "INSERT INTO team_profiles VALUES (?, ?)", (user_id, full_name))
            return user_id
