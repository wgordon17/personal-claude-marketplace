"""T3 SQLite statev2.sqlite ingest adapter."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from review_rules import db
from review_rules.ingest.common import (
    IngestStats,
    RepoResolver,
    get_watermark,
    ingest_event,
    normalize_branch,
    open_readonly_sqlite,
    set_file_state,
)
from review_rules.paths import StoreInsecure

_PROVIDER_THREADS_SQL = """
SELECT thread_id,
       json_extract(payload_json, '$.nativeThreadRef.nativeId') AS session_id
FROM orchestration_v2_projection_provider_threads
WHERE provider LIKE 'claudeAgent%'
  AND thread_id IS NOT NULL
  AND json_extract(payload_json, '$.nativeThreadRef.nativeId') IS NOT NULL
"""

_MESSAGES_SQL = """
SELECT m.message_id, m.thread_id, m.created_at,
       json_extract(m.payload_json, '$.text') AS text,
       json_extract(t.payload_json, '$.branch') AS branch,
       json_extract(t.payload_json, '$.worktreePath') AS worktree_path,
       p.workspace_root,
       json_extract(t.payload_json, '$.pullRequests[#-1].url') AS pr_url
FROM orchestration_v2_projection_threads t
LEFT JOIN projection_projects p ON p.project_id = t.project_id
CROSS JOIN orchestration_v2_projection_messages m
  ON m.thread_id = t.thread_id AND m.created_at >= :watermark
WHERE COALESCE(json_extract(t.payload_json, '$.lineage.relationshipToParent'), '') != 'subagent'
  AND m.role = 'user' AND m.streaming = 0
  AND json_extract(m.payload_json, '$.createdBy') = 'user'
  AND json_extract(m.payload_json, '$.creationSource') IN ('web', 'mobile')
ORDER BY m.created_at, m.message_id
"""

_STREAMING_FLOOR_SQL = """
SELECT MIN(m.created_at) AS min_ts
FROM orchestration_v2_projection_threads t
CROSS JOIN orchestration_v2_projection_messages m
  ON m.thread_id = t.thread_id AND m.created_at >= :watermark
WHERE COALESCE(json_extract(t.payload_json, '$.lineage.relationshipToParent'), '') != 'subagent'
  AND m.role = 'user' AND m.streaming = 1
  AND json_extract(m.payload_json, '$.createdBy') = 'user'
  AND json_extract(m.payload_json, '$.creationSource') IN ('web', 'mobile')
"""

_THREAD_PRS_SQL = """
SELECT thread_id,
       json_extract(payload_json, '$.pullRequests[#-1].url') AS pr_url
FROM orchestration_v2_projection_threads
WHERE COALESCE(json_extract(payload_json, '$.lineage.relationshipToParent'), '') != 'subagent'
  AND json_extract(payload_json, '$.pullRequests[#-1].url') IS NOT NULL
"""


def _resolve_t3_db_paths(cli_roots: Sequence[Path]) -> list[Path]:
    if not cli_roots:
        default_path = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
        return [default_path] if default_path.exists() else []
    out: list[Path] = []
    for root in cli_roots:
        abs_root = Path(os.path.abspath(os.path.expanduser(str(root))))
        candidate = abs_root / "statev2.sqlite" if abs_root.is_dir() else abs_root
        if candidate.exists():
            out.append(candidate)
    return out


def _safe_cwd(worktree_path: Any, workspace_root: Any) -> str | None:
    wt = worktree_path if isinstance(worktree_path, str) else None
    ws = workspace_root if isinstance(workspace_root, str) else None
    if wt and "\x00" not in wt:
        try:
            if os.path.isdir(wt):
                return wt
        except OSError:
            pass
    return ws or wt


@dataclass(frozen=True)
class _T3Snapshot:
    provider_rows: list[sqlite3.Row]
    msg_rows: list[sqlite3.Row]
    thread_pr_rows: list[sqlite3.Row]
    min_streaming_ts: str | None


def _read_t3_snapshot(db_path: Path, watermark: str) -> _T3Snapshot | None:
    """Read T3 projection tables in one read transaction with locked/busy retries."""
    for attempt in range(1, 4):
        src_conn: sqlite3.Connection | None = None
        try:
            src_conn = open_readonly_sqlite(db_path, immutable=False, retries=1)
            src_conn.execute("BEGIN")
            provider_rows = src_conn.execute(_PROVIDER_THREADS_SQL).fetchall()
            msg_rows = src_conn.execute(_MESSAGES_SQL, {"watermark": watermark}).fetchall()
            thread_pr_rows = src_conn.execute(_THREAD_PRS_SQL).fetchall()
            floor_row = src_conn.execute(_STREAMING_FLOOR_SQL, {"watermark": watermark}).fetchone()
            min_streaming_ts = (
                str(floor_row["min_ts"])
                if floor_row is not None and floor_row["min_ts"] is not None
                else None
            )
            return _T3Snapshot(
                provider_rows=provider_rows,
                msg_rows=msg_rows,
                thread_pr_rows=thread_pr_rows,
                min_streaming_ts=min_streaming_ts,
            )
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt < 3:
                time.sleep(0.05 * attempt)
                continue
            print(f"[t3] skipping locked/unreadable {db_path}: {exc}", file=sys.stderr)
            return None
        except sqlite3.Error as exc:
            print(f"[t3] skipping {db_path} due to query error: {exc}", file=sys.stderr)
            return None
        except (OSError, StoreInsecure):
            return None
        finally:
            if src_conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    if getattr(src_conn, "in_transaction", False):
                        src_conn.execute("ROLLBACK")
                src_conn.close()
    return None


def _backfill_thread_prs(
    conn: sqlite3.Connection,
    thread_pr_rows: Sequence[sqlite3.Row],
    thread_to_sessions: dict[str, list[str]],
) -> None:
    for tpr in thread_pr_rows:
        thread_id = str(tpr["thread_id"])
        pr_url = tpr["pr_url"]
        if not isinstance(pr_url, str) or not pr_url:
            continue
        candidate_sids = [f"t3:{thread_id}", *thread_to_sessions.get(thread_id, [])]
        placeholders = ",".join("?" for _ in candidate_sids)
        conn.execute(
            f"UPDATE events SET pr_url = ? WHERE pr_url IS NULL AND session_id IN ({placeholders})",
            (pr_url, *candidate_sids),
        )


def ingest_t3(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any],
    roots: Sequence[Path] = (),
    since: str | None = None,
    resolver: RepoResolver | None = None,
) -> IngestStats:
    """Ingest human messages from T3 statev2.sqlite incrementally."""
    _ = config, since
    stats = IngestStats(source="t3")
    repo_resolver = resolver or RepoResolver()

    for db_path in _resolve_t3_db_paths(roots):
        watermark = get_watermark(conn, str(db_path)) or ""
        snapshot = _read_t3_snapshot(db_path, watermark)
        if snapshot is None:
            continue

        stats.files += 1
        new_watermark = watermark
        resolved_rows = [
            (
                mrow,
                cwd := _safe_cwd(mrow["worktree_path"], mrow["workspace_root"]),
                repo_resolver.resolve(cwd),
            )
            for mrow in snapshot.msg_rows
        ]

        with db.transaction(conn):
            for prow in snapshot.provider_rows:
                conn.execute(
                    "INSERT OR IGNORE INTO t3_thread_sessions (thread_id, session_id) "
                    "VALUES (?, ?)",
                    (str(prow["thread_id"]), str(prow["session_id"])),
                )

            thread_to_sessions: dict[str, list[str]] = defaultdict(list)
            for map_row in conn.execute(
                "SELECT thread_id, session_id FROM t3_thread_sessions"
            ).fetchall():
                thread_to_sessions[str(map_row["thread_id"])].append(str(map_row["session_id"]))

            for mrow, cwd, repo in resolved_rows:
                stats.read += 1
                stats.maybe_report_progress()
                created_at = str(mrow["created_at"])
                if (
                    snapshot.min_streaming_ts is None or created_at < snapshot.min_streaming_ts
                ) and created_at > new_watermark:
                    new_watermark = created_at

                text = mrow["text"]
                if not isinstance(text, str) or not text.strip():
                    continue

                thread_id = str(mrow["thread_id"])
                mapped_sessions = thread_to_sessions.get(thread_id, [])
                session_id = mapped_sessions[0] if len(mapped_sessions) == 1 else f"t3:{thread_id}"
                kind = "slash" if text.startswith("/") else "prompt"

                ingest_event(
                    conn,
                    {
                        "source": "t3",
                        "native_id": str(mrow["message_id"]),
                        "session_id": session_id,
                        "ts": created_at,
                        "cwd": cwd,
                        "repo": repo,
                        "branch": normalize_branch(mrow["branch"]),
                        "pr_url": mrow["pr_url"],
                        "author_class": "owner",
                        "kind": kind,
                        "text": text,
                    },
                    stats=stats,
                )

            _backfill_thread_prs(conn, snapshot.thread_pr_rows, thread_to_sessions)
            set_file_state(
                conn,
                path=str(db_path),
                source="t3",
                watermark=new_watermark,
            )

    return stats
