"""omp session JSONL ingest adapter."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from review_rules import db
from review_rules.ingest.common import (
    IngestStats,
    RepoResolver,
    discover_depth2_jsonl_files,
    ingest_event,
    iter_archive_paths,
    set_file_state,
    since_to_epoch,
    stream_incremental_jsonl_lines,
)
from review_rules.paths import StoreInsecure


def _discover_omp_files(
    config: dict[str, Any],
    cli_roots: Sequence[Path],
    since_epoch: float | None = None,
) -> list[Path]:
    if cli_roots:
        roots = [Path(os.path.abspath(os.path.expanduser(str(r)))) for r in cli_roots]
    else:
        roots = [
            Path.home() / ".omp" / "agent" / "sessions",
            *iter_archive_paths(config, (), "omp/agent/sessions"),
        ]
    return discover_depth2_jsonl_files(roots, since_epoch=since_epoch)


def _read_session_header(path: Path) -> tuple[str | None, str | None]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, None
        buf = bytearray()
        while len(buf) < 65_536:
            chunk = os.read(fd, min(8_192, 65_536 - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        for raw_line in bytes(buf).splitlines():
            if not raw_line.strip():
                continue
            try:
                rec = json.loads(raw_line.decode("utf-8", errors="strict"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(rec, dict) and rec.get("type") == "session":
                sid = rec.get("id")
                cwd = rec.get("cwd")
                return (
                    str(sid) if isinstance(sid, str) and sid else None,
                    str(cwd) if isinstance(cwd, str) and cwd else None,
                )
    except OSError:
        return None, None
    finally:
        os.close(fd)
    return None, None


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        )
    return ""


def _extract_omp_event(
    rec: dict[str, Any],
    *,
    session_id: str,
    cwd: str | None,
) -> dict[str, Any] | None:
    rec_id = rec.get("id")
    if not isinstance(rec_id, str) or not rec_id:
        return None
    ts = rec.get("timestamp")
    rec_type = rec.get("type")

    if rec_type == "message":
        msg = rec.get("message")
        if (
            not isinstance(msg, dict)
            or msg.get("role") != "user"
            or msg.get("attribution") != "user"
        ):
            return None
        text = _extract_message_text(msg.get("content"))
        if not text.strip():
            return None
        kind = "prompt"
    elif rec_type == "custom_message" and rec.get("customType") == "skill-prompt":
        details = rec.get("details")
        if not isinstance(details, dict):
            return None
        name = details.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        args = details.get("args", "")
        arg_str = args.strip() if isinstance(args, str) else ""
        text = f"/{name.strip().lstrip('/')} {arg_str}".strip()
        kind = "slash"
    else:
        return None

    return {
        "source": "omp",
        "native_id": f"{session_id}:{rec_id}",
        "session_id": session_id,
        "ts": ts,
        "cwd": cwd,
        "branch": None,
        "author_class": "owner",
        "kind": kind,
        "text": text,
    }


def _check_sticky_foreign_skip(file_path: Path, start_offset: int) -> tuple[bool, bool]:
    """Check whether a foreign_session_import file can be skipped or was truncated.

    Returns ``(should_skip, was_truncated)``.
    """
    try:
        st = os.lstat(file_path)
    except OSError:
        return True, False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return True, False
    if int(st.st_size) >= start_offset:
        return True, False
    return False, True


def _ingest_omp_file(
    conn: sqlite3.Connection,
    file_path: Path,
    *,
    repo_resolver: RepoResolver,
    stats: IngestStats,
) -> None:
    path_str = str(file_path)
    prev_row = conn.execute(
        "SELECT size, mtime, byte_offset, watermark FROM ingest_files WHERE path = ?",
        (path_str,),
    ).fetchone()
    start_offset = (
        int(prev_row["byte_offset"])
        if prev_row is not None and prev_row["byte_offset"] is not None
        else 0
    )
    prev_watermark = (
        str(prev_row["watermark"])
        if prev_row is not None and prev_row["watermark"] is not None
        else None
    )
    was_truncated = False
    if prev_watermark == "foreign_session_import":
        should_skip, was_truncated = _check_sticky_foreign_skip(file_path, start_offset)
        if should_skip:
            return
        start_offset = 0

    session_id: str | None = None
    cwd: str | None = None
    if start_offset > 0:
        session_id, cwd = _read_session_header(file_path)

    state: dict[str, Any] = {"session_id": session_id, "cwd": cwd, "foreign": False}
    pending: list[dict[str, Any]] = []

    def _handle_line(raw_line: bytes) -> bool:
        if not raw_line.strip():
            return True
        stats.read += 1
        stats.maybe_report_progress()
        try:
            rec = json.loads(raw_line.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            stats.skipped_malformed += 1
            return True
        if not isinstance(rec, dict):
            stats.skipped_malformed += 1
            return True
        if rec.get("customType") == "foreign_session_import":
            state["foreign"] = True
            return False
        if rec.get("type") == "session":
            sid = rec.get("id")
            raw_cwd = rec.get("cwd")
            if isinstance(sid, str) and sid:
                state["session_id"] = sid
            if isinstance(raw_cwd, str) and raw_cwd:
                state["cwd"] = raw_cwd
            return True
        cur_sid = state["session_id"]
        if cur_sid:
            ev = _extract_omp_event(rec, session_id=cur_sid, cwd=state["cwd"])
            if ev is not None:
                pending.append(ev)
        return True

    try:
        lines_emitted, new_offset, size, mtime = stream_incremental_jsonl_lines(
            file_path, start_offset, _handle_line
        )
    except (OSError, StoreInsecure):
        return

    stats.files += 1
    foreign_import = bool(state["foreign"])
    if (
        lines_emitted == 0
        and not foreign_import
        and not was_truncated
        and prev_row is not None
        and prev_row["byte_offset"] == new_offset
        and prev_row["size"] == size
        and prev_row["mtime"] == mtime
    ):
        return

    if not foreign_import and pending:
        repo = repo_resolver.resolve(state["cwd"])
        for row in pending:
            row["repo"] = repo

    truncated = was_truncated or (size < start_offset)
    with db.transaction(conn):
        if not foreign_import:
            for row in pending:
                ingest_event(conn, row, stats=stats)
        set_file_state(
            conn,
            path=path_str,
            source="omp",
            size=size,
            mtime=mtime,
            byte_offset=size if foreign_import else new_offset,
            watermark="foreign_session_import" if foreign_import else None,
            reset=truncated,
        )


def ingest_omp(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any],
    roots: Sequence[Path] = (),
    since: str | None = None,
    resolver: RepoResolver | None = None,
) -> IngestStats:
    """Ingest omp depth-2 session JSONL files incrementally."""
    stats = IngestStats(source="omp")
    repo_resolver = resolver or RepoResolver()
    since_epoch = since_to_epoch(since)

    for file_path in _discover_omp_files(config, roots, since_epoch):
        _ingest_omp_file(conn, file_path, repo_resolver=repo_resolver, stats=stats)

    return stats
