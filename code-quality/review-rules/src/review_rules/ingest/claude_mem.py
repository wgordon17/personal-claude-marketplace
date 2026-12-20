"""claude-mem SQLite ingest adapter."""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from review_rules import db
from review_rules.ingest.common import (
    CC_NOISE_RE,
    IngestStats,
    RepoResolver,
    get_watermark,
    ingest_event,
    iter_archive_paths,
    open_readonly_sqlite,
    set_file_state,
)
from review_rules.paths import StoreInsecure
from review_rules.redact import strip_system_reminders

CLAUDE_MEM_NOISE_RE = re.compile(
    r"^\s*(?:Watchdog tick|Swarm Phase|What is 2 \+ 2\?|Generate a title|"
    r"You write concise git commit)"
)

_PROMPTS_SQL = """
SELECT up.id, up.content_session_id, up.prompt_text, up.created_at
FROM user_prompts up
LEFT JOIN sdk_sessions s ON up.content_session_id = s.content_session_id
WHERE up.id > ?
ORDER BY up.id
"""


def _resolve_claude_mem_dbs(
    config: dict[str, Any],
    cli_roots: Sequence[Path],
) -> list[tuple[Path, bool]]:
    if cli_roots:
        out: list[tuple[Path, bool]] = []
        for root in cli_roots:
            abs_root = Path(os.path.abspath(os.path.expanduser(str(root))))
            candidate = abs_root / "claude-mem.db" if abs_root.is_dir() else abs_root
            if candidate.exists():
                out.append((candidate, False))
        return out

    dbs: list[tuple[Path, bool]] = [
        (p, True) for p in iter_archive_paths(config, (), "claude-mem/claude-mem.db")
    ]
    live = Path.home() / ".claude-mem" / "claude-mem.db"
    if live.exists():
        dbs.append((live, False))
    return dbs


def ingest_claude_mem(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any],
    roots: Sequence[Path] = (),
    since: str | None = None,
    resolver: RepoResolver | None = None,
) -> IngestStats:
    """Ingest user_prompts from claude-mem SQLite databases incrementally."""
    _ = since, resolver
    stats = IngestStats(source="claude_mem")

    for db_path, immutable in _resolve_claude_mem_dbs(config, roots):
        try:
            src_conn = open_readonly_sqlite(db_path, immutable=immutable, retries=2)
        except (OSError, sqlite3.Error, StoreInsecure):
            continue

        try:
            raw_wm = get_watermark(conn, str(db_path))
            last_id = int(raw_wm) if raw_wm and raw_wm.isdigit() else 0
            rows = src_conn.execute(_PROMPTS_SQL, (last_id,)).fetchall()
        except sqlite3.Error:
            continue
        finally:
            src_conn.close()

        stats.files += 1
        max_id = last_id

        with db.transaction(conn):
            for row in rows:
                stats.read += 1
                stats.maybe_report_progress()
                row_id = int(row["id"])
                if row_id > max_id:
                    max_id = row_id

                raw_text = row["prompt_text"]
                if not isinstance(raw_text, str):
                    continue
                cleaned = strip_system_reminders(raw_text)
                if not cleaned.strip():
                    continue
                if CC_NOISE_RE.search(cleaned) is not None:
                    continue
                if CLAUDE_MEM_NOISE_RE.search(cleaned) is not None:
                    continue

                kind = "slash" if cleaned.startswith("/") else "prompt"
                session_id = row["content_session_id"]
                native_id = f"{session_id}:{row_id}" if session_id else str(row_id)
                ingest_event(
                    conn,
                    {
                        "source": "claude_mem",
                        "native_id": native_id,
                        "session_id": session_id,
                        "ts": row["created_at"],
                        "cwd": None,
                        "repo": None,
                        "branch": None,
                        "author_class": "owner",
                        "kind": kind,
                        "text": cleaned,
                    },
                    stats=stats,
                )

            set_file_state(
                conn,
                path=str(db_path),
                source="claude_mem",
                watermark=str(max_id),
            )

    return stats
