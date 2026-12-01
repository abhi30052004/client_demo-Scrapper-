"""SQLite persistence for screenshot capture execution metadata."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .config import ExecutionRecord, JourneyStepResult, sanitize_domain

CREATE_EXECUTIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT PRIMARY KEY,
    domain TEXT,
    website_url TEXT NOT NULL,
    page_title TEXT,
    final_url TEXT,
    execution_timestamp TEXT NOT NULL,
    duration_seconds REAL,
    execution_type TEXT DEFAULT 'capture',
    journey_name TEXT,
    viewport_dimensions TEXT,
    full_page_dimensions TEXT,
    viewport_screenshot_path TEXT,
    full_page_screenshot_path TEXT,
    scroll_screenshot_paths TEXT,
    page_screenshot_paths TEXT,
    journey_screenshot_paths TEXT,
    journey_steps TEXT,
    selected_options TEXT,
    discovered_options TEXT,
    pricing_summary TEXT,
    pages_captured INTEGER,
    load_more_clicks INTEGER,
    metadata_path TEXT,
    status TEXT NOT NULL,
    error_details TEXT
);
"""

MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("domain", "TEXT"),
    ("duration_seconds", "REAL"),
    ("execution_type", "TEXT"),
    ("journey_name", "TEXT"),
    ("viewport_dimensions", "TEXT"),
    ("full_page_dimensions", "TEXT"),
    ("scroll_screenshot_paths", "TEXT"),
    ("page_screenshot_paths", "TEXT"),
    ("journey_screenshot_paths", "TEXT"),
    ("journey_steps", "TEXT"),
    ("selected_options", "TEXT"),
    ("discovered_options", "TEXT"),
    ("pricing_summary", "TEXT"),
    ("pages_captured", "INTEGER"),
    ("load_more_clicks", "INTEGER"),
    ("metadata_path", "TEXT"),
)


def _connect(database_path: Path) -> sqlite3.Connection:
    """Open a SQLite connection with Row factory and busy timeout enabled."""
    database_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(database_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def init_db(database_path: Path) -> None:
    """Initialize the SQLite database schema, WAL mode, and safe column migrations."""
    with closing(_connect(database_path)) as conn, conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute(CREATE_EXECUTIONS_TABLE_SQL)
        existing_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(executions)").fetchall()
        }
        for col_name, col_type in MIGRATION_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE executions ADD COLUMN {col_name} {col_type};")


def check_db_health(database_path: Path) -> bool:
    """Verify actual SQLite connectivity with a lightweight query."""
    try:
        with closing(_connect(database_path)) as conn:
            row = conn.execute("SELECT 1").fetchone()
        return row is not None and row[0] == 1
    except sqlite3.Error:
        return False


def _parse_json_list(raw: str | None) -> list | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else None
    except json.JSONDecodeError:
        return None


def _parse_json_dict(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _parse_journey_steps(raw: str | None) -> list[JourneyStepResult]:
    items = _parse_json_list(raw) or []
    steps: list[JourneyStepResult] = []
    for item in items:
        if isinstance(item, dict):
            try:
                steps.append(JourneyStepResult.model_validate(item))
            except Exception:
                continue
    return steps


def _row_to_record(row: sqlite3.Row) -> ExecutionRecord:
    """Convert a SQLite row into an ExecutionRecord model."""
    keys = row.keys()
    domain = row["domain"] if "domain" in keys and row["domain"] else sanitize_domain(row["website_url"])
    raw_type = row["execution_type"] if "execution_type" in keys and row["execution_type"] else "capture"
    exec_type = "journey" if raw_type == "journey" else "capture"
    return ExecutionRecord(
        execution_id=row["execution_id"],
        domain=domain,
        website_url=row["website_url"],
        page_title=row["page_title"],
        final_url=row["final_url"],
        execution_timestamp=row["execution_timestamp"],
        duration_seconds=row["duration_seconds"] if "duration_seconds" in keys else None,
        execution_type=exec_type,
        journey_name=row["journey_name"] if "journey_name" in keys else None,
        viewport_dimensions=_parse_json_list(row["viewport_dimensions"]) if "viewport_dimensions" in keys else None,
        full_page_dimensions=_parse_json_list(row["full_page_dimensions"]) if "full_page_dimensions" in keys else None,
        viewport_screenshot_path=row["viewport_screenshot_path"],
        full_page_screenshot_path=row["full_page_screenshot_path"],
        scroll_screenshot_paths=_parse_json_list(row["scroll_screenshot_paths"]) or []
        if "scroll_screenshot_paths" in keys
        else [],
        page_screenshot_paths=_parse_json_list(row["page_screenshot_paths"]) or []
        if "page_screenshot_paths" in keys
        else [],
        journey_screenshot_paths=_parse_json_list(row["journey_screenshot_paths"]) or []
        if "journey_screenshot_paths" in keys
        else [],
        journey_steps=_parse_journey_steps(row["journey_steps"]) if "journey_steps" in keys else [],
        selected_options=_parse_json_dict(row["selected_options"]) if "selected_options" in keys else {},
        discovered_options=_parse_json_dict(row["discovered_options"]) if "discovered_options" in keys else {},
        pricing_summary=_parse_json_dict(row["pricing_summary"]) if "pricing_summary" in keys else {},
        pages_captured=row["pages_captured"] if "pages_captured" in keys and row["pages_captured"] is not None else 1,
        load_more_clicks=row["load_more_clicks"] if "load_more_clicks" in keys and row["load_more_clicks"] is not None else 0,
        metadata_path=row["metadata_path"] if "metadata_path" in keys else None,
        status=row["status"],
        error_details=row["error_details"],
    )


def create_execution(database_path: Path, record: ExecutionRecord) -> None:
    """Insert a new execution record into SQLite."""
    with closing(_connect(database_path)) as conn, conn:
        conn.execute(
            """
            INSERT INTO executions (
                execution_id,
                domain,
                website_url,
                page_title,
                final_url,
                execution_timestamp,
                duration_seconds,
                execution_type,
                journey_name,
                viewport_dimensions,
                full_page_dimensions,
                viewport_screenshot_path,
                full_page_screenshot_path,
                scroll_screenshot_paths,
                page_screenshot_paths,
                journey_screenshot_paths,
                journey_steps,
                selected_options,
                discovered_options,
                pricing_summary,
                pages_captured,
                load_more_clicks,
                metadata_path,
                status,
                error_details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.execution_id,
                record.domain,
                record.website_url,
                record.page_title,
                record.final_url,
                record.execution_timestamp,
                record.duration_seconds,
                record.execution_type,
                record.journey_name,
                json.dumps(record.viewport_dimensions) if record.viewport_dimensions else None,
                json.dumps(record.full_page_dimensions) if record.full_page_dimensions else None,
                record.viewport_screenshot_path,
                record.full_page_screenshot_path,
                json.dumps(record.scroll_screenshot_paths),
                json.dumps(record.page_screenshot_paths),
                json.dumps(record.journey_screenshot_paths),
                json.dumps([step.model_dump() for step in record.journey_steps]),
                json.dumps(record.selected_options),
                json.dumps(record.discovered_options),
                json.dumps(record.pricing_summary),
                record.pages_captured,
                record.load_more_clicks,
                record.metadata_path,
                record.status,
                record.error_details,
            ),
        )


def update_execution(database_path: Path, record: ExecutionRecord) -> None:
    """Update an existing execution record in SQLite."""
    with closing(_connect(database_path)) as conn, conn:
        conn.execute(
            """
            UPDATE executions
            SET domain = ?,
                page_title = ?,
                final_url = ?,
                duration_seconds = ?,
                execution_type = ?,
                journey_name = ?,
                viewport_dimensions = ?,
                full_page_dimensions = ?,
                viewport_screenshot_path = ?,
                full_page_screenshot_path = ?,
                scroll_screenshot_paths = ?,
                page_screenshot_paths = ?,
                journey_screenshot_paths = ?,
                journey_steps = ?,
                selected_options = ?,
                discovered_options = ?,
                pricing_summary = ?,
                pages_captured = ?,
                load_more_clicks = ?,
                metadata_path = ?,
                status = ?,
                error_details = ?
            WHERE execution_id = ?
            """,
            (
                record.domain,
                record.page_title,
                record.final_url,
                record.duration_seconds,
                record.execution_type,
                record.journey_name,
                json.dumps(record.viewport_dimensions) if record.viewport_dimensions else None,
                json.dumps(record.full_page_dimensions) if record.full_page_dimensions else None,
                record.viewport_screenshot_path,
                record.full_page_screenshot_path,
                json.dumps(record.scroll_screenshot_paths),
                json.dumps(record.page_screenshot_paths),
                json.dumps(record.journey_screenshot_paths),
                json.dumps([step.model_dump() for step in record.journey_steps]),
                json.dumps(record.selected_options),
                json.dumps(record.discovered_options),
                json.dumps(record.pricing_summary),
                record.pages_captured,
                record.load_more_clicks,
                record.metadata_path,
                record.status,
                record.error_details,
                record.execution_id,
            ),
        )


def get_execution(database_path: Path, execution_id: str) -> ExecutionRecord | None:
    """Fetch a single execution record by ID."""
    with closing(_connect(database_path)) as conn:
        row = conn.execute(
            "SELECT * FROM executions WHERE execution_id = ?",
            (execution_id,),
        ).fetchone()
    return _row_to_record(row) if row is not None else None


def list_executions(database_path: Path, limit: int = 50, offset: int = 0) -> list[ExecutionRecord]:
    """List execution records ordered by most recent timestamp first."""
    with closing(_connect(database_path)) as conn:
        rows = conn.execute(
            """
            SELECT * FROM executions
            ORDER BY execution_timestamp DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return [_row_to_record(row) for row in rows]


def clear_executions(database_path: Path) -> tuple[int, list[ExecutionRecord]]:
    """Delete all non-active execution records, preserving pending/running captures."""
    with closing(_connect(database_path)) as conn, conn:
        active_rows = conn.execute(
            "SELECT * FROM executions WHERE status IN ('pending', 'running')"
        ).fetchall()
        cur = conn.execute(
            "DELETE FROM executions WHERE status NOT IN ('pending', 'running')"
        )
        return (cur.rowcount or 0), [_row_to_record(r) for r in active_rows]


def delete_execution(database_path: Path, execution_id: str) -> bool:
    """Delete a single non-active execution record by ID."""
    with closing(_connect(database_path)) as conn, conn:
        cur = conn.execute(
            "DELETE FROM executions WHERE execution_id = ? AND status NOT IN ('pending', 'running')",
            (execution_id,),
        )
        return (cur.rowcount or 0) > 0


def get_website_aggregates(database_path: Path) -> list[dict[str, object]]:
    """Return SQLite-aggregated capture counts per website_url/domain without row limits."""
    with closing(_connect(database_path)) as conn:
        rows = conn.execute(
            """
            SELECT
                domain,
                website_url,
                COUNT(*) AS total_captures,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_captures,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_captures,
                MAX(execution_timestamp) AS latest_timestamp
            FROM executions
            GROUP BY COALESCE(domain, website_url)
            ORDER BY latest_timestamp DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def list_all_executions(database_path: Path) -> list[ExecutionRecord]:
    """Return all execution records ordered by most recent timestamp first."""
    with closing(_connect(database_path)) as conn:
        rows = conn.execute(
            "SELECT * FROM executions ORDER BY execution_timestamp DESC"
        ).fetchall()
    return [_row_to_record(row) for row in rows]
