"""Versioned SQLite schema migrations for the local capture database."""

from __future__ import annotations

TARGET_VERSION = 6

SESSIONS_TABLE = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY NOT NULL, at_ms INTEGER NOT NULL, source TEXT NOT NULL, fps INTEGER NOT NULL
)
"""
EVENTS_TABLE = """
CREATE TABLE events (
    id INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL
)
"""
OBSERVATIONS_TABLE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY, session TEXT NOT NULL REFERENCES sessions(id),
    display TEXT NOT NULL, image TEXT UNIQUE,
    start_ms INTEGER NOT NULL CHECK (typeof(start_ms) = 'integer'),
    end_ms INTEGER NOT NULL CHECK (typeof(end_ms) = 'integer' AND end_ms >= start_ms),
    width INTEGER CHECK (width IS NULL OR (typeof(width) = 'integer' AND width > 0)),
    height INTEGER CHECK (height IS NULL OR (typeof(height) = 'integer' AND height > 0)),
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '{{}}', error TEXT NOT NULL DEFAULT '',
    elapsed_ms REAL, app_name TEXT, window_title TEXT, ui_text TEXT,
    trigger_kind TEXT CHECK (trigger_kind IN ('window_change','click','input_idle','scroll_idle','idle','timer')),
    ocr_decision TEXT CHECK (ocr_decision IN ('run','skip')),
    capture_level TEXT NOT NULL DEFAULT 'content'
        CHECK (capture_level IN ('deny','usage','title','content')),
    media_state TEXT NOT NULL DEFAULT 'available'
        CHECK (media_state IN ('available','not_saved','expired','purged','unavailable')),
    redaction_version INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(redaction_version) = 'integer' AND redaction_version >= 0),
    policy_revision INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(policy_revision) = 'integer' AND policy_revision >= 0),
    CHECK (
        (image IS NULL AND width IS NULL AND height IS NULL)
        OR (image IS NOT NULL AND width IS NOT NULL AND height IS NOT NULL AND width > 0 AND height > 0)
    )
)
"""
INDEX_STATEMENTS = (
    "CREATE INDEX observations_start ON observations(start_ms, id)",
    "CREATE INDEX observations_app_start ON observations(app_name, start_ms, id)",
)
OPTIMIZATION_INDEXES = (
    "CREATE INDEX IF NOT EXISTS events_kind_at ON events(kind, at_ms, id)",
    "CREATE INDEX IF NOT EXISTS events_at ON events(at_ms, id)",
    "CREATE INDEX IF NOT EXISTS observations_session_display_start "
    "ON observations(session, display, start_ms, id)",
)
FTS_STATEMENT = """
CREATE VIRTUAL TABLE observations_fts USING fts5(
    app_name, window_title, ui_text, text, content='observations', content_rowid='id', tokenize='trigram'
)
"""
MEDIA_ASSETS_TABLE = """
CREATE TABLE IF NOT EXISTS media_assets (
    id INTEGER PRIMARY KEY,
    observation_id INTEGER REFERENCES observations(id) ON DELETE SET NULL,
    relative_path TEXT NOT NULL UNIQUE,
    created_ms INTEGER NOT NULL CHECK (typeof(created_ms) = 'integer'),
    bytes INTEGER NOT NULL CHECK (typeof(bytes) = 'integer' AND bytes >= 0),
    key_id TEXT,
    state TEXT NOT NULL DEFAULT 'available'
        CHECK (state IN ('available', 'expired', 'missing'))
)
"""
MEDIA_ASSETS_INDEX = (
    "CREATE INDEX IF NOT EXISTS media_assets_state_created ON media_assets(state, created_ms, id)"
)
TRIGGER_STATEMENTS = (
    """CREATE TRIGGER observations_insert AFTER INSERT ON observations BEGIN
    INSERT INTO observations_fts(rowid, app_name, window_title, ui_text, text)
    VALUES (new.id, new.app_name, new.window_title, new.ui_text, new.text);
END""",
    """CREATE TRIGGER observations_delete AFTER DELETE ON observations BEGIN
    INSERT INTO observations_fts(observations_fts, rowid, app_name, window_title, ui_text, text)
    VALUES ('delete', old.id, old.app_name, old.window_title, old.ui_text, old.text);
END""",
    """CREATE TRIGGER observations_update
    AFTER UPDATE OF app_name, window_title, ui_text, text ON observations
    WHEN old.app_name IS NOT new.app_name
      OR old.window_title IS NOT new.window_title
      OR old.ui_text IS NOT new.ui_text
      OR old.text IS NOT new.text
    BEGIN
    INSERT INTO observations_fts(observations_fts, rowid, app_name, window_title, ui_text, text)
    VALUES ('delete', old.id, old.app_name, old.window_title, old.ui_text, old.text);
    INSERT INTO observations_fts(rowid, app_name, window_title, ui_text, text)
    VALUES (new.id, new.app_name, new.window_title, new.ui_text, new.text);
END""",
)

LEGACY_OBSERVATION_COLUMNS = (
    "id", "session", "display", "image", "start_ms", "end_ms", "width", "height",
    "status", "attempts", "text", "result", "error", "elapsed_ms",
)
V2_METADATA_COLUMNS = ("app_name", "window_title", "ui_text", "trigger_kind", "ocr_decision")


def _join(statements):
    return ";\n".join(statements) + ";"


AGENT_GRANTS = """
CREATE TABLE IF NOT EXISTS agent_grants (
    agent_id TEXT PRIMARY KEY, display_name TEXT NOT NULL, client_type TEXT NOT NULL,
    credential_ref TEXT NOT NULL UNIQUE, status TEXT NOT NULL CHECK(status IN ('active','revoked')),
    revision INTEGER NOT NULL DEFAULT 1, scope_json TEXT NOT NULL,
    created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL, revoked_ms INTEGER, last_used_ms INTEGER
)
"""

ACCESS_AUDIT_TABLE = """
CREATE TABLE IF NOT EXISTS access_audit (
    request_id TEXT PRIMARY KEY,
    agent_id TEXT,
    agent_name TEXT,
    at_ms INTEGER NOT NULL CHECK (typeof(at_ms) = 'integer'),
    tool TEXT NOT NULL,
    requested_start_ms INTEGER,
    requested_end_ms INTEGER,
    effective_start_ms INTEGER,
    effective_end_ms INTEGER,
    returned_items INTEGER NOT NULL DEFAULT 0 CHECK (returned_items >= 0),
    returned_lines INTEGER NOT NULL DEFAULT 0 CHECK (returned_lines >= 0),
    returned_chars INTEGER NOT NULL DEFAULT 0 CHECK (returned_chars >= 0),
    response_bytes INTEGER NOT NULL DEFAULT 0 CHECK (response_bytes >= 0),
    status TEXT NOT NULL CHECK (
        status IN ('in_progress', 'ok', 'denied', 'error', 'cancelled', 'interrupted')
    ),
    error_code TEXT,
    duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0)
)
"""
ACCESS_AUDIT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS access_audit_agent_time ON access_audit(agent_id, at_ms DESC)",
    "CREATE INDEX IF NOT EXISTS access_audit_time ON access_audit(at_ms DESC, request_id DESC)",
)
MAINTENANCE_JOBS_TABLE = """
CREATE TABLE IF NOT EXISTS maintenance_jobs (
    job_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'completed', 'partial', 'failed')),
    scope TEXT CHECK (scope IS NULL OR scope IN ('last_hour', 'today', 'all')),
    timezone TEXT,
    cutoff_ms INTEGER,
    start_ms INTEGER,
    end_ms INTEGER,
    phase TEXT,
    started_ms INTEGER NOT NULL CHECK (typeof(started_ms) = 'integer'),
    finished_ms INTEGER,
    error_code TEXT,
    result_json TEXT
)
"""
MAINTENANCE_JOBS_INDEX = (
    "CREATE INDEX IF NOT EXISTS maintenance_jobs_state_started ON maintenance_jobs(state, started_ms)"
)

FRESH_SCHEMA = (
    "BEGIN IMMEDIATE;\n"
    + AGENT_GRANTS.strip() + ";\n"
    + ACCESS_AUDIT_TABLE.strip() + ";\n"
    + _join(ACCESS_AUDIT_INDEXES) + "\n"
    + MAINTENANCE_JOBS_TABLE.strip() + ";\n"
    + MAINTENANCE_JOBS_INDEX + ";\n"
    + SESSIONS_TABLE.strip() + ";\n"
    + EVENTS_TABLE.strip() + ";\n"
    + OBSERVATIONS_TABLE.format(name="observations").strip() + ";\n"
    + _join(INDEX_STATEMENTS) + "\n"
    + _join(OPTIMIZATION_INDEXES) + "\n"
    + FTS_STATEMENT.strip() + ";\n"
    + _join(trigger.strip() for trigger in TRIGGER_STATEMENTS) + "\n"
    + MEDIA_ASSETS_TABLE.strip() + ";\n"
    + MEDIA_ASSETS_INDEX + ";\n"
    + f"PRAGMA user_version={TARGET_VERSION};\nCOMMIT;\n"
)


def _copy_v2_rows(connection):
    old_columns = (
        "id, session, display, image, start_ms, end_ms, width, height, status, attempts, "
        "text, result, error, elapsed_ms, app_name, window_title, ui_text, trigger_kind, ocr_decision"
    )
    connection.execute(
        f"INSERT INTO observations_v3 ({old_columns}, capture_level, media_state, redaction_version, policy_revision) "
        f"SELECT {old_columns}, 'content', 'available', 0, 0 FROM observations"
    )


def migrate_v2_to_v3(connection):
    """Rebuild the observations table in a transaction without dropping any row."""

    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("PRAGMA ignore_check_constraints=ON")
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            old_count = connection.execute("SELECT count(*) FROM observations").fetchone()[0]
            old_ids = {row[0] for row in connection.execute("SELECT id FROM observations")}
            for name in ("observations_insert", "observations_delete", "observations_update"):
                connection.execute(f"DROP TRIGGER IF EXISTS {name}")
            connection.execute("DROP TABLE IF EXISTS observations_fts")
            connection.execute(OBSERVATIONS_TABLE.format(name="observations_v3"))
            _copy_v2_rows(connection)
            new_count = connection.execute("SELECT count(*) FROM observations_v3").fetchone()[0]
            new_ids = {row[0] for row in connection.execute("SELECT id FROM observations_v3")}
            if new_count != old_count or new_ids != old_ids:
                raise RuntimeError("Observation row count mismatch during v3 migration")
            connection.execute("DROP TABLE observations")
            connection.execute("ALTER TABLE observations_v3 RENAME TO observations")
            for statement in INDEX_STATEMENTS:
                connection.execute(statement)
            connection.execute(FTS_STATEMENT)
            for trigger in TRIGGER_STATEMENTS:
                connection.execute(trigger)
            connection.execute(MEDIA_ASSETS_TABLE)
            connection.execute(MEDIA_ASSETS_INDEX)
            connection.execute("INSERT INTO observations_fts(observations_fts) VALUES ('rebuild')")
            if [row[0] for row in connection.execute("PRAGMA integrity_check")] != ["ok"]:
                raise RuntimeError("V3 migration failed integrity_check")
            connection.execute("PRAGMA user_version=3")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.execute("PRAGMA ignore_check_constraints=OFF")
        connection.execute("PRAGMA foreign_keys=ON")


def ensure_media_assets(connection):
    """Add the media lifecycle table to an existing v3 database without rebuilding it."""

    connection.execute(MEDIA_ASSETS_TABLE)
    connection.execute(MEDIA_ASSETS_INDEX)


def ensure_v4_v5_tables(connection):
    """Create the additive v4/v5 tables without rebuilding existing data."""

    connection.execute(AGENT_GRANTS)
    ensure_media_assets(connection)
    connection.execute(ACCESS_AUDIT_TABLE)
    for statement in ACCESS_AUDIT_INDEXES:
        connection.execute(statement)
    connection.execute(MAINTENANCE_JOBS_TABLE)
    connection.execute(MAINTENANCE_JOBS_INDEX)


def ensure_v6_optimizations(connection):
    """Add query indexes and replace the full-table FTS update trigger."""

    for statement in OPTIMIZATION_INDEXES:
        connection.execute(statement)
    connection.execute("DROP TRIGGER IF EXISTS observations_update")
    connection.execute(TRIGGER_STATEMENTS[2])


def migrate(connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == 2:
        migrate_v2_to_v3(connection)
        version = 3
    if version in (3, 4, 5, TARGET_VERSION):
        ensure_v4_v5_tables(connection)
        ensure_v6_optimizations(connection)
        connection.execute(f"PRAGMA user_version={TARGET_VERSION}")
        connection.commit()
        return
    raise ValueError(f"Unsupported storage schema version: {version}")
