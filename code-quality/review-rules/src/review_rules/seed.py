"""Seed inventory, manual seed computation, and safe candidate-rule commit CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

from review_rules import lifecycle, rules
from review_rules.paths import (
    StoreInsecure,
    get_repo_path,
    read_json_nofollow,
    read_regular_nofollow,
)
from review_rules.redact import redact_event

__all__ = [
    "DEFAULT_SEED_ROOT",
    "MAX_SEED_BYTES",
    "SeedError",
    "commit_seeds",
    "list_lessons",
    "manual_seed",
    "parse_lessons_text",
    "register_subparsers",
]

DEFAULT_SEED_ROOT = Path("~/SynologyDrive/ActiveProjects")
MAX_SEED_BYTES = 1_048_576
_SKIP_DIRS = frozenset({".git", ".venv", "node_modules"})

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_SUPERSEDED_TAG_RE = re.compile(r"\[[^\]]*\bsuperseded\b[^\]]*\]", re.IGNORECASE)
_BOLD_TAG_RE = re.compile(r"^\*\*(\[[^\]\n]+\])\*\*\s*(.*)$")
_BOLD_WRAP_RE = re.compile(r"^\*\*(\[[^\]\n]+\]\s*.*?)\*\*(?:\s+(.*))?$")
_CAT_BODY_RE = re.compile(r"^\[([^\]\n]+)\]\s*(.+)$")
_SEED_EVENT_ID_RE = re.compile(r"^seed-[0-9a-f]{16}$")


class SeedError(Exception):
    """Raised when seed input, path, schema, or safety validation fails."""


def _compute_seed_event_id(rel_source: str, line_no: int) -> str:
    digest = hashlib.sha256(f"{rel_source}#L{line_no}".encode()).hexdigest()[:16]
    return f"seed-{digest}"


def _normalize_rel_source(raw_source: str) -> str:
    norm = raw_source.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _verify_segments_no_symlink(base: Path, target: Path, *, leaf_is_dir: bool) -> None:
    rel = target.relative_to(base)
    cur = base
    parts = rel.parts
    for idx, part in enumerate(parts):
        cur = cur / part
        st = os.lstat(cur)
        if stat.S_ISLNK(st.st_mode):
            raise StoreInsecure(f"Refusing symlink segment: {cur}")
        is_last = idx == len(parts) - 1
        if not is_last or leaf_is_dir:
            if not stat.S_ISDIR(st.st_mode):
                raise StoreInsecure(f"Expected directory segment, got non-directory: {cur}")
        elif not stat.S_ISREG(st.st_mode):
            raise StoreInsecure(f"Expected regular file, got non-regular: {cur}")


def _parse_item_body(raw_body: str) -> tuple[str, str] | None:
    body = raw_body.strip()
    m_tag_bold = _BOLD_TAG_RE.match(body)
    if m_tag_bold is not None:
        body = f"{m_tag_bold.group(1)} {m_tag_bold.group(2)}".strip()
    elif body.startswith("**"):
        m_wrap = _BOLD_WRAP_RE.match(body)
        if m_wrap is not None:
            head = m_wrap.group(1).strip()
            tail = (m_wrap.group(2) or "").strip()
            body = f"{head} {tail}".strip() if tail else head

    m = _CAT_BODY_RE.match(body)
    if m is None:
        return None
    category = " ".join(m.group(1).split())
    text = " ".join(m.group(2).split())
    if not category or not text:
        return None
    if "→" in text:
        segments = [seg.strip() for seg in text.split("→")]
        if any(not seg for seg in segments):
            return None
    return category, text


def parse_lessons_text(
    text: str,
    rel_source: str,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """Parse a LESSONS.md body with tolerant grammar and redact_event filtering."""
    found = 0
    parsed = 0
    malformed = 0
    dropped_by_redaction = 0
    entries: list[dict[str, Any]] = []

    in_fence: str | None = None
    skip_heading_level: int | None = None
    current_line_no: int | None = None
    current_parts: list[str] = []
    current_skipped = False

    def _flush() -> None:
        nonlocal found, parsed, malformed, dropped_by_redaction
        if current_line_no is None:
            return
        line_no = current_line_no
        raw_body = " ".join(p for p in current_parts if p).strip()
        if current_skipped or _SUPERSEDED_TAG_RE.search(raw_body):
            return

        found += 1
        parsed_pair = _parse_item_body(raw_body)
        if parsed_pair is None:
            malformed += 1
            return

        category, item_text = parsed_pair
        cat_red = redact_event(category)
        if cat_red.action == "drop":
            dropped_by_redaction += 1
            return
        text_red = redact_event(item_text)
        if text_red.action == "drop":
            dropped_by_redaction += 1
            return

        parsed += 1
        entries.append(
            {
                "event_id": _compute_seed_event_id(rel_source, line_no),
                "source": rel_source,
                "line": line_no,
                "category": cat_red.text,
                "text": text_red.text,
            }
        )

    for idx, line in enumerate(text.splitlines(), 1):
        if current_line_no is not None:
            if line.startswith(("  ", "\t")) and line.strip():
                current_parts.append(line.strip())
                continue
            _flush()
            current_line_no = None
            current_parts = []
            current_skipped = False
            if not line.strip():
                continue

        if in_fence is not None:
            fence_char = re.escape(in_fence[0])
            if re.match(rf"^ {{0,3}}{fence_char}{{{len(in_fence)},}}[ \t]*$", line):
                in_fence = None
            continue

        fence_m = _FENCE_OPEN_RE.match(line)
        if fence_m is not None:
            fence = fence_m.group(1)
            info = line[fence_m.end() :]
            if not (fence.startswith("`") and "`" in info):
                in_fence = fence
                continue

        heading_m = _HEADING_RE.match(line)
        if heading_m is not None:
            level = len(heading_m.group(1))
            heading_lower = heading_m.group(2).lower()
            if "superseded" in heading_lower or "archive" in heading_lower:
                if skip_heading_level is None or level <= skip_heading_level:
                    skip_heading_level = level
            elif skip_heading_level is not None and level <= skip_heading_level:
                skip_heading_level = None
            continue

        if line.startswith("- "):
            current_line_no = idx
            current_parts = [line[2:].strip()]
            current_skipped = skip_heading_level is not None

    if current_line_no is not None:
        _flush()

    summary = {
        "found": found,
        "parsed": parsed,
        "malformed": malformed,
        "dropped_by_redaction": dropped_by_redaction,
    }
    return summary, entries


def list_lessons(
    *,
    root: Path | None = None,
    max_depth: int = 6,
) -> dict[str, Any]:
    """Walk root safely up to max_depth and parse all non-symlink LESSONS.md files."""
    if max_depth < 0:
        raise SeedError(f"--max-depth must be >= 0 (got {max_depth})")

    raw_root = root if root is not None else DEFAULT_SEED_ROOT
    expanded_root = Path(os.path.expanduser(str(raw_root)))
    if not expanded_root.exists():
        raise SeedError(f"Root directory not found: {expanded_root}")
    resolved_root = expanded_root.resolve()
    try:
        st_root = os.lstat(resolved_root)
    except OSError as exc:
        raise SeedError(f"Cannot inspect root directory {resolved_root}: {exc}") from exc
    if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
        raise SeedError(f"Root path is not a directory: {resolved_root}")

    files_summary: list[dict[str, Any]] = []
    all_entries: list[dict[str, Any]] = []
    totals = {
        "files": 0,
        "found": 0,
        "parsed": 0,
        "malformed": 0,
        "dropped_by_redaction": 0,
    }

    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(resolved_root)
        depth = 0 if rel_dir == Path(".") else len(rel_dir.parts)

        if depth >= max_depth:
            dirnames[:] = []
        else:
            kept: list[str] = []
            for d in sorted(dirnames):
                if d in _SKIP_DIRS:
                    continue
                child = cur_dir / d
                try:
                    st = os.lstat(child)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    continue
                kept.append(d)
            dirnames[:] = kept

        if "LESSONS.md" not in filenames:
            continue

        lessons_path = cur_dir / "LESSONS.md"
        try:
            _verify_segments_no_symlink(resolved_root, lessons_path, leaf_is_dir=False)
            raw = read_regular_nofollow(
                lessons_path,
                max_bytes=MAX_SEED_BYTES,
                require_private=False,
            )
            text = raw.decode("utf-8", errors="strict")
        except (StoreInsecure, OSError, ValueError, UnicodeDecodeError):
            continue

        rel_source = lessons_path.relative_to(resolved_root).as_posix()
        summary, entries = parse_lessons_text(text, rel_source)
        files_summary.append({"source": rel_source, **summary})
        all_entries.extend(entries)
        totals["files"] += 1
        totals["found"] += summary["found"]
        totals["parsed"] += summary["parsed"]
        totals["malformed"] += summary["malformed"]
        totals["dropped_by_redaction"] += summary["dropped_by_redaction"]

    return {
        "files": files_summary,
        "totals": totals,
        "entries": all_entries,
    }


def _resolve_manual_rel_source(source: str, root: Path | None) -> str:
    if root is not None:
        resolved_root = Path(os.path.expanduser(str(root))).resolve()
        src_candidate = Path(os.path.expanduser(source))
        abs_src = (
            (resolved_root / src_candidate).resolve()
            if not src_candidate.is_absolute()
            else src_candidate.resolve()
        )
        try:
            return abs_src.relative_to(resolved_root).as_posix()
        except ValueError:
            pass
    return _normalize_rel_source(source)


def manual_seed(
    *,
    source: str,
    line: int,
    category: str,
    text: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Compute a seed entry for a manual reference line, running redaction."""
    if line < 1:
        raise SeedError(f"--line must be >= 1 (got {line})")
    clean_cat = " ".join(category.split())
    if not clean_cat:
        raise SeedError("--category must not be empty")

    rel_source = _resolve_manual_rel_source(source, root)
    if not rel_source:
        raise SeedError("--source must not be empty")

    if text is not None:
        raw_text = text
    else:
        src_path = Path(os.path.expanduser(source))
        lexical_target: Path | None = None
        resolved_root: Path | None = None
        if root is not None:
            raw_root = Path(os.path.abspath(os.path.expanduser(str(root))))
            resolved_root = raw_root.resolve()
            if not src_path.is_absolute():
                src_path = resolved_root / src_path
            abs_src = Path(os.path.abspath(src_path))
            rel: Path | None = None
            try:
                rel = abs_src.relative_to(raw_root)
            except ValueError:
                try:
                    rel = abs_src.relative_to(resolved_root)
                except ValueError:
                    rel = None
            if rel is not None:
                lexical_target = resolved_root / rel
        target_to_read = lexical_target if lexical_target is not None else src_path
        try:
            if lexical_target is not None and resolved_root is not None:
                _verify_segments_no_symlink(resolved_root, lexical_target, leaf_is_dir=False)
            raw = read_regular_nofollow(
                target_to_read,
                max_bytes=MAX_SEED_BYTES,
                require_private=False,
            )
            lines = raw.decode("utf-8", errors="strict").splitlines()
        except StoreInsecure:
            raise
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise SeedError(f"Cannot read --source {source}: {exc}") from exc

        if line > len(lines):
            raise SeedError(f"Line {line} out of range for {source} ({len(lines)} lines)")
        raw_text = lines[line - 1]

    cat_red = redact_event(clean_cat)
    if cat_red.action == "drop":
        raise SeedError(
            f"dropped by redaction ({cat_red.dropped_reason or 'redacted'}) on category"
        )
    text_red = redact_event(raw_text)
    if text_red.action == "drop":
        raise SeedError(f"dropped by redaction ({text_red.dropped_reason or 'redacted'})")

    return {
        "event_id": _compute_seed_event_id(rel_source, line),
        "source": rel_source,
        "line": line,
        "category": cat_red.text,
        "text": text_red.text,
    }


def _check_no_local_paths(val: str, location: str) -> None:
    lower = val.lower()
    if (
        "/Users/" in val
        or "/home/" in val
        or "~/" in val
        or "synologydrive" in lower
        or "activeprojects" in lower
    ):
        raise SeedError(f"Local filesystem path pattern disallowed in {location}")


def _validate_seed_candidate(
    raw_rule: Any,
    idx: int,
    seen_ids: set[str],
) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw_rule, dict):
        raise SeedError(f"Seed[{idx}] must be a JSON object")

    rule = dict(raw_rule)
    if rule.get("status") != "candidate":
        raise SeedError(f"Seed[{idx}] must have status == 'candidate'")
    if rule.get("trial") is not True:
        raise SeedError(f"Seed[{idx}] must have trial == True")
    if "approved" in rule:
        if rule["approved"] is not None:
            raise SeedError(f"Seed[{idx}] must not have 'approved' populated")
        rule.pop("approved")

    prov = rule.get("provenance")
    if not isinstance(prov, dict) or prov.get("created_by") != "human":
        raise SeedError(f"Seed[{idx}] provenance.created_by must be 'human'")

    evidence = rule.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise SeedError(f"Seed[{idx}] evidence must be a non-empty list")
    for ev_idx, ev in enumerate(evidence):
        if not isinstance(ev, dict):
            raise SeedError(f"Seed[{idx}].evidence[{ev_idx}] must be an object")
        if ev.get("kind") != "seed":
            raise SeedError(f"Seed[{idx}].evidence[{ev_idx}].kind must be 'seed'")
        eid = ev.get("event_id")
        if not isinstance(eid, str) or _SEED_EVENT_ID_RE.fullmatch(eid) is None:
            raise SeedError(
                f"Seed[{idx}].evidence[{ev_idx}].event_id must match ^seed-[0-9a-f]{{16}}$"
            )

    rule_id = rule.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        raise SeedError(f"Seed[{idx}] missing valid string 'id'")
    if rule_id in seen_ids:
        raise SeedError(f"Duplicate rule ID in seed batch: {rule_id}")
    seen_ids.add(rule_id)

    rel_path = f"rules/{rule_id}.yaml"
    errs = rules.validate_rule(rule, rule_id)
    if errs:
        raise SeedError(f"Rule validation failed for {rule_id}: {'; '.join(errs)}")

    for field_path, val in rules.iter_rule_strings(rule):
        red = redact_event(val)
        if red.action != "keep" or red.text != val:
            raise SeedError(f"Redaction triggered on {rule_id}.{field_path}")
        _check_no_local_paths(val, f"{rule_id}.{field_path}")

    return rel_path, rule


def commit_seeds(
    *,
    from_file: Path,
    message_file: Path | None = None,
    dry_run: bool = False,
    repo_path: Path | None = None,
) -> dict[str, Any]:
    """Validate candidate seed rules and commit/push them via lifecycle.commit_rule_changes."""
    try:
        raw_payload = read_json_nofollow(
            Path(from_file),
            max_bytes=MAX_SEED_BYTES,
            require_private=False,
        )
    except StoreInsecure:
        raise
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SeedError(f"Cannot read --from-file {from_file}: {exc}") from exc

    if not isinstance(raw_payload, list) or not raw_payload:
        raise SeedError("--from-file must contain a non-empty JSON array of candidate rules")

    message_body: str | None = None
    if message_file is not None:
        try:
            raw_msg = read_regular_nofollow(
                Path(message_file),
                max_bytes=MAX_SEED_BYTES,
                require_private=False,
            )
            message_body = raw_msg.decode("utf-8", errors="strict")
        except StoreInsecure:
            raise
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise SeedError(f"Cannot read --message-file {message_file}: {exc}") from exc
        if not message_body.strip():
            message_body = None
        else:
            red_msg = redact_event(message_body)
            if red_msg.action != "keep" or red_msg.text != message_body:
                raise SeedError("Redaction triggered on --message-file body")
            _check_no_local_paths(message_body, "message_file")

    changes: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    ordered_ids: list[str] = []
    for idx, item in enumerate(raw_payload):
        rel_path, validated_rule = _validate_seed_candidate(item, idx, seen_ids)
        changes[rel_path] = validated_rule
        ordered_ids.append(validated_rule["id"])

    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    res = lifecycle.commit_rule_changes(
        target_repo,
        changes,
        "rules: seed candidates from LESSONS.md",
        body_extra=message_body,
        refuse_existing=True,
        dry_run=dry_run,
    )
    return {
        "dry_run": dry_run,
        "committed": res.committed,
        "pushed": res.pushed,
        "commit_sha": res.commit_sha,
        "count": len(changes),
        "ids": ordered_ids,
    }


def _cmd_seed_list(args: argparse.Namespace) -> int:
    try:
        res = list_lessons(root=args.root, max_depth=int(args.max_depth))
    except SeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res))
    else:
        for f in res["files"]:
            print(
                f"{f['source']}: found={f['found']} parsed={f['parsed']} "
                f"malformed={f['malformed']} dropped_by_redaction={f['dropped_by_redaction']}"
            )
        t = res["totals"]
        print(
            f"TOTAL ({t['files']} files): found={t['found']} parsed={t['parsed']} "
            f"malformed={t['malformed']} dropped_by_redaction={t['dropped_by_redaction']}"
        )
    return 0


def _cmd_seed_manual(args: argparse.Namespace) -> int:
    try:
        entry = manual_seed(
            source=args.source,
            line=int(args.line),
            category=args.category,
            text=args.text,
            root=args.root,
        )
    except SeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(entry))
    else:
        print(f"event_id: {entry['event_id']}")
        print(f"source:   {entry['source']}#L{entry['line']}")
        print(f"category: {entry['category']}")
        print(f"text:     {entry['text']}")
    return 0


def _cmd_seed_commit(args: argparse.Namespace) -> int:
    try:
        res = commit_seeds(
            from_file=args.from_file,
            message_file=args.message_file,
            dry_run=bool(args.dry_run),
            repo_path=args.repo,
        )
    except lifecycle.PushFailedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("pushed: no")
        return 1
    except (SeedError, lifecycle.LifecycleError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        if not args.dry_run:
            print("pushed: no")
        return 1

    if args.dry_run:
        print(f"dry-run: {res['count']} candidate(s) validated (no files written)")
        for rid in res["ids"]:
            print(f"  {rid}")
        return 0

    print(f"committed: {res['count']} candidate(s) ({res.get('commit_sha') or 'unknown'})")
    print("pushed: yes" if res["pushed"] else "pushed: no")
    return 0


def register_subparsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `seed` subcommand group (`list`, `manual`, `commit`)."""
    seed_p = subparsers.add_parser(
        "seed",
        help="Inventory LESSONS.md files, compute manual seeds, and commit candidate rules.",
    )
    seed_sub = seed_p.add_subparsers(dest="seed_command")

    list_p = seed_sub.add_parser("list", help="Inventory LESSONS.md entries under a root.")
    list_p.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_SEED_ROOT,
        help="Root directory to scan (default: ~/SynologyDrive/ActiveProjects).",
    )
    list_p.add_argument(
        "--max-depth",
        type=int,
        default=6,
        help="Maximum subdirectory depth to traverse (default: 6).",
    )
    list_p.add_argument("--json", action="store_true", help="Output JSON.")
    list_p.set_defaults(func=_cmd_seed_list)

    manual_p = seed_sub.add_parser(
        "manual",
        help="Compute a seed event_id and redacted entry for a single source line.",
    )
    manual_p.add_argument("--source", required=True, help="Relative or absolute source file path.")
    manual_p.add_argument("--line", required=True, type=int, help="1-based line number.")
    manual_p.add_argument("--category", required=True, help="Lesson category label.")
    manual_p.add_argument(
        "--text",
        default=None,
        help="Optional override text (does not require --source on disk).",
    )
    manual_p.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Optional root path for computing relative source paths.",
    )
    manual_p.add_argument("--json", action="store_true", help="Output JSON.")
    manual_p.set_defaults(func=_cmd_seed_manual)

    commit_p = seed_sub.add_parser(
        "commit",
        help="Validate and commit candidate rules from a JSON array file.",
    )
    commit_p.add_argument("--from-file", required=True, type=Path, help="JSON array of rules.")
    commit_p.add_argument(
        "--message-file",
        default=None,
        type=Path,
        help="Optional generic commit-body rationale file.",
    )
    commit_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate candidates and repo collisions without modifying the rules repo.",
    )
    commit_p.add_argument(
        "--repo",
        default=None,
        type=Path,
        help="Rules repository path (defaults to REVIEW_RULES_REPO).",
    )
    commit_p.set_defaults(func=_cmd_seed_commit)

    seed_p.set_defaults(func=lambda _args: (seed_p.print_help(), 0)[1])
