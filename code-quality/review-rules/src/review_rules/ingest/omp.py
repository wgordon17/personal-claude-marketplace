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
    get_file_state,
    ingest_event,
    iter_archive_paths,
    read_incremental_jsonl_lines,
    set_file_state,
    since_to_epoch,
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

    files: list[Path] = []
    for root in roots:
        try:
            st = os.lstat(root)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        with os.scandir(root) as session_dirs:
            for sdir in sorted(session_dirs, key=lambda e: e.name):
                if sdir.is_symlink() or not sdir.is_dir(follow_symlinks=False):
                    continue
                with os.scandir(sdir.path) as entries:
                    for entry in sorted(entries, key=lambda e: e.name):
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        if not entry.name.endswith(".jsonl"):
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
        path_str = str(file_path)
        prev_row = conn.execute(
            "SELECT size, mtime, byte_offset, watermark FROM ingest_files WHERE path = ?",
            (path_str,),
        ).fetchone()
        start_offset, prev_watermark = get_file_state(conn, path_str)
        if prev_watermark == "foreign_session_import":
            try:
                st = os.lstat(file_path)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            if int(st.st_size) >= start_offset:
                continue
            start_offset = 0
        try:
            raw_lines, new_offset, size, mtime = read_incremental_jsonl_lines(
                file_path, start_offset
            )
        except (OSError, StoreInsecure):
            continue

        stats.files += 1
        session_id: str | None = None
        cwd: str | None = None
        if start_offset > 0:
            session_id, cwd = _read_session_header(file_path)

        foreign_import = False
        pending: list[dict[str, Any]] = []

        for raw_line in raw_lines:
            if not raw_line.strip():
                continue
            stats.read += 1
            stats.maybe_report_progress()
            try:
                rec = json.loads(raw_line.decode("utf-8", errors="strict"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                stats.skipped_malformed += 1
                continue
            if not isinstance(rec, dict):
                stats.skipped_malformed += 1
                continue

            if rec.get("customType") == "foreign_session_import":
                foreign_import = True
                break

            rec_type = rec.get("type")
            if rec_type == "session":
                sid = rec.get("id")
                raw_cwd = rec.get("cwd")
                session_id = str(sid) if isinstance(sid, str) and sid else session_id
                cwd = str(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd else cwd
                continue

            rec_id = rec.get("id")
            if not isinstance(rec_id, str) or not rec_id or not session_id:
                continue

            ts = rec.get("timestamp")
            if rec_type == "message":
                msg = rec.get("message")
                if (
                    isinstance(msg, dict)
                    and msg.get("role") == "user"
                    and msg.get("attribution") == "user"
                ):
                    text = _extract_message_text(msg.get("content"))
                    if text.strip():
                        pending.append(
                            {
                                "source": "omp",
                                "native_id": f"{session_id}:{rec_id}",
                                "session_id": session_id,
                                "ts": ts,
                                "cwd": cwd,
                                "branch": None,
                                "author_class": "owner",
                                "kind": "prompt",
                                "text": text,
                            }
                        )
            elif rec_type == "custom_message" and rec.get("customType") == "skill-prompt":
                details = rec.get("details")
                if isinstance(details, dict):
                    name = details.get("name")
                    args = details.get("args", "")
                    if isinstance(name, str) and name.strip():
                        arg_str = args.strip() if isinstance(args, str) else ""
                        text = f"/{name.strip().lstrip('/')} {arg_str}".strip()
                        pending.append(
                            {
                                "source": "omp",
                                "native_id": f"{session_id}:{rec_id}",
                                "session_id": session_id,
                                "ts": ts,
                                "cwd": cwd,
                                "branch": None,
                                "author_class": "owner",
                                "kind": "slash",
                                "text": text,
                            }
                        )

        if (
            not raw_lines
            and not foreign_import
            and prev_row is not None
            and prev_row["byte_offset"] == new_offset
            and prev_row["size"] == size
            and prev_row["mtime"] == mtime
        ):
            continue

        if not foreign_import and pending:
            repo = repo_resolver.resolve(cwd)
            for row in pending:
                row["repo"] = repo

        truncated = size < start_offset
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
                byte_offset=new_offset,
                watermark="foreign_session_import" if foreign_import else None,
                reset=truncated,
            )

    return stats
