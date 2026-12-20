"""Claude Code JSONL transcript ingest adapter."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from review_rules import db
from review_rules.ingest.common import (
    CC_NOISE_RE,
    IngestStats,
    RepoResolver,
    get_file_state,
    ingest_event,
    iter_archive_paths,
    normalize_branch,
    read_incremental_jsonl_lines,
    set_file_state,
    since_to_epoch,
)
from review_rules.paths import StoreInsecure
from review_rules.redact import strip_system_reminders

_CMD_MSG_OPEN = "<" + "command-message>"
_CMD_MSG_CLOSE = "</" + "command-message>"
_CMD_NAME_OPEN = "<" + "command-name>"
_CMD_NAME_CLOSE = "</" + "command-name>"
_CMD_ARGS_OPEN = "<" + "command-args>"
_CMD_ARGS_CLOSE = "</" + "command-args>"
_BASH_IN_OPEN = "<" + "bash-input>"
_BASH_IN_CLOSE = "</" + "bash-input>"

_SLASH_RE = re.compile(
    rf"^\s*(?:{re.escape(_CMD_MSG_OPEN)}[^<]*{re.escape(_CMD_MSG_CLOSE)}\s*)?"
    rf"{re.escape(_CMD_NAME_OPEN)}(?P<x>[^<]*){re.escape(_CMD_NAME_CLOSE)}"
)
_CMD_ARGS_RE = re.compile(
    rf"{re.escape(_CMD_ARGS_OPEN)}(?P<a>[\s\S]*?){re.escape(_CMD_ARGS_CLOSE)}"
)
_BASH_HEAD_RE = re.compile(rf"^\s*{re.escape(_BASH_IN_OPEN)}")
_BASH_BODY_RE = re.compile(rf"{re.escape(_BASH_IN_OPEN)}(?P<a>[\s\S]*?){re.escape(_BASH_IN_CLOSE)}")
_NON_WS_RE = re.compile(r"\S")

_EXCLUDED_TURN_ORIGINS = frozenset({"peer", "scheduled", "task_notification"})


def _discover_jsonl_files(
    config: dict[str, Any],
    cli_roots: Sequence[Path],
    since_epoch: float | None,
) -> list[Path]:
    if cli_roots:
        roots = [Path(os.path.abspath(os.path.expanduser(str(r)))) for r in cli_roots]
    else:
        roots = [
            Path.home() / ".claude" / "projects",
            *iter_archive_paths(config, (), "claude/projects"),
        ]

    files: list[Path] = []
    for root in roots:
        try:
            st = os.lstat(root)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        with os.scandir(root) as proj_entries:
            for proj in sorted(proj_entries, key=lambda e: e.name):
                if proj.is_symlink() or not proj.is_dir(follow_symlinks=False):
                    continue
                if "t3code-claude-title" in proj.name:
                    continue
                with os.scandir(proj.path) as file_entries:
                    for f in sorted(file_entries, key=lambda e: e.name):
                        if f.is_symlink() or not f.is_file(follow_symlinks=False):
                            continue
                        if not f.name.endswith(".jsonl") or "t3code-claude-title" in f.name:
                            continue
                        if since_epoch is not None:
                            try:
                                fst = f.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if fst.st_mtime < since_epoch:
                                continue
                        files.append(Path(f.path))
    return files


def _extract_body(message: Any) -> str | None:
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        return "\n".join(parts)
    return None


def _extract_events_from_record(rec: dict[str, Any]) -> list[dict[str, Any]]:
    rec_type = rec.get("type")
    uuid = rec.get("uuid")
    session_id = rec.get("sessionId")
    ts = rec.get("timestamp")
    cwd = rec.get("cwd")
    branch = normalize_branch(rec.get("gitBranch"))

    if rec_type == "attachment":
        att = rec.get("attachment")
        if not isinstance(att, dict):
            return []
        origin = att.get("origin")
        prompt = att.get("prompt")
        if (
            att.get("type") == "queued_command"
            and isinstance(origin, dict)
            and origin.get("kind") == "human"
            and isinstance(prompt, str)
            and _NON_WS_RE.search(prompt)
            and isinstance(uuid, str)
            and uuid
        ):
            return [
                {
                    "source": "claude_code",
                    "native_id": uuid,
                    "session_id": session_id,
                    "ts": ts,
                    "cwd": cwd,
                    "branch": branch,
                    "author_class": "owner",
                    "kind": "queued",
                    "text": prompt,
                }
            ]
        return []

    if rec_type != "user" or not isinstance(uuid, str) or not uuid:
        return []

    if "toolUseResult" in rec:
        tur = rec.get("toolUseResult")
        if not isinstance(tur, dict):
            return []
        questions = tur.get("questions")
        answers = tur.get("answers")
        if not isinstance(questions, list) or not isinstance(answers, dict):
            return []
        out: list[dict[str, Any]] = []
        for q_text, ans_val in answers.items():
            if not isinstance(q_text, str) or not isinstance(ans_val, str) or not ans_val.strip():
                continue
            q_obj: dict[str, Any] | None = None
            q_key: str | None = None
            for idx, q_item in enumerate(questions):
                if isinstance(q_item, dict) and q_item.get("question") == q_text:
                    q_obj = q_item
                    q_key = str(idx)
                    break
            if q_key is None:
                q_key = hashlib.sha256(q_text.encode("utf-8")).hexdigest()[:8]

            labels: set[str] = set()
            if q_obj is not None and isinstance(q_obj.get("options"), list):
                for opt in q_obj["options"]:
                    if isinstance(opt, dict) and isinstance(opt.get("label"), str):
                        labels.add(opt["label"])

            if q_obj is not None and q_obj.get("multiSelect"):
                kept_parts = [
                    part.strip()
                    for part in ans_val.split(", ")
                    if part.strip() and part.strip() not in labels
                ]
                kept_text = ", ".join(kept_parts)
            else:
                stripped_ans = ans_val.strip()
                kept_text = "" if stripped_ans in labels else stripped_ans

            if kept_text:
                out.append(
                    {
                        "source": "claude_code",
                        "native_id": f"{uuid}:{q_key}",
                        "session_id": session_id,
                        "ts": ts,
                        "cwd": cwd,
                        "branch": branch,
                        "author_class": "owner",
                        "kind": "answer",
                        "text": kept_text,
                    }
                )
        return out

    if rec.get("isMeta") or rec.get("isCompactSummary") or rec.get("isSidechain"):
        return []
    if (rec.get("turnOrigin") or "-") in _EXCLUDED_TURN_ORIGINS:
        return []
    origin = rec.get("origin")
    origin_kind = (origin.get("kind") or "human") if isinstance(origin, dict) else "human"
    if origin_kind != "human":
        return []
    if (rec.get("promptSource") or "-") == "system":
        return []

    body = _extract_body(rec.get("message"))
    if body is None:
        return []
    t = strip_system_reminders(body)

    slash_m = _SLASH_RE.search(t)
    if slash_m is not None:
        cmd = slash_m.group("x").strip().lstrip("/")
        if not _NON_WS_RE.search(cmd):
            return []
        args_m = _CMD_ARGS_RE.search(t)
        args = args_m.group("a").strip() if args_m is not None else ""
        kind = "slash"
        text = f"/{cmd}" + (f" {args}" if args else "")
    elif _BASH_HEAD_RE.search(t) is not None:
        bash_m = _BASH_BODY_RE.search(t)
        kind = "bash"
        text = bash_m.group("a") if bash_m is not None else ""
    elif CC_NOISE_RE.search(t) is not None:
        return []
    else:
        kind = "prompt"
        text = t

    if not _NON_WS_RE.search(text):
        return []

    return [
        {
            "source": "claude_code",
            "native_id": uuid,
            "session_id": session_id,
            "ts": ts,
            "cwd": cwd,
            "branch": branch,
            "author_class": "owner",
            "kind": kind,
            "text": text,
        }
    ]


def ingest_claude_code(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any],
    roots: Sequence[Path] = (),
    since: str | None = None,
    resolver: RepoResolver | None = None,
) -> IngestStats:
    """Ingest Claude Code JSONL transcripts incrementally."""
    stats = IngestStats(source="claude_code")
    repo_resolver = resolver or RepoResolver()
    since_epoch = since_to_epoch(since)
    files = _discover_jsonl_files(config, roots, since_epoch)

    for file_path in files:
        path_str = str(file_path)
        prev_row = conn.execute(
            "SELECT size, mtime, byte_offset FROM ingest_files WHERE path = ?",
            (path_str,),
        ).fetchone()
        start_offset, _ = get_file_state(conn, path_str)
        try:
            raw_lines, new_offset, size, mtime = read_incremental_jsonl_lines(
                file_path, start_offset
            )
        except (OSError, StoreInsecure):
            continue

        stats.files += 1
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
            pending.extend(_extract_events_from_record(rec))

        if (
            not raw_lines
            and prev_row is not None
            and prev_row["byte_offset"] == new_offset
            and prev_row["size"] == size
            and prev_row["mtime"] == mtime
        ):
            continue

        for row in pending:
            row["repo"] = repo_resolver.resolve(row.get("cwd"))

        truncated = size < start_offset
        with db.transaction(conn):
            for row in pending:
                ingest_event(conn, row, stats=stats)
            set_file_state(
                conn,
                path=path_str,
                source="claude_code",
                size=size,
                mtime=mtime,
                byte_offset=new_offset,
                reset=truncated,
            )

    return stats
