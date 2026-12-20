"""Local agent history ingest subcommands."""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from review_rules import db
from review_rules.ingest.claude_code import ingest_claude_code
from review_rules.ingest.claude_mem import ingest_claude_mem
from review_rules.ingest.common import IngestStats, RepoResolver
from review_rules.ingest.cursor import ingest_cursor
from review_rules.ingest.decisions import ingest_decisions
from review_rules.ingest.omp import ingest_omp
from review_rules.ingest.spool import ingest_spool
from review_rules.ingest.t3 import ingest_t3
from review_rules.paths import load_config

__all__ = [
    "ADAPTERS",
    "ALL_SOURCES",
    "register_subparsers",
    "run_ingest",
]

ALL_SOURCES: tuple[str, ...] = (
    "claude-code",
    "t3",
    "claude-mem",
    "omp",
    "cursor",
    "decisions",
    "spool",
)

ADAPTERS: dict[str, Callable[..., IngestStats]] = {
    "claude-code": ingest_claude_code,
    "t3": ingest_t3,
    "claude-mem": ingest_claude_mem,
    "omp": ingest_omp,
    "cursor": ingest_cursor,
    "decisions": ingest_decisions,
    "spool": ingest_spool,
}


def run_ingest(
    target: str,
    *,
    roots: Sequence[Path] = (),
    since: str | None = None,
) -> list[IngestStats]:
    """Run one or all local history ingest adapters."""
    sources = ALL_SOURCES if target == "all" else (target,)
    config: dict[str, Any] = load_config()
    resolver = RepoResolver()
    results: list[IngestStats] = []

    conn = db.connect()
    try:
        for src in sources:
            fn = ADAPTERS[src]
            stats = fn(conn, config=config, roots=roots, since=since, resolver=resolver)
            stats.print_summary()
            results.append(stats)
    finally:
        conn.close()
    return results


_SINCE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_since_date(value: str) -> str:
    if _SINCE_DATE_RE.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(f"Invalid --since date {value!r}; expected YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid --since date {value!r}; expected YYYY-MM-DD"
        ) from exc
    return value


def _cmd_ingest(args: argparse.Namespace) -> int:
    run_ingest(
        args.target,
        roots=args.root or (),
        since=args.since,
    )
    return 0


def register_subparsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the `ingest` subcommand on the root CLI parser."""
    p = subparsers.add_parser(
        "ingest",
        help="Ingest typed feedback and decisions from local agent history.",
    )
    p.add_argument(
        "target",
        choices=(*ALL_SOURCES, "all"),
        help="Source adapter to ingest, or 'all'.",
    )
    p.add_argument(
        "--root",
        action="append",
        type=Path,
        default=[],
        metavar="PATH",
        help="Override default discovery root (repeatable).",
    )
    p.add_argument(
        "--since",
        type=_parse_since_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="Skip transcript files with mtime older than YYYY-MM-DD.",
    )
    p.set_defaults(func=_cmd_ingest)
