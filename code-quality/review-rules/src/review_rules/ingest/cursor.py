"""Cursor state.vscdb ingest adapter."""

from __future__ import annotations

import json
import math
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from review_rules import db
from review_rules.ingest.common import (
    IngestStats,
    RepoResolver,
    epoch_ms_to_utc_iso,
    get_watermark,
    ingest_event,
    iter_archive_paths,
    open_readonly_sqlite,
    set_file_state,
)
from review_rules.paths import StoreInsecure


def _resolve_cursor_dbs(
    config: dict[str, Any], cli_roots: Sequence[Path]
) -> list[tuple[Path, bool]]:
    if cli_roots:
        out: list[tuple[Path, bool]] = []
        for root in cli_roots:
            abs_root = Path(os.path.abspath(os.path.expanduser(str(root))))
            candidate = abs_root / "state.vscdb" if abs_root.is_dir() else abs_root
            if candidate.exists():
                out.append((candidate, False))
        return out
    return [(p, True) for p in iter_archive_paths(config, (), "cursor/state.vscdb")]


def _safe_epoch_ms_to_iso(ms: int | float) -> str | None:
    if math.isnan(ms) or math.isinf(ms):
        return None
    try:
        return epoch_ms_to_utc_iso(ms)
    except (ValueError, OverflowError, OSError):
        return None


def _normalize_cursor_ts(raw_ts: Any, fallback_ms: int | float | None) -> str | None:
    if isinstance(raw_ts, int | float) and not isinstance(raw_ts, bool):
        iso = _safe_epoch_ms_to_iso(raw_ts)
        if iso is not None:
            return iso
    if isinstance(raw_ts, str) and raw_ts.strip():
        return raw_ts.strip()
    if isinstance(fallback_ms, int | float) and not isinstance(fallback_ms, bool):
        return _safe_epoch_ms_to_iso(fallback_ms)
    return None


def _load_composer_created_at(
    src_conn: sqlite3.Connection,
    composer_ids: set[str],
) -> dict[str, int | float]:
    """Load createdAt timestamps only for composerData keys needed as bubble fallbacks."""
    if not composer_ids:
        return {}
    out: dict[str, int | float] = {}
    keys = [f"composerData:{cid}" for cid in sorted(composer_ids)]
    for i in range(0, len(keys), 500):
        batch = keys[i : i + 500]
        placeholders = ",".join("?" for _ in batch)
        for crow in src_conn.execute(
            f"SELECT key, value FROM cursorDiskKV WHERE key IN ({placeholders})",
            batch,
        ):
            key_str = str(crow["key"])
            cid = key_str.split(":", 1)[1] if ":" in key_str else ""
            if not cid:
                continue
            try:
                cobj = json.loads(crow["value"])
            except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(cobj, dict):
                created = cobj.get("createdAt")
                if isinstance(created, int | float) and not isinstance(created, bool):
                    out[cid] = created
    return out


def ingest_cursor(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any],
    roots: Sequence[Path] = (),
    since: str | None = None,
    resolver: RepoResolver | None = None,
) -> IngestStats:
    """Ingest user bubbles from Cursor state.vscdb incrementally."""
    _ = since, resolver
    stats = IngestStats(source="cursor")

    for db_path, immutable in _resolve_cursor_dbs(config, roots):
        try:
            src_conn = open_readonly_sqlite(db_path, immutable=immutable, retries=1)
        except (OSError, sqlite3.Error, StoreInsecure):
            continue

        parsed_bubbles: list[tuple[str, str, str, Any, str | None]] = []
        needed_composers: set[str] = set()
        raw_wm = get_watermark(conn, str(db_path))
        last_rowid = int(raw_wm) if raw_wm and raw_wm.isdigit() else 0
        max_rowid = last_rowid

        try:
            cursor = src_conn.execute(
                "SELECT rowid, key, value FROM cursorDiskKV "
                "WHERE rowid > ? AND key LIKE 'bubbleId:%' ORDER BY rowid",
                (last_rowid,),
            )
            for brow in cursor:
                stats.read += 1
                stats.maybe_report_progress()
                rid = int(brow["rowid"])
                if rid > max_rowid:
                    max_rowid = rid

                try:
                    obj = json.loads(brow["value"])
                except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
                    stats.skipped_malformed += 1
                    continue
                if not isinstance(obj, dict) or obj.get("type") != 1:
                    continue
                text = obj.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue

                parts = str(brow["key"]).split(":")
                if len(parts) < 3:
                    continue
                composer_id, bubble_id = parts[1], parts[2]
                native_id = str(obj.get("bubbleId") or bubble_id)
                raw_ts = obj.get("createdAt")
                direct_ts = _normalize_cursor_ts(raw_ts, None)
                if direct_ts is None:
                    needed_composers.add(composer_id)
                parsed_bubbles.append((composer_id, native_id, text, raw_ts, direct_ts))

            composer_created_at = _load_composer_created_at(src_conn, needed_composers)
        except sqlite3.Error:
            continue
        finally:
            src_conn.close()

        stats.files += 1
        with db.transaction(conn):
            for composer_id, native_id, text, raw_ts, direct_ts in parsed_bubbles:
                ts = (
                    direct_ts
                    if direct_ts is not None
                    else _normalize_cursor_ts(raw_ts, composer_created_at.get(composer_id))
                )
                kind = "slash" if text.startswith("/") else "prompt"
                ingest_event(
                    conn,
                    {
                        "source": "cursor",
                        "native_id": native_id,
                        "session_id": f"cursor:{composer_id}",
                        "ts": ts,
                        "cwd": None,
                        "repo": None,
                        "branch": None,
                        "author_class": "owner",
                        "kind": kind,
                        "text": text,
                    },
                    stats=stats,
                )

            set_file_state(
                conn,
                path=str(db_path),
                source="cursor",
                watermark=str(max_rowid),
            )

    return stats
