"""Shared ingest core: redaction-first insertion, cross-source merging, and incremental readers."""

from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from review_rules import select
from review_rules.paths import StoreInsecure
from review_rules.redact import (
    CC_NOISE_RE,
    convert_pasted_content,
    hash_form,
    normalize_hash_whitespace,
    redact_and_hash_form,
    strip_system_reminders,
)

__all__ = [
    "CC_NOISE_RE",
    "HUMAN_ORIGIN_SOURCES",
    "MERGEABLE_SESSION_SOURCES",
    "PROGRESS_INTERVAL",
    "SOURCE_PRIORITY",
    "IngestStats",
    "RepoResolver",
    "discover_depth2_jsonl_files",
    "epoch_ms_to_utc_iso",
    "get_file_state",
    "get_watermark",
    "ingest_event",
    "iter_archive_paths",
    "normalize_branch",
    "open_readonly_sqlite",
    "parse_utc_timestamp",
    "read_incremental_jsonl_lines",
    "set_file_state",
    "since_to_epoch",
    "stream_incremental_jsonl_lines",
    "update_edited_text",
    "upsert_thread_state",
    "utc_now_iso",
]

PROGRESS_INTERVAL = 10_000

SOURCE_PRIORITY: dict[str, int] = {
    "claude_code": 4,
    "t3": 3,
    "claude_mem": 2,
    "hook": 1,
    "dev_guard": 0,
}

MERGEABLE_SESSION_SOURCES: frozenset[str] = frozenset({"claude_code", "t3", "claude_mem", "hook"})
HUMAN_ORIGIN_SOURCES: frozenset[str] = frozenset({"claude_code", "t3", "dev_guard"})

_MERGE_WINDOW_SECONDS = 120.0
_DEV_GUARD_WINDOW_SECONDS = 86_400.0
_PREFIX_LEN = 80


@dataclass
class IngestStats:
    """Counters and summary reporting for a single ingest adapter run."""

    source: str
    files: int = 0
    read: int = 0
    kept: int = 0
    dropped_by_redaction: int = 0
    merged: int = 0
    skipped_malformed: int = 0

    def format_summary(self) -> str:
        return (
            f"{self.source}, files={self.files}, read={self.read}, "
            f"kept={self.kept}, dropped_by_redaction={self.dropped_by_redaction}, "
            f"merged={self.merged}"
        )

    def print_summary(self) -> None:
        print(self.format_summary())

    def maybe_report_progress(self) -> None:
        if self.read > 0 and self.read % PROGRESS_INTERVAL == 0:
            print(f"[{self.source}] processed {self.read} lines...")


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_timestamp(ts: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime, or None."""
    if not isinstance(ts, str):
        return None
    raw = ts.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def epoch_ms_to_utc_iso(ms: int | float) -> str:
    """Convert epoch milliseconds to a UTC ISO-8601 string."""
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def since_to_epoch(since: str | None) -> float | None:
    """Convert a YYYY-MM-DD date string to a UTC epoch timestamp, or None."""
    if not since:
        return None
    dt = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=UTC)
    return dt.timestamp()


def normalize_branch(raw: object) -> str | None:
    """Normalize gitBranch/branch strings: None, '', and 'HEAD' map to None."""
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped or stripped == "HEAD":
        return None
    return stripped


def open_readonly_sqlite(
    path: Path,
    *,
    immutable: bool = False,
    retries: int = 1,
) -> sqlite3.Connection:
    """Open an existing non-symlink SQLite database strictly read-only."""
    abs_path = os.path.abspath(os.path.expanduser(str(path)))
    st = os.lstat(abs_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise StoreInsecure(f"Refusing symlink or non-regular SQLite path: {path}")

    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    uri = Path(abs_path).as_uri() + suffix

    attempts = max(1, retries)
    for attempt in range(attempts):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            if not immutable:
                conn.execute("PRAGMA busy_timeout = 2000")
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                conn.close()
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt + 1 < attempts:
                time.sleep(0.1 * (attempt + 1))
                continue
            raise
    raise RuntimeError("unreachable")


def iter_archive_paths(
    config: Mapping[str, Any],
    cli_roots: Sequence[Path],
    rel_subpath: str,
) -> list[Path]:
    """Resolve existing <archive>/<rel_subpath> paths from config.archive_roots or cli_roots."""
    if cli_roots:
        return [Path(os.path.abspath(os.path.expanduser(str(r)))) for r in cli_roots]
    out: list[Path] = []
    for raw_root in config.get("archive_roots", []):
        if not isinstance(raw_root, str) or not raw_root.strip():
            continue
        candidate = Path(os.path.abspath(os.path.expanduser(raw_root))) / rel_subpath
        if candidate.exists():
            out.append(candidate)
    return out


class RepoResolver:
    """Per-cwd cache around select.resolve_repo(cwd)."""

    def __init__(self) -> None:
        self._cache: dict[str, str | None] = {}

    def resolve(self, cwd: str | None) -> str | None:
        if not isinstance(cwd, str) or not cwd or "\x00" in cwd:
            return None
        if cwd in self._cache:
            return self._cache[cwd]
        try:
            is_dir = os.path.isdir(cwd)
        except OSError:
            is_dir = False
        if not is_dir:
            self._cache[cwd] = None
            return None
        repo = select.resolve_repo(cwd)
        self._cache[cwd] = repo
        return repo


def get_file_state(conn: sqlite3.Connection, path: str) -> tuple[int, str | None]:
    """Return (byte_offset, watermark) from ingest_files for path."""
    row = conn.execute(
        "SELECT byte_offset, watermark FROM ingest_files WHERE path = ?",
        (path,),
    ).fetchone()
    if row is None:
        return 0, None
    offset = int(row["byte_offset"]) if row["byte_offset"] is not None else 0
    watermark = str(row["watermark"]) if row["watermark"] is not None else None
    return offset, watermark


def get_watermark(conn: sqlite3.Connection, path: str) -> str | None:
    """Return watermark from ingest_files for path, or None."""
    _, watermark = get_file_state(conn, path)
    return watermark


def set_file_state(
    conn: sqlite3.Connection,
    *,
    path: str,
    source: str,
    size: int | None = None,
    mtime: float | None = None,
    byte_offset: int | None = None,
    watermark: str | None = None,
    reset: bool = False,
) -> None:
    """Upsert incremental ingest state for a file or database.

    When reset=False, advances byte_offset and watermark monotonically and preserves
    a sticky 'foreign_session_import' watermark. When reset=True (e.g. file truncation),
    replaces byte_offset and watermark with the new values.
    """
    now = utc_now_iso()
    if reset:
        conn.execute(
            """
            INSERT INTO ingest_files (
                path, source, size, mtime, byte_offset, watermark, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                source = excluded.source,
                size = excluded.size,
                mtime = excluded.mtime,
                byte_offset = excluded.byte_offset,
                watermark = excluded.watermark,
                ingested_at = excluded.ingested_at
            """,
            (path, source, size, mtime, byte_offset, watermark, now),
        )
        return

    existing = conn.execute(
        "SELECT size, mtime, byte_offset, watermark FROM ingest_files WHERE path = ?",
        (path,),
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO ingest_files (
                path, source, size, mtime, byte_offset, watermark, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (path, source, size, mtime, byte_offset, watermark, now),
        )
        return

    prev_offset = existing["byte_offset"]
    if byte_offset is None:
        new_offset = prev_offset
    elif prev_offset is None:
        new_offset = byte_offset
    else:
        new_offset = max(int(prev_offset), byte_offset)

    prev_wm = str(existing["watermark"]) if existing["watermark"] is not None else None
    if prev_wm == "foreign_session_import" or watermark == "foreign_session_import":
        new_wm: str | None = "foreign_session_import"
    elif watermark is None:
        new_wm = prev_wm
    elif prev_wm is None:
        new_wm = watermark
    elif prev_wm.isdigit() and watermark.isdigit():
        new_wm = str(max(int(prev_wm), int(watermark)))
    else:
        new_wm = max(prev_wm, watermark)

    new_size = size if size is not None else existing["size"]
    new_mtime = mtime if mtime is not None else existing["mtime"]
    conn.execute(
        """
        UPDATE ingest_files
        SET source = ?, size = ?, mtime = ?, byte_offset = ?, watermark = ?, ingested_at = ?
        WHERE path = ?
        """,
        (source, new_size, new_mtime, new_offset, new_wm, now, path),
    )


def discover_depth2_jsonl_files(
    roots: Sequence[Path],
    *,
    since_epoch: float | None = None,
    exclude_substring: str | None = None,
) -> list[Path]:
    """Discover non-symlink depth-2 *.jsonl files under roots (skipping deeper subdirs)."""
    files: list[Path] = []
    for root in roots:
        try:
            st = os.lstat(root)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        try:
            with os.scandir(root) as subdir_entries:
                subdirs = sorted(subdir_entries, key=lambda e: e.name)
        except OSError:
            continue
        for subdir in subdirs:
            if subdir.is_symlink() or not subdir.is_dir(follow_symlinks=False):
                continue
            if exclude_substring and exclude_substring in subdir.name:
                continue
            try:
                with os.scandir(subdir.path) as file_entries:
                    entries = sorted(file_entries, key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                if not entry.name.endswith(".jsonl"):
                    continue
                if exclude_substring and exclude_substring in entry.name:
                    continue
                if since_epoch is not None:
                    try:
                        fst = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if fst.st_mtime < since_epoch:
                        continue
                files.append(Path(entry.path))
    return files


def stream_incremental_jsonl_lines(
    path: Path,
    start_offset: int,
    on_line: Callable[[bytes], bool | None],
) -> tuple[int, int, int, float]:
    """Stream complete newline-terminated lines from start_offset without following symlinks.

    Passes each complete line (without trailing LF/CRLF) to ``on_line``. If ``on_line``
    returns ``False``, streaming stops early. Returns ``(lines_emitted, new_offset, size, mtime)``.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)}:
            raise StoreInsecure(f"Refusing symlink or non-file JSONL path: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StoreInsecure(f"Expected regular JSONL file, got non-regular: {path}")
        size = int(st.st_size)
        mtime = float(st.st_mtime)
        offset = 0 if size < start_offset else max(0, start_offset)
        if offset > 0:
            os.lseek(fd, offset, os.SEEK_SET)

        emitted = 0
        new_offset = offset
        carry = bytearray()
        stop = False
        while not stop:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            scan_from = len(carry)
            carry.extend(chunk)
            search_pos = 0
            while True:
                nl = carry.find(b"\n", scan_from)
                if nl == -1:
                    break
                raw_line = bytes(carry[search_pos:nl])
                if raw_line.endswith(b"\r"):
                    raw_line = raw_line[:-1]
                new_offset += nl - search_pos + 1
                search_pos = nl + 1
                scan_from = search_pos
                emitted += 1
                if on_line(raw_line) is False:
                    stop = True
                    break
            if search_pos > 0:
                del carry[:search_pos]
        return emitted, new_offset, size, mtime
    finally:
        os.close(fd)


def read_incremental_jsonl_lines(
    path: Path,
    start_offset: int,
) -> tuple[list[bytes], int, int, float]:
    """Read complete newline-terminated lines from start_offset without following symlinks."""
    lines: list[bytes] = []

    def _collect(line: bytes) -> None:
        lines.append(line)

    _, new_offset, size, mtime = stream_incremental_jsonl_lines(path, start_offset, _collect)
    return lines, new_offset, size, mtime


def _hash_form_stored_text(stored_text: str) -> str:
    """Compute hash_form for already-redacted DB text without redundant redaction."""
    stripped = strip_system_reminders(stored_text)
    if stripped == stored_text and convert_pasted_content(stripped) == stored_text:
        return normalize_hash_whitespace(stored_text)
    return hash_form(stored_text)


def _related_session_ids(conn: sqlite3.Connection, session_id: str | None) -> set[str]:
    """Resolve session_id plus any t3:<thread_id> <-> <claude_uuid> mappings."""
    if not session_id:
        return set()
    related: set[str] = {session_id}
    if session_id.startswith("t3:"):
        thread_id = session_id[3:]
        rows = conn.execute(
            "SELECT session_id FROM t3_thread_sessions WHERE thread_id = ?",
            (thread_id,),
        ).fetchall()
        for row in rows:
            if row["session_id"]:
                related.add(str(row["session_id"]))
    else:
        rows = conn.execute(
            "SELECT thread_id FROM t3_thread_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        for row in rows:
            if row["thread_id"]:
                related.add(f"t3:{row['thread_id']}")
    return related


def _merge_author_class(src_a: str, ac_a: str, src_b: str, ac_b: str) -> str:
    """Keep author_class='unknown' sticky against claude_mem in both merge orders."""
    if (src_a in HUMAN_ORIGIN_SOURCES and ac_a == "owner") or (
        src_b in HUMAN_ORIGIN_SOURCES and ac_b == "owner"
    ):
        return "owner"
    if ac_a == "unknown" or ac_b == "unknown":
        return "unknown"
    return ac_a


def _pick_session_id(winner_sid: str | None, loser_sid: str | None) -> str | None:
    """Prefer concrete Claude session UUID over t3:<thread_id> synthetic ID."""
    if winner_sid and not winner_sid.startswith("t3:"):
        return winner_sid
    if loser_sid and not loser_sid.startswith("t3:"):
        return loser_sid
    return winner_sid or loser_sid


def _find_merge_candidate(
    conn: sqlite3.Connection,
    *,
    source: str,
    kind: str,
    session_id: str | None,
    repo: str | None,
    ts: str | None,
    hform: str,
    text_sha256: str,
) -> sqlite3.Row | None:
    incoming_dt = parse_utc_timestamp(ts)

    if source in MERGEABLE_SESSION_SOURCES and session_id:
        related = sorted(_related_session_ids(conn, session_id))
        placeholders = ",".join("?" for _ in related)
        rows = conn.execute(
            f"""
            SELECT * FROM events
            WHERE source IN ('claude_code', 't3', 'claude_mem', 'hook')
              AND source != ?
              AND session_id IN ({placeholders})
              AND NOT EXISTS (
                  SELECT 1 FROM event_aliases ea
                  WHERE ea.event_id = events.event_id AND ea.source = ?
              )
            ORDER BY rowid ASC
            """,
            (source, *related, source),
        ).fetchall()
        inc_prefix = hform[:_PREFIX_LEN]
        matches: list[tuple[float, int, int, sqlite3.Row]] = []
        for idx, cand in enumerate(rows):
            cand_dt = parse_utc_timestamp(cand["ts"])
            if cand["text_sha256"] == text_sha256:
                # Gate exact-hash cross-source merges by the 120s window when both timestamps
                # exist so repeated identical prompts minutes apart do not falsely collapse.
                if incoming_dt is not None and cand_dt is not None:
                    delta = abs((incoming_dt - cand_dt).total_seconds())
                    if delta > _MERGE_WINDOW_SECONDS:
                        continue
                else:
                    delta = _MERGE_WINDOW_SECONDS + 1.0
                matches.append((delta, 0, idx, cand))
            elif incoming_dt is not None and cand_dt is not None:
                delta = abs((incoming_dt - cand_dt).total_seconds())
                if (
                    delta <= _MERGE_WINDOW_SECONDS
                    and inc_prefix
                    and _hash_form_stored_text(str(cand["text"]))[:_PREFIX_LEN] == inc_prefix
                ):
                    matches.append((delta, 1, idx, cand))
        if matches:
            matches.sort(key=lambda item: (item[0], item[1], item[2]))
            return matches[0][3]

    if repo and (
        (source == "dev_guard" and kind == "decision")
        or (source == "claude_code" and kind == "answer")
    ):
        if source == "claude_code":
            rows = conn.execute(
                """
                SELECT * FROM events
                WHERE source = 'dev_guard'
                  AND kind = 'decision'
                  AND text_sha256 = ?
                  AND repo IS NOT NULL
                  AND LOWER(repo) = LOWER(?)
                ORDER BY rowid ASC
                """,
                (text_sha256, repo),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM events
                WHERE source = 'claude_code'
                  AND kind = 'answer'
                  AND NOT EXISTS (
                      SELECT 1 FROM event_aliases ea
                      WHERE ea.event_id = events.event_id AND ea.source = 'dev_guard'
                  )
                  AND repo IS NOT NULL
                  AND LOWER(repo) = LOWER(?)
                  AND text_sha256 = ?
                ORDER BY rowid ASC
                """,
                (repo, text_sha256),
            ).fetchall()
        for cand in rows:
            if incoming_dt is None:
                continue
            cand_dt = parse_utc_timestamp(cand["ts"])
            if (
                cand_dt is not None
                and abs((incoming_dt - cand_dt).total_seconds()) <= _DEV_GUARD_WINDOW_SECONDS
            ):
                return cand

    return None


@dataclass(frozen=True)
class _NormalizedEvent:
    event_id: str
    source: str
    native_id: str
    session_id: str | None
    ts: str | None
    cwd: str | None
    repo: str | None
    branch: str | None
    pr_url: str | None
    author: str | None
    author_class: str
    kind: str
    text: str
    text_sha256: str
    hform: str
    thread_state: str | None
    ingested_at: str


def _lookup_existing_event_id(conn: sqlite3.Connection, source: str, native_id: str) -> str | None:
    existing_ev = conn.execute(
        "SELECT event_id FROM events WHERE source = ? AND native_id = ?",
        (source, native_id),
    ).fetchone()
    if existing_ev is not None:
        return str(existing_ev["event_id"])
    alias_row = conn.execute(
        "SELECT event_id FROM event_aliases WHERE source = ? AND native_id = ?",
        (source, native_id),
    ).fetchone()
    return str(alias_row["event_id"]) if alias_row is not None else None


def _detach_previous_text(conn: sqlite3.Connection, event_id: str) -> None:
    """Drop labels derived from an event's current text, including in-flight ones.

    Call before replacing the text: its hash is kept so that rules citing it can be told
    apart from rules citing the new text.
    """
    conn.execute(
        "INSERT OR IGNORE INTO event_original_text (event_id, text_sha256) "
        "SELECT event_id, text_sha256 FROM events WHERE event_id = ?",
        (event_id,),
    )
    conn.execute("DELETE FROM event_labels WHERE event_id = ?", (event_id,))
    # In-flight label and synthesis results describe the previous text: detach the event so
    # they cannot label it or cite it, and it stays eligible for both stages.
    conn.execute(
        """
        UPDATE classify_requests
        SET item_ids = (
            SELECT json_group_array(value) FROM json_each(item_ids) WHERE value != ?
        )
        WHERE json_valid(item_ids) AND instr(item_ids, ?) > 0
          AND batch_id IN (
              SELECT batch_id FROM classify_batches
              WHERE status IN ('submitted', 'ended')
          )
        """,
        (event_id, event_id),
    )


def _apply_redecision_update(
    conn: sqlite3.Connection,
    target_id: str,
    ev: _NormalizedEvent,
    stats: IngestStats | None,
) -> Literal["kept", "duplicate"]:
    target = conn.execute(
        "SELECT event_id, source, native_id, ts FROM events WHERE event_id = ?",
        (target_id,),
    ).fetchone()
    if target is None:
        return "duplicate"
    inc_dt = parse_utc_timestamp(ev.ts)
    ex_dt = parse_utc_timestamp(target["ts"])
    if inc_dt is not None and (ex_dt is None or inc_dt > ex_dt):
        _detach_previous_text(conn, target_id)
        if str(target["source"]) != ev.source:
            conn.execute(
                "INSERT OR IGNORE INTO event_aliases (source, native_id, event_id) "
                "VALUES (?, ?, ?)",
                (str(target["source"]), str(target["native_id"]), target_id),
            )
            conn.execute(
                "DELETE FROM event_aliases WHERE source = ? AND native_id = ?",
                (ev.source, ev.native_id),
            )
            conn.execute(
                """
                UPDATE events
                SET source = ?, native_id = ?, text = ?, text_sha256 = ?,
                    thread_state = ?, ts = ?
                WHERE event_id = ?
                """,
                (
                    ev.source,
                    ev.native_id,
                    ev.text,
                    ev.text_sha256,
                    ev.thread_state,
                    ev.ts,
                    target_id,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE events
                SET text = ?, text_sha256 = ?, thread_state = ?, ts = ?
                WHERE event_id = ?
                """,
                (ev.text, ev.text_sha256, ev.thread_state, ev.ts, target_id),
            )
        if stats is not None:
            stats.kept += 1
        return "kept"
    return "duplicate"


def _resolve_merged_kind_and_state(
    ev: _NormalizedEvent,
    cand: sqlite3.Row,
    *,
    inc_prio: int,
    cand_prio: int,
) -> tuple[str, Any]:
    cand_source = str(cand["source"])
    cand_kind = str(cand["kind"])
    cand_ts_state = cand["thread_state"]
    if {ev.source, cand_source} == {"dev_guard", "claude_code"} and {ev.kind, cand_kind} == {
        "decision",
        "answer",
    }:
        merged_state = (
            ev.thread_state
            if ev.source == "dev_guard" and ev.thread_state is not None
            else (cand_ts_state if cand_ts_state is not None else ev.thread_state)
        )
        return "decision", merged_state
    if inc_prio > cand_prio:
        return ev.kind, (ev.thread_state if ev.thread_state is not None else cand_ts_state)
    return cand_kind, (cand_ts_state if cand_ts_state is not None else ev.thread_state)


def _merge_into_candidate(
    conn: sqlite3.Connection,
    ev: _NormalizedEvent,
    cand: sqlite3.Row,
) -> None:
    cand_id = str(cand["event_id"])
    cand_source = str(cand["source"])
    cand_native_id = str(cand["native_id"])
    inc_prio = SOURCE_PRIORITY.get(ev.source, 0)
    cand_prio = SOURCE_PRIORITY.get(cand_source, 0)
    merged_ac = _merge_author_class(
        ev.source, ev.author_class, cand_source, str(cand["author_class"])
    )
    merged_kind, merged_ts_state = _resolve_merged_kind_and_state(
        ev,
        cand,
        inc_prio=inc_prio,
        cand_prio=cand_prio,
    )

    if inc_prio > cand_prio:
        if ev.text_sha256 != cand["text_sha256"]:
            _detach_previous_text(conn, cand_id)
        conn.execute(
            "INSERT OR IGNORE INTO event_aliases (source, native_id, event_id) VALUES (?, ?, ?)",
            (cand_source, cand_native_id, cand_id),
        )
        conn.execute(
            """
            UPDATE events
            SET source = ?, native_id = ?, session_id = ?, kind = ?,
                author_class = ?, ts = ?, text = ?, text_sha256 = ?,
                pr_url = ?, branch = ?, repo = ?, cwd = ?, thread_state = ?
            WHERE event_id = ?
            """,
            (
                ev.source,
                ev.native_id,
                _pick_session_id(ev.session_id, cand["session_id"]),
                merged_kind,
                merged_ac,
                ev.ts or cand["ts"],
                ev.text,
                ev.text_sha256,
                ev.pr_url if ev.pr_url is not None else cand["pr_url"],
                ev.branch if ev.branch is not None else cand["branch"],
                ev.repo if ev.repo is not None else cand["repo"],
                ev.cwd if ev.cwd is not None else cand["cwd"],
                merged_ts_state,
                cand_id,
            ),
        )
        return

    conn.execute(
        """
        UPDATE events
        SET session_id = ?, kind = ?, author_class = ?, ts = ?,
            pr_url = ?, branch = ?, repo = ?, cwd = ?, thread_state = ?
        WHERE event_id = ?
        """,
        (
            _pick_session_id(cand["session_id"], ev.session_id),
            merged_kind,
            merged_ac,
            cand["ts"] or ev.ts,
            cand["pr_url"] if cand["pr_url"] is not None else ev.pr_url,
            cand["branch"] if cand["branch"] is not None else ev.branch,
            cand["repo"] if cand["repo"] is not None else ev.repo,
            cand["cwd"] if cand["cwd"] is not None else ev.cwd,
            merged_ts_state,
            cand_id,
        ),
    )
    conn.execute(
        "INSERT OR IGNORE INTO event_aliases (source, native_id, event_id) VALUES (?, ?, ?)",
        (ev.source, ev.native_id, cand_id),
    )


def _normalize_incoming_event(
    row: Mapping[str, Any],
    stats: IngestStats | None,
) -> _NormalizedEvent | None:
    raw_text = row.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None
    redacted, hform = redact_and_hash_form(raw_text)
    if redacted.action == "drop":
        if stats is not None:
            stats.dropped_by_redaction += 1
        return None
    if not redacted.text.strip() or not hform:
        return None

    source = str(row["source"])
    native_id = str(row["native_id"])
    return _NormalizedEvent(
        event_id=str(
            row.get("event_id")
            or ("ev-" + hashlib.sha256(f"{source}:{native_id}".encode()).hexdigest()[:16])
        ),
        source=source,
        native_id=native_id,
        session_id=str(row["session_id"]) if row.get("session_id") is not None else None,
        ts=str(row["ts"]) if row.get("ts") is not None else None,
        cwd=str(row["cwd"]) if row.get("cwd") is not None else None,
        repo=str(row["repo"]) if row.get("repo") is not None else None,
        branch=normalize_branch(row.get("branch")),
        pr_url=str(row["pr_url"]) if row.get("pr_url") is not None else None,
        author=str(row["author"]) if row.get("author") is not None else None,
        author_class=str(row.get("author_class") or "owner"),
        kind=str(row["kind"]),
        text=redacted.text,
        text_sha256=hashlib.sha256(hform.encode("utf-8")).hexdigest(),
        hform=hform,
        thread_state=str(row["thread_state"]) if row.get("thread_state") is not None else None,
        ingested_at=str(row.get("ingested_at") or utc_now_iso()),
    )


def ingest_event(
    conn: sqlite3.Connection,
    row: Mapping[str, Any],
    *,
    allow_redecision: bool = False,
    stats: IngestStats | None = None,
) -> Literal["kept", "merged", "duplicate", "dropped"]:
    """Redact, deduplicate/merge across sources, and insert an event row."""
    ev = _normalize_incoming_event(row, stats)
    if ev is None:
        return "dropped"

    existing_target_id = _lookup_existing_event_id(conn, ev.source, ev.native_id)
    if existing_target_id is not None:
        if not allow_redecision:
            return "duplicate"
        return _apply_redecision_update(conn, existing_target_id, ev, stats)

    if ev.source in MERGEABLE_SESSION_SOURCES or ev.source == "dev_guard":
        cand = _find_merge_candidate(
            conn,
            source=ev.source,
            kind=ev.kind,
            session_id=ev.session_id,
            repo=ev.repo,
            ts=ev.ts,
            hform=ev.hform,
            text_sha256=ev.text_sha256,
        )
        if cand is not None:
            _merge_into_candidate(conn, ev, cand)
            if stats is not None:
                stats.merged += 1
            return "merged"

    cur = conn.execute(
        """
        INSERT OR IGNORE INTO events (
            event_id, source, native_id, session_id, ts, cwd, repo, branch,
            pr_url, author, author_class, kind, text, text_sha256, thread_state, ingested_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ev.event_id,
            ev.source,
            ev.native_id,
            ev.session_id,
            ev.ts,
            ev.cwd,
            ev.repo,
            ev.branch,
            ev.pr_url,
            ev.author,
            ev.author_class,
            ev.kind,
            ev.text,
            ev.text_sha256,
            ev.thread_state,
            ev.ingested_at,
        ),
    )
    if cur.rowcount > 0:
        if stats is not None:
            stats.kept += 1
        return "kept"
    return "duplicate"


def update_edited_text(
    conn: sqlite3.Connection,
    source: str,
    native_id: str,
    raw_text: str,
    *,
    stats: IngestStats | None = None,
) -> Literal["kept", "duplicate", "dropped"]:
    """Store the new text of an edited event and detach it from the old text.

    Labels, in-flight batches, and rule citations derived from the old text stop counting.

    Returns "duplicate" when nothing changed or when (source, native_id) does not own the
    event row: an event merged through event_aliases keeps the other source's text. An edit
    that is empty or dropped by redaction blanks the stored text and returns "dropped"; the
    row stays because rules may cite its event_id, and blank text is never sent for labelling.
    """
    row = conn.execute(
        "SELECT event_id, text_sha256 FROM events WHERE source = ? AND native_id = ?",
        (source, native_id),
    ).fetchone()
    if row is None:
        return "duplicate"
    redacted, hform = redact_and_hash_form(raw_text)
    text = redacted.text if hform else ""
    text_sha256 = hashlib.sha256(hform.encode("utf-8")).hexdigest()
    if text_sha256 == row["text_sha256"]:
        return "duplicate"
    event_id = str(row["event_id"])
    _detach_previous_text(conn, event_id)
    conn.execute(
        "UPDATE events SET text = ?, text_sha256 = ? WHERE event_id = ?",
        (text, text_sha256, event_id),
    )
    if text:
        if stats is not None:
            stats.kept += 1
        return "kept"
    if stats is not None and redacted.action == "drop":
        stats.dropped_by_redaction += 1
    return "dropped"


def upsert_thread_state(
    conn: sqlite3.Connection,
    source: str,
    native_id: str,
    thread_state: str,
) -> bool:
    """Update only thread_state on an existing event (resolving event_aliases if needed)."""
    cur = conn.execute(
        "UPDATE events SET thread_state = ? WHERE source = ? AND native_id = ?",
        (thread_state, source, native_id),
    )
    if cur.rowcount > 0:
        return True
    alias = conn.execute(
        "SELECT event_id FROM event_aliases WHERE source = ? AND native_id = ?",
        (source, native_id),
    ).fetchone()
    if alias is not None:
        cur2 = conn.execute(
            "UPDATE events SET thread_state = ? WHERE event_id = ?",
            (thread_state, alias["event_id"]),
        )
        return cur2.rowcount > 0
    return False
