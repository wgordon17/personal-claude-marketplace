"""Local agent history ingest subcommands."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from review_rules import db
from review_rules.ingest.claude_code import ingest_claude_code
from review_rules.ingest.claude_mem import ingest_claude_mem
from review_rules.ingest.common import IngestStats, RepoResolver
from review_rules.ingest.cursor import ingest_cursor
from review_rules.ingest.decisions import ingest_decisions
from review_rules.ingest.github import (
    GitHubIngestStats,
    ingest_github,
    validate_date_iso,
    validate_repo_slug,
    validate_slug_segment,
)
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
    "github",
    "spool",
)

ADAPTERS: dict[str, Callable[..., IngestStats]] = {
    "claude-code": ingest_claude_code,
    "t3": ingest_t3,
    "claude-mem": ingest_claude_mem,
    "omp": ingest_omp,
    "cursor": ingest_cursor,
    "decisions": ingest_decisions,
    "github": ingest_github,
    "spool": ingest_spool,
}


def run_ingest(
    target: str,
    *,
    roots: Sequence[Path] = (),
    since: str | None = None,
    orgs: Sequence[str] = (),
    repos: Sequence[str] = (),
) -> list[IngestStats]:
    """Run one or all local history and GitHub ingest adapters."""
    sources = ALL_SOURCES if target == "all" else (target,)
    config: dict[str, Any] = load_config()
    resolver = RepoResolver()
    results: list[IngestStats] = []

    conn = db.connect()
    try:
        for src in sources:
            fn = ADAPTERS[src]
            if src == "github":
                stats = fn(
                    conn,
                    config=config,
                    roots=roots,
                    since=since,
                    resolver=resolver,
                    orgs=orgs,
                    repos=repos,
                )
            else:
                stats = fn(conn, config=config, roots=roots, since=since, resolver=resolver)
            stats.print_summary()
            results.append(stats)
    finally:
        conn.close()
    return results


def _parse_since_date(value: str) -> str:
    try:
        return validate_date_iso(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid --since date {value!r}; expected YYYY-MM-DD"
        ) from exc


def _parse_org_slug(value: str) -> str:
    try:
        return validate_slug_segment(value, label="org")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_repo_slug(value: str) -> str:
    try:
        owner, name = validate_repo_slug(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return f"{owner}/{name}"


def _cmd_ingest(args: argparse.Namespace) -> int:
    try:
        results = run_ingest(
            args.target,
            roots=args.root or (),
            since=args.since,
            orgs=args.org or (),
            repos=args.repo or (),
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if any(isinstance(s, GitHubIngestStats) and s.all_repo_searches_failed for s in results):
        print("error: all GitHub searches failed for the requested repos", file=sys.stderr)
        return 1
    return 0


def register_subparsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the `ingest` subcommand on the root CLI parser."""
    p = subparsers.add_parser(
        "ingest",
        help="Ingest typed feedback and decisions from local agent history and GitHub.",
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
        help=(
            "Skip transcript files with mtime older than YYYY-MM-DD (or GitHub PRs updated before)."
        ),
    )
    target_scope = p.add_mutually_exclusive_group()
    target_scope.add_argument(
        "--org",
        action="append",
        type=_parse_org_slug,
        default=[],
        metavar="ORG",
        help="Override configured github_orgs for GitHub ingest (repeatable).",
    )
    target_scope.add_argument(
        "--repo",
        action="append",
        type=_parse_repo_slug,
        default=[],
        metavar="OWNER/REPO",
        help="Target specific OWNER/REPO instead of org search for GitHub ingest (repeatable).",
    )
    p.set_defaults(func=_cmd_ingest)
