"""Tests for safe-clean proof verifiers, TOCTOU re-verification, backup/restore, audit, and caps."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import safe_clean  # noqa: E402
from safe_clean_lib import proofs  # noqa: E402
from safe_clean_lib.audit import (  # noqa: E402
    AuditError,
    CapExceededError,
    acquire_cleaner_lock,
    append_audit_record,
    check_blast_radius,
    effective_caps,
    incomplete_pending_entries,
    load_dry_run_plan,
    save_dry_run_plan,
)
from safe_clean_lib.fs_safety import (  # noqa: E402
    OpenFdError,
    SafetyError,
    create_scratch_dir,
    safe_remove_tree_nofollow,
)
from safe_clean_lib.policy import Policy, PolicyError, default_policy_dict, load_policy  # noqa: E402
from safe_clean_lib.proofs import (  # noqa: E402
    ProofError,
    ProofWalkError,
    apply_branch_delete,
    apply_docker_delete,
    apply_legacy_cache_delete,
    apply_scratch_cache_delete,
    apply_stash_delete,
    apply_worktree_delete,
    discover_stashes,
    expire_backup_refs,
    prove_branch,
    prove_docker,
    prove_legacy_cache_entry,
    prove_scratch_caches,
    prove_worktree,
    restore_backup_ref,
    walk_size_and_max_mtime,
)
from safe_clean_lib.registry import (  # noqa: E402
    connect_registry,
    generate_entry_id,
    get_entry,
    mark_session_ended,
    register_entry,
    upsert_session,
)


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = dict(os.environ)
    merged_env.setdefault("GIT_AUTHOR_NAME", "Test User")
    merged_env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    merged_env.setdefault("GIT_COMMITTER_NAME", "Test User")
    merged_env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    # Disable commit signing in ephemeral test repos.
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}")
    return proc.stdout.strip()


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare origin repo and a local clone on branch `main`."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    (repo / ".gitignore").write_text(
        ".pytest_cache/\n.SynologyWorkingDirectory/\nhack/\n.env\n*.key\n*_Conflict*\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "push", "-u", "origin", "main")
    return repo, origin


def _write_policy(config_dir: Path, **overrides: object) -> Policy:
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(config_dir, 0o700)
    data = default_policy_dict()
    data["protected_docker_prefixes"] = ["keep-stack-", "protected-db"]
    data.update(overrides)
    policy_path = config_dir / "policy.json"
    policy_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(policy_path, 0o600)
    return load_policy(config_dir, require_docker_prefixes=True)


def _set_tree_mtime(root: Path, epoch: float) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                os.utime(p, (epoch, epoch))
        for name in dirnames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                os.utime(p, (epoch, epoch))
    os.utime(root, (epoch, epoch))


def _create_t3_db(
    db_path: Path, rows: list[tuple[str, str | None, str | None, dict[str, object]]]
) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY,
            archived_at TEXT,
            deleted_at TEXT,
            payload_json TEXT NOT NULL
        )
        """
    )
    for tid, archived_at, deleted_at, payload in rows:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
            (tid, archived_at, deleted_at, json.dumps(payload)),
        )
    conn.commit()
    conn.close()


def _make_fake_docker(tmp_path: Path, state_file: Path, log_file: Path) -> Path:
    """Create a real executable fake `docker` program backed by JSON state."""
    script = tmp_path / "fake-docker"
    script.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path

state_path = Path({str(state_file)!r})
log_path = Path({str(log_file)!r})
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as lf:
    lf.write(json.dumps(args) + "\\n")

state = json.loads(state_path.read_text(encoding="utf-8"))

if args[:2] == ["ps", "-a"]:
    for c in state.get("containers", []):
        print(json.dumps({{"ID": c["Id"], "Names": c.get("Name", "")}}))
    for vcid in state.get("ps_only_vanished_ids", []):
        print(json.dumps({{"ID": vcid, "Names": ""}}))
    sys.exit(0)

if args[:1] == ["images"]:
    for img in state.get("images", []):
        tags = img.get("RepoTags") or []
        repo, tag = "<none>", "<none>"
        if tags and isinstance(tags[0], str) and ":" in tags[0]:
            repo, tag = tags[0].rsplit(":", 1)
        print(json.dumps({{"ID": img["Id"], "Repository": repo, "Tag": tag}}))
    sys.exit(0)

if args[:2] == ["volume", "ls"]:
    for vol in state.get("volumes", []):
        print(json.dumps({{"Name": vol["Name"]}}))
    sys.exit(0)

if args[:2] == ["system", "df"]:
    for row in state.get("df", []):
        print(json.dumps(row))
    sys.exit(0)

if args[:2] == ["inspect", "--type"]:
    obj_type = args[2]
    if state.get("inspect_error") and obj_type == state.get("inspect_error_type", "container"):
        print(state["inspect_error"], file=sys.stderr)
        sys.exit(1)
    ids = [a for a in args[3:] if a != "--"]
    key = {{"container": "containers", "image": "images", "volume": "volumes"}}[obj_type]
    id_field = "Name" if obj_type == "volume" else "Id"
    by_id = {{item[id_field]: item for item in state.get(key, [])}}
    out = []
    missing = []
    for oid in ids:
        if oid not in by_id:
            missing.append(oid)
        else:
            out.append(by_id[oid])
    if missing:
        wrong_tok = state.get("inspect_wrong_stderr_token")
        if wrong_tok:
            print(f"Error: No such object: {{wrong_tok}}", file=sys.stderr)
        else:
            for oid in missing:
                print(f"Error: No such {{obj_type}}: {{oid}}", file=sys.stderr)
        if state.get("inspect_empty_array_on_missing"):
            print("[]")
        elif state.get("partial_inspect_json", True):
            print(json.dumps(out))
        sys.exit(1)
    if (
        state.get("inspect_single_error")
        and len(ids) == 1
        and ids[0] == state.get("inspect_single_error_id")
    ):
        print(state["inspect_single_error"], file=sys.stderr)
        sys.exit(1)
    print(json.dumps(out))
    sys.exit(0)

if args[:1] == ["run"]:
    if state.get("run_error"):
        print(state["run_error"], file=sys.stderr)
        sys.exit(1)
    mounts = []
    for idx, tok in enumerate(args):
        if tok == "--mount" and idx + 1 < len(args):
            src, dst = "", ""
            for kv in args[idx + 1].split(","):
                if kv.startswith("source="):
                    src = kv[len("source="):]
                elif kv.startswith("target="):
                    dst = kv[len("target="):]
            mounts.append((src, dst))
    err_vols = set(state.get("run_error_on_vols", []))
    for src, _dst in mounts:
        if src in err_vols:
            print(f"ls: cannot open directory: Permission denied ({{src}})", file=sys.stderr)
            sys.exit(1)
    if state.get("run_stderr"):
        print(state["run_stderr"], file=sys.stderr)
    vol_contents = state.get("volume_contents", {{}})
    if len(mounts) > 1:
        for src, dst in mounts:
            entries = vol_contents.get(src, [])
            status = "NONEMPTY" if entries else "EMPTY"
            print(f"{{status}} {{dst}}")
    elif len(mounts) == 1:
        vname = mounts[0][0]
        if vname in vol_contents:
            for entry in vol_contents[vname]:
                print(entry)
    sys.exit(0)

if args[:1] == ["rm"]:
    ids = [a for a in args[1:] if a != "--" and not a.startswith("-")]
    state["containers"] = [c for c in state.get("containers", []) if c["Id"] not in ids]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args[:1] == ["rmi"]:
    ids = [a for a in args[1:] if a != "--" and not a.startswith("-")]
    state["images"] = [i for i in state.get("images", []) if i["Id"] not in ids]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args[:2] == ["volume", "rm"]:
    ids = [a for a in args[2:] if a != "--" and not a.startswith("-")]
    state["volumes"] = [v for v in state.get("volumes", []) if v["Name"] not in ids]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args[:2] == ["builder", "prune"]:
    state["df"] = [r for r in state.get("df", []) if r.get("Type") != "Build Cache"]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

print(f"unexpected fake docker args: {{args}}", file=sys.stderr)
sys.exit(1)
""",
        encoding="utf-8",
    )
    os.chmod(script, 0o700)
    return script


# ---------------------------------------------------------------------------
# Worktree proofs & TOCTOU tests
# ---------------------------------------------------------------------------


class TestWorktreeProofs:
    def test_clean_pushed_worktree_passes_and_deletes(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        wt = tmp_path / "wt-clean"
        _git(repo, "worktree", "add", "-b", "feat/clean", str(wt), "main")
        (wt / "note.txt").write_text("hello\n", encoding="utf-8")
        _git(wt, "add", "note.txt")
        _git(wt, "commit", "-m", "add note")
        _git(wt, "push", "-u", "origin", "feat/clean")
        # Allowlisted ignored files should NOT block removal.
        (wt / ".pytest_cache").mkdir()
        (wt / ".pytest_cache" / "v").write_text("ok", encoding="utf-8")
        (wt / ".SynologyWorkingDirectory").mkdir()
        (wt / ".SynologyWorkingDirectory" / "tmp").write_text("ok", encoding="utf-8")

        old_ts = time.time() - 72 * 3600
        _set_tree_mtime(wt, old_ts)

        policy = _write_policy(tmp_path / "cfg")
        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])

        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert cand.eligible, cand.skip_reason

        state_dir = tmp_path / "state"
        res = apply_worktree_delete(
            cand.to_plan_item(),
            policy,
            run_id="run-0000000000000001",
            state_dir=state_dir,
            t3_db_path=t3_db,
            open_paths_fn=set,
            cwd=tmp_path,
        )
        assert res.status == "skipped"
        assert "automatic worktree deletion disabled" in (res.skip_reason or "")
        assert "git -C" in (res.skip_reason or "")
        assert wt.exists()

    def test_dirty_untracked_unpushed_locked_cwd_main_nongit_all_blocked(
        self, tmp_path: Path
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])
        old_ts = time.time() - 72 * 3600

        # Non-git directory
        nongit = tmp_path / "plain-dir"
        nongit.mkdir()
        assert not prove_worktree(
            nongit, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path
        ).eligible

        # Main worktree
        main_c = prove_worktree(repo, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not main_c.eligible
        assert "main worktree" in (main_c.skip_reason or "")

        # Worktree with various blockers
        wt = tmp_path / "wt-check"
        _git(repo, "worktree", "add", "-b", "feat/check", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/check")
        _set_tree_mtime(wt, old_ts)

        # CWD inside worktree
        cwd_c = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=wt)
        assert not cwd_c.eligible
        assert "working directory" in (cwd_c.skip_reason or "")

        # Open FD
        fd_c = prove_worktree(
            wt, policy, open_paths={str(wt.resolve() / "README.md")}, t3_db_path=t3_db, cwd=tmp_path
        )
        assert not fd_c.eligible
        assert "open file descriptors" in (fd_c.skip_reason or "")

        # Dirty tracked file
        (wt / "README.md").write_text("modified\n", encoding="utf-8")
        _set_tree_mtime(wt, old_ts)
        dirty_c = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not dirty_c.eligible
        assert "uncommitted" in (dirty_c.skip_reason or "")
        _git(wt, "checkout", "--", "README.md")

        # Untracked file
        (wt / "untracked.txt").write_text("x\n", encoding="utf-8")
        _set_tree_mtime(wt, old_ts)
        untr_c = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not untr_c.eligible
        assert "untracked" in (untr_c.skip_reason or "")
        (wt / "untracked.txt").unlink()

        # Unpushed commit
        (wt / "local.txt").write_text("local\n", encoding="utf-8")
        _git(wt, "add", "local.txt")
        _git(wt, "commit", "-m", "unpushed")
        _set_tree_mtime(wt, old_ts)
        unp_c = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not unp_c.eligible
        assert "unpushed" in (unp_c.skip_reason or "")
        _git(wt, "push", "-u", "origin", "feat/check")

        # Locked worktree
        _git(repo, "worktree", "lock", str(wt))
        _set_tree_mtime(wt, old_ts)
        lock_c = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not lock_c.eligible
        assert "locked" in (lock_c.skip_reason or "")
        _git(repo, "worktree", "unlock", str(wt))

        # Detached HEAD unpushed
        wt_det = tmp_path / "wt-detached"
        _git(repo, "worktree", "add", "--detach", str(wt_det), "main")
        (wt_det / "det.txt").write_text("det\n", encoding="utf-8")
        _git(wt_det, "add", "det.txt")
        _git(wt_det, "commit", "-m", "detached unpushed")
        _set_tree_mtime(wt_det, old_ts)
        det_c = prove_worktree(wt_det, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not det_c.eligible
        assert "detached HEAD" in (det_c.skip_reason or "")

    @pytest.mark.parametrize(
        "rel_path",
        ["hack/PROJECT.md", ".env", "secret.key", "doc_Conflict.txt"],
    )
    def test_unrecognized_ignored_files_block_worktree(self, tmp_path: Path, rel_path: str) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        wt = tmp_path / "wt-ign"
        _git(repo, "worktree", "add", "-b", "feat/ign", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/ign")
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("keep me\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg")
        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])

        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "unrecognized ignored file" in (cand.skip_reason or "")

    @pytest.mark.parametrize(
        ("rel_path", "globs"),
        [
            ("build/.env.local", None),
            ("build/sub/secret.key", None),
            ("build/sub/hack/PROJECT.md", None),
            ("build/doc_Conflict.txt", None),
            ("build/.env.d/settings", None),
            # Glob targets a sub-path, so the match happens inside the collapsed dir.
            ("build/out/sub/secret.key", ["build/out/"]),
        ],
    )
    def test_protected_entry_in_disposable_ignored_dir_blocks_worktree(
        self, tmp_path: Path, rel_path: str, globs: list[str] | None
    ) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        overrides = {} if globs is None else {"disposable_ignored_globs": globs}
        policy = _write_policy(tmp_path / "cfg", **overrides)
        (wt / "build" / "out" / "sub").mkdir(parents=True)
        (wt / "build" / "out" / "sub" / "app.o").write_text("obj", encoding="utf-8")
        old_ts = time.time() - 72 * 3600
        _set_tree_mtime(wt, old_ts)
        clean = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert clean.eligible, clean.skip_reason

        # Added after the dry-run: both a fresh proof and the pre-apply re-check must refuse.
        protected = wt / rel_path
        protected.parent.mkdir(parents=True, exist_ok=True)
        protected.write_text("keep me\n", encoding="utf-8")
        _set_tree_mtime(wt, old_ts)
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "(protected)" in (cand.skip_reason or "")

        res = apply_worktree_delete(
            clean.to_plan_item(),
            policy,
            run_id="run-0000000000000001",
            state_dir=tmp_path / "state",
            t3_db_path=t3_db,
            open_paths_fn=set,
            cwd=tmp_path,
        )
        assert res.status == "skipped"
        assert protected.read_text(encoding="utf-8") == "keep me\n"

    def test_protected_entry_beside_tracked_file_blocks_worktree(self, tmp_path: Path) -> None:
        # A tracked file stops git collapsing build/, so the protected file is listed itself.
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        (wt / "build").mkdir()
        (wt / "build" / "tracked.txt").write_text("t\n", encoding="utf-8")
        _git(wt, "add", "-f", "build/tracked.txt")
        _git(wt, "commit", "-m", "track file in build")
        _git(wt, "push", "origin", "feat/build")
        (wt / "build" / ".env.local").write_text("keep me\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg")
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "build/.env.local (protected)" in (cand.skip_reason or "")

    def test_symlink_in_disposable_ignored_dir_fails_closed(self, tmp_path: Path) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.key").write_text("k", encoding="utf-8")
        (wt / "build" / "sub").mkdir(parents=True)
        link = wt / "build" / "sub" / "escape"
        link.symlink_to(outside)
        old_ts = time.time() - 72 * 3600
        os.utime(link, (old_ts, old_ts), follow_symlinks=False)
        _set_tree_mtime(wt, old_ts)

        policy = _write_policy(tmp_path / "cfg")
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        # The link itself is reported; its target is never inspected.
        assert "symlink: build/sub/escape" in (cand.skip_reason or "")
        assert "secret.key" not in (cand.skip_reason or "")

    @pytest.mark.parametrize(
        ("entry", "expected"),
        [
            ("build/link", "symlink: build/link"),
            ("build/fifo", "special file: build/fifo"),
            ("fifo", "special file: fifo"),
        ],
    )
    def test_non_regular_entry_beside_tracked_file_blocks_worktree(
        self, tmp_path: Path, entry: str, expected: str
    ) -> None:
        # A tracked file stops git collapsing build/: links are listed alone, FIFOs not at all.
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        (wt / "build").mkdir()
        (wt / "build" / "tracked.txt").write_text("t\n", encoding="utf-8")
        _git(wt, "add", "-f", "build/tracked.txt")
        _git(wt, "commit", "-m", "track file in build")
        _git(wt, "push", "origin", "feat/build")
        (wt / "build" / "app.o").write_text("obj", encoding="utf-8")
        old_ts = time.time() - 72 * 3600
        _set_tree_mtime(wt, old_ts)
        policy = _write_policy(tmp_path / "cfg")
        clean = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert clean.eligible, clean.skip_reason

        path = wt / entry
        if path.name == "link":
            outside = tmp_path / "outside"
            outside.mkdir()
            path.symlink_to(outside)
        else:
            os.mkfifo(path)
        os.utime(path, (old_ts, old_ts), follow_symlinks=False)
        _set_tree_mtime(wt, old_ts)
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert expected in (cand.skip_reason or "")

        res = apply_worktree_delete(
            clean.to_plan_item(),
            policy,
            run_id="run-0000000000000001",
            state_dir=tmp_path / "state",
            t3_db_path=t3_db,
            open_paths_fn=set,
            cwd=tmp_path,
        )
        assert res.status == "skipped"
        assert os.path.lexists(path)

    def test_disposable_ignored_file_at_worktree_root_stays_eligible(self, tmp_path: Path) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        (wt / ".gitignore").write_text("build/\n*.tmpout\n", encoding="utf-8")
        _git(wt, "commit", "-am", "ignore root output")
        _git(wt, "push", "origin", "feat/build")
        (wt / "a.tmpout").write_text("x", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg", disposable_ignored_globs=["*.tmpout"])
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert cand.eligible, cand.skip_reason

    @pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
    def test_unreadable_dir_in_disposable_ignored_dir_fails_closed(self, tmp_path: Path) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        locked = wt / "build" / "locked"
        locked.mkdir(parents=True)
        (locked / "secret.key").write_text("k", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg")
        locked.chmod(0o000)
        try:
            cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        finally:
            locked.chmod(0o700)
        assert not cand.eligible
        assert "cannot inspect ignored directory build/locked/" in (cand.skip_reason or "")

    def test_cr_dirname_in_git_status_z_is_not_normalized_to_lf(self, tmp_path: Path) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        (wt / ".gitignore").write_text("*/build/\n", encoding="utf-8")
        _git(wt, "commit", "-am", "ignore nested build")
        _git(wt, "push", "origin", "feat/build")
        (wt / "a\n" / "build").mkdir(parents=True)
        (wt / "a\n" / "build" / "app.o").write_text("obj", encoding="utf-8")
        (wt / "a\r" / "build").mkdir(parents=True)
        (wt / "a\r" / "build" / "secret.key").write_text("keep", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg", disposable_ignored_globs=["build/"])
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "(protected)" in (cand.skip_reason or "")

    @pytest.mark.parametrize(
        "rel_path",
        [
            "build/Hack/PROJECT.md",
            "build/.ENV",
            "build/secret.KEY",
            "build/doc_CONFLICT_1.txt",
            "build/nested/.git/HEAD",
            "build/nested-wt/.git",
        ],
    )
    def test_case_variant_protected_and_nested_git_inside_disposable_dir_block(
        self, tmp_path: Path, rel_path: str
    ) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("keep\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg", disposable_ignored_globs=["build/"])
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "(protected)" in (cand.skip_reason or "")

    def test_ignored_file_became_directory_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        swapped = wt / "notes.tmp"
        swapped.mkdir()
        (swapped / "secret.key").write_text("keep\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        orig_run = proofs._run_cmd

        def _fake_run(argv, **kwargs):
            if "status" in argv and "--porcelain=v2" in argv:
                return subprocess.CompletedProcess(
                    args=list(argv),
                    returncode=0,
                    stdout="! notes.tmp\x00",
                    stderr="",
                )
            return orig_run(argv, **kwargs)

        monkeypatch.setattr(proofs, "_run_cmd", _fake_run)
        policy = _write_policy(tmp_path / "cfg", disposable_ignored_globs=["*.tmp", "*.tmp/"])
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "ignored file became a directory" in (cand.skip_reason or "")

    def test_non_utf8_filename_in_git_status_z_decoded_losslessly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_run_cmd(..., preserve_newlines=True) decodes non-UTF-8 bytes via os.fsdecode."""
        raw_path = b"build/bad-\xff-name.key"

        def _fake_subprocess_run(argv, **kwargs):
            assert kwargs.get("text") is False
            return subprocess.CompletedProcess(
                args=list(argv),
                returncode=0,
                stdout=b"! " + raw_path + b"\x00",
                stderr=b"",
            )

        monkeypatch.setattr(proofs.subprocess, "run", _fake_subprocess_run)
        proc = proofs._run_cmd(["git", "status", "-z"], preserve_newlines=True)
        assert proc.stdout == f"! {os.fsdecode(raw_path)}\x00"

    @pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
    def test_assume_unchanged_and_skip_worktree_block_worktree(
        self, tmp_path: Path, flag: str
    ) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        _git(wt, "update-index", flag, "README.md")
        (wt / "README.md").write_text("local hidden edit\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg")
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "assume-unchanged/skip-worktree" in (cand.skip_reason or "")

    def test_non_empty_uninitialized_submodule_blocks_worktree(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        sub_origin = tmp_path / "sub-origin.git"
        sub_origin.mkdir()
        _git(sub_origin, "init", "--bare", "-b", "main")
        sub_seed = tmp_path / "sub-seed"
        sub_seed.mkdir()
        _git(sub_seed, "init", "-b", "main")
        (sub_seed / "lib.txt").write_text("v1\n", encoding="utf-8")
        _git(sub_seed, "add", "lib.txt")
        _git(sub_seed, "commit", "-m", "sub init")
        _git(sub_seed, "remote", "add", "origin", str(sub_origin))
        _git(sub_seed, "push", "-u", "origin", "main")

        _git(
            repo,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(sub_origin),
            "deps/vendor",
        )
        _git(repo, "commit", "-m", "add submodule")
        _git(repo, "push", "origin", "main")

        wt = tmp_path / "wt-uninit-sub"
        _git(repo, "worktree", "add", "-b", "feat/uninit-sub", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/uninit-sub")
        # Leave submodule uninitialized, but drop a user file inside deps/vendor/.
        (wt / "deps" / "vendor").mkdir(parents=True, exist_ok=True)
        (wt / "deps" / "vendor" / ".env").write_text("SECRET=1\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])
        policy = _write_policy(tmp_path / "cfg")
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "uninitialized submodule deps/vendor is non-empty" in (cand.skip_reason or "")

    def test_gitlink_without_gitmodules_and_whitespace_submodule_block_worktree(
        self, tmp_path: Path
    ) -> None:
        # 1. Gitlink in index without .gitmodules blocks worktree removal.
        repo, _ = _init_repo_with_origin(tmp_path)
        sub_oid = _git(repo, "rev-parse", "HEAD")
        _git(
            repo,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{sub_oid},orphan-gitlink",
        )
        _git(repo, "commit", "-m", "add bare gitlink")
        _git(repo, "push", "origin", "main")
        wt = tmp_path / "wt-gitlink"
        _git(repo, "worktree", "add", "-b", "feat/gitlink", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/gitlink")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])
        policy = _write_policy(tmp_path / "cfg")
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "gitlink present without .gitmodules" in (cand.skip_reason or "")

        # 2. Submodule path with leading space is preserved (not stripped) and blocks if non-empty.
        _git(wt, "rm", "--cached", "orphan-gitlink")
        (wt / ".gitmodules").write_text(
            '[submodule " vendor"]\n\tpath = " vendor"\n\turl = https://example.com/v.git\n',
            encoding="utf-8",
        )
        _git(wt, "add", ".gitmodules")
        _git(
            wt,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{sub_oid}, vendor",
        )
        _git(wt, "commit", "-m", "add space submodule")
        _git(wt, "push", "origin", "feat/gitlink")
        (wt / " vendor").mkdir(parents=True, exist_ok=True)
        (wt / " vendor" / "keep.txt").write_text("user work\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        cand2 = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand2.eligible
        assert "uninitialized submodule  vendor is non-empty" in (cand2.skip_reason or "")

    def test_apply_worktree_delete_never_deletes_or_prunes_unrelated_worktree(
        self, tmp_path: Path
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        wt_a = tmp_path / "wt-a"
        wt_b = tmp_path / "wt-b"
        _git(repo, "worktree", "add", "-b", "feat/a", str(wt_a), "main")
        _git(wt_a, "push", "-u", "origin", "feat/a")
        _git(repo, "worktree", "add", "-b", "feat/b", str(wt_b), "main")
        _git(wt_b, "push", "-u", "origin", "feat/b")
        _set_tree_mtime(wt_a, time.time() - 72 * 3600)

        wt_b_away = tmp_path / "wt-b-away"
        wt_b.rename(wt_b_away)

        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])
        policy = _write_policy(tmp_path / "cfg")
        cand_a = prove_worktree(wt_a, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert cand_a.eligible

        res = apply_worktree_delete(
            cand_a.to_plan_item(),
            policy,
            run_id="run-0000000000000101",
            state_dir=tmp_path / "state",
            t3_db_path=t3_db,
            open_paths_fn=set,
            cwd=tmp_path,
        )
        assert res.status == "skipped"
        assert "automatic worktree deletion disabled" in (res.skip_reason or "")
        assert wt_a.exists()
        wt_b_away.rename(wt_b)
        assert _git(wt_b, "status", "--porcelain") == ""

    def test_bare_git_repo_inside_disposable_dir_blocks_worktree(self, tmp_path: Path) -> None:
        wt, t3_db = self._worktree_with_ignored_build(tmp_path)
        _git(wt, "init", "--bare", "-b", "main", str(wt / "build" / "mirror.git"))
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg", disposable_ignored_globs=["build/"])
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "bare git repository" in (cand.skip_reason or "")

    def test_docker_container_inherited_session_label_and_case_insensitive_prefix(
        self, tmp_path: Path
    ) -> None:
        state_dir = tmp_path / "state"
        conn = connect_registry(state_dir, create=True)
        upsert_session(conn, "sess-img")
        mark_session_ended(conn, "sess-img")
        conn.close()

        docker_state = {
            "containers": [
                {
                    "Id": "cid-inherited",
                    "Name": "/user-mine",
                    "Image": "sha256:agent-img",
                    "State": {"Running": False, "Status": "exited"},
                    "Config": {
                        "Image": "app:latest",
                        "Labels": {"dev-guard.session": "sess-img"},
                    },
                    "Mounts": [],
                },
                {
                    "Id": "cid-mixedcase",
                    "Name": "/Prod-db",
                    "Image": "sha256:base-img",
                    "State": {"Running": False, "Status": "exited"},
                    "Config": {
                        "Image": "postgres:16",
                        "Labels": {"dev-guard.session": "sess-img"},
                    },
                    "Mounts": [],
                },
            ],
            "images": [
                {
                    "Id": "sha256:agent-img",
                    "RepoTags": ["app:latest"],
                    "Size": 5000,
                    "Created": "2026-12-29T00:00:00Z",
                    "Config": {"Labels": {"dev-guard.session": "sess-img"}},
                },
            ],
            "volumes": [],
            "df": [],
        }
        sf = tmp_path / "docker-inh.json"
        sf.write_text(json.dumps(docker_state), encoding="utf-8")
        fake_docker = _make_fake_docker(tmp_path, sf, tmp_path / "docker-inh.log")
        policy = _write_policy(tmp_path / "cfg", protected_docker_prefixes=["prod-"])

        cands = prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        by_target = {c.target: c for c in cands}
        assert not by_target["container:user-mine"].eligible
        assert "inherited" in (by_target["container:user-mine"].skip_reason or "")
        assert not by_target["container:Prod-db"].eligible
        assert "protected_docker_prefixes" in (by_target["container:Prod-db"].skip_reason or "")

        # apply_docker_delete also re-checks image-label inheritance and skips.
        apply_res = apply_docker_delete(
            {
                "target": "container:user-mine",
                "proof": "stale",
                "precondition": {
                    "docker_type": "container",
                    "object_id": "cid-inherited",
                    "session_id": "sess-img",
                },
            },
            policy,
            run_id="run-0000000000000102",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert apply_res.status == "skipped"
        assert "inherited" in (apply_res.skip_reason or "")

    @staticmethod
    def _worktree_with_ignored_build(tmp_path: Path) -> tuple[Path, Path]:
        """Create a clean, pushed worktree that ignores `build/`, plus an empty T3 DB."""
        repo, _ = _init_repo_with_origin(tmp_path)
        (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        _git(repo, "commit", "-am", "ignore build directory")
        _git(repo, "push", "origin", "main")
        wt = tmp_path / "wt-build"
        _git(repo, "worktree", "add", "-b", "feat/build", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/build")
        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])
        return wt, t3_db

    def test_t3_db_canonical_realpath_and_corrupt_fail_closed(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        real_parent = tmp_path / "real-root"
        real_parent.mkdir()
        link_parent = tmp_path / "link-root"
        link_parent.symlink_to(real_parent)

        wt = real_parent / "wt-t3"
        _git(repo, "worktree", "add", "-b", "feat/t3", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/t3")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg")
        t3_db = tmp_path / "statev2.sqlite"

        # Active thread recorded via symlinked path must block canonical worktree!
        _create_t3_db(
            t3_db,
            [
                (
                    "thread-active",
                    None,
                    None,
                    {"worktreePath": str(link_parent / "wt-t3"), "settledAt": None},
                )
            ],
        )
        c_active = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not c_active.eligible
        assert "thread-active" in (c_active.skip_reason or "")

        # Settled thread allows removal.
        t3_db.unlink()
        _create_t3_db(
            t3_db,
            [
                (
                    "thread-settled",
                    None,
                    None,
                    {
                        "worktreePath": str(link_parent / "wt-t3"),
                        "settledAt": "2026-12-28T00:00:00Z",
                    },
                )
            ],
        )
        c_settled = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert c_settled.eligible

        # Unsettled-after-settled (unsettledAt non-null) blocks again!
        t3_db.unlink()
        _create_t3_db(
            t3_db,
            [
                (
                    "thread-reopened",
                    None,
                    None,
                    {
                        "worktreePath": str(link_parent / "wt-t3"),
                        "settledAt": "2026-12-28T00:00:00Z",
                        "unsettledAt": "2026-12-29T00:00:00Z",
                    },
                )
            ],
        )
        c_reopened = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not c_reopened.eligible
        assert "thread-reopened" in (c_reopened.skip_reason or "")

        # Corrupt T3 DB fails closed.
        t3_db.write_text("not a sqlite database", encoding="utf-8")
        c_corrupt = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not c_corrupt.eligible
        assert "fail-closed" in (c_corrupt.skip_reason or "")

    def test_worktree_future_mtime_and_toctou_and_synology_flag(self, tmp_path: Path) -> None:
        sync_root = tmp_path / "sync-drive"
        sync_root.mkdir()
        repo, _ = _init_repo_with_origin(tmp_path)
        wt = sync_root / "wt-toctou"
        _git(repo, "worktree", "add", "-b", "feat/toctou", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/toctou")

        policy = _write_policy(tmp_path / "cfg", synology_sync_roots=[str(sync_root)])
        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])

        # Future mtime fails closed.
        _set_tree_mtime(wt, time.time() + 3600)
        c_fut = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not c_fut.eligible
        assert "future mtime" in (c_fut.skip_reason or "")

        # Make old enough -> passes with synology_synced warning.
        old_ts = time.time() - 72 * 3600
        _set_tree_mtime(wt, old_ts)
        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert cand.eligible
        assert cand.metadata["synology_synced"] is True
        assert any("synology_synced" in w for w in cand.warnings)

        # TOCTOU: add ignored file AFTER dry-run and BEFORE apply!
        (wt / "hack").mkdir()
        (wt / "hack" / "secret.md").write_text("do not lose\n", encoding="utf-8")
        _set_tree_mtime(wt, old_ts)

        res = apply_worktree_delete(
            cand.to_plan_item(),
            policy,
            run_id="run-0000000000000002",
            state_dir=tmp_path / "state",
            t3_db_path=t3_db,
            open_paths_fn=set,
            cwd=tmp_path,
        )
        assert res.status == "skipped"
        assert "unrecognized ignored file" in (res.skip_reason or "")
        assert (wt / "hack" / "secret.md").exists()


# ---------------------------------------------------------------------------
# Branch, Stash, Backup Ref, Restore (incl. interrupted), and Expiry tests
# ---------------------------------------------------------------------------


class TestBranchAndStashProofs:
    def test_merged_and_squash_merged_branches_and_restore_roundtrip(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        state_dir = tmp_path / "state"

        # 1. Regular merged branch
        _git(repo, "switch", "-c", "feat/merged")
        (repo / "m.txt").write_text("merged\n", encoding="utf-8")
        _git(repo, "add", "m.txt")
        _git(repo, "commit", "-m", "feat merged")
        merged_oid = _git(repo, "rev-parse", "HEAD")
        _git(repo, "switch", "main")
        _git(repo, "merge", "--no-ff", "feat/merged", "-m", "merge feat/merged")
        _git(repo, "push", "origin", "main")

        # 2. Squash-merged branch
        _git(repo, "switch", "-c", "feat/squashed")
        (repo / "sq.txt").write_text("squashed content\n", encoding="utf-8")
        _git(repo, "add", "sq.txt")
        _git(repo, "commit", "-m", "squash part 1")
        sq_oid = _git(repo, "rev-parse", "HEAD")
        _git(repo, "switch", "main")
        _git(repo, "merge", "--squash", "feat/squashed")
        _git(repo, "commit", "-m", "squash merge feat/squashed")
        _git(repo, "push", "origin", "main")

        # 3. Unmerged branch
        _git(repo, "switch", "-c", "feat/unmerged")
        (repo / "u.txt").write_text("unmerged\n", encoding="utf-8")
        _git(repo, "add", "u.txt")
        _git(repo, "commit", "-m", "unmerged work")
        _git(repo, "switch", "main")

        # 4. Brand-new 0-commit branch at origin/main (must fail age guard!)
        _git(repo, "branch", "feat/brand-new", "origin/main")

        # 5. Protected branch
        _git(repo, "branch", "release/1.0", "origin/main")

        c_merged = prove_branch(repo, "feat/merged", policy)
        c_sq = prove_branch(repo, "feat/squashed", policy)
        c_unm = prove_branch(repo, "feat/unmerged", policy)
        c_new = prove_branch(repo, "feat/brand-new", policy)
        c_prot = prove_branch(repo, "release/1.0", policy)

        assert c_merged.eligible
        assert c_sq.eligible
        assert not c_unm.eligible
        assert not c_new.eligible
        assert "0-commit" in (c_new.skip_reason or "")
        assert not c_prot.eligible
        assert "protected_branch_patterns" in (c_prot.skip_reason or "")

        # Delete squash-merged branch -> backup ref created -> restore recovers exact OID.
        res = apply_branch_delete(
            c_sq.to_plan_item(),
            policy,
            run_id="run-0000000000000003",
            state_dir=state_dir,
        )
        assert res.status == "removed"
        assert res.backup_ref is not None
        assert res.backup_ref.startswith("refs/safe-clean/")
        # Branch is gone from refs/heads/
        gone = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "refs/heads/feat/squashed"],
            capture_output=True,
            text=True,
        )
        assert gone.returncode != 0

        # Restore round-trip recovers exact commit!
        restored = restore_backup_ref(repo, res.backup_ref)
        assert restored["status"] == "restored"
        assert restored["oid"] == sq_oid
        assert _git(repo, "rev-parse", "refs/heads/feat/squashed") == sq_oid

        # Refuses to overwrite if branch already exists at a different OID.
        _git(repo, "update-ref", "refs/heads/feat/squashed", merged_oid)
        with pytest.raises(Exception, match="Refusing to overwrite"):
            restore_backup_ref(repo, res.backup_ref)

    def test_branch_concurrent_move_fails_cas_and_interrupted_restore(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        state_dir = tmp_path / "state"

        _git(repo, "switch", "-c", "feat/race")
        (repo / "r.txt").write_text("v1\n", encoding="utf-8")
        _git(repo, "add", "r.txt")
        _git(repo, "commit", "-m", "v1")
        _git(repo, "switch", "main")
        _git(repo, "merge", "--no-ff", "feat/race", "-m", "merge race")
        _git(repo, "push", "origin", "main")

        cand = prove_branch(repo, "feat/race", policy)
        assert cand.eligible

        # Concurrent commit added to feat/race after dry-run!
        _git(repo, "switch", "feat/race")
        (repo / "r2.txt").write_text("v2\n", encoding="utf-8")
        _git(repo, "add", "r2.txt")
        _git(repo, "commit", "-m", "concurrent commit")
        moved_oid = _git(repo, "rev-parse", "HEAD")
        _git(repo, "switch", "main")

        res = apply_branch_delete(
            cand.to_plan_item(), policy, run_id="run-0000000000000004", state_dir=state_dir
        )
        assert res.status == "skipped"
        assert _git(repo, "rev-parse", "refs/heads/feat/race") == moved_oid

        # Simulate crash after backup ref + pending audit, before branch delete.
        backup_ref = "refs/safe-clean/2026-12-29/branch/feat/race"
        _git(repo, "update-ref", backup_ref, moved_oid)
        append_audit_record(
            state_dir,
            run_id="run-interrupted00001",
            kind="branch",
            target="feat/race",
            status="pending",
            backup_ref=backup_ref,
        )
        assert len(incomplete_pending_entries(state_dir)) == 1
        # Restore while branch still exists at same OID reports already_present safely.
        assert restore_backup_ref(repo, backup_ref)["status"] == "already_present"
        # Delete branch as if interrupted after delete, then restore recovers exact OID.
        _git(repo, "update-ref", "-d", "refs/heads/feat/race", moved_oid)
        assert restore_backup_ref(repo, backup_ref)["status"] == "restored"
        assert _git(repo, "rev-parse", "refs/heads/feat/race") == moved_oid

    def test_stash_proof_and_restore_and_expire_refs(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        state_dir = tmp_path / "state"

        # Non-empty stash -> skipped with diff stat
        (repo / "README.md").write_text("# changed\n", encoding="utf-8")
        _git(repo, "stash", "push", "-m", "real changes")
        stashes = discover_stashes(repo)
        assert len(stashes) == 1
        assert not stashes[0].eligible
        assert "unique changes" in (stashes[0].skip_reason or "")

        # Create a 0-unique-line stash commit via git stash store on HEAD tree
        head_oid = _git(repo, "rev-parse", "HEAD")
        head_tree = _git(repo, "rev-parse", "HEAD^{tree}")
        idx_commit = _git(repo, "commit-tree", head_tree, "-p", head_oid, "-m", "index")
        empty_stash_oid = _git(
            repo, "commit-tree", head_tree, "-p", head_oid, "-p", idx_commit, "-m", "empty stash"
        )
        _git(repo, "stash", "store", "-m", "empty stash", empty_stash_oid)

        stashes2 = discover_stashes(repo)
        assert len(stashes2) == 2
        assert stashes2[0].eligible
        assert not stashes2[1].eligible

        res = apply_stash_delete(
            stashes2[0].to_plan_item(), policy, run_id="run-0000000000000005", state_dir=state_dir
        )
        assert res.status == "removed"
        assert res.backup_ref is not None
        assert len(discover_stashes(repo)) == 1

        # Restore stash round-trip!
        restored = restore_backup_ref(repo, res.backup_ref)
        assert restored["status"] == "restored"
        assert restored["oid"] == empty_stash_oid
        assert len(discover_stashes(repo)) == 2

        # Expire refs: >14d removed, <=14d kept, future skipped
        now_dt = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        old_ref = "refs/safe-clean/2026-12-01/branch/old-br"
        fresh_ref = "refs/safe-clean/2026-12-20/branch/fresh-br"
        future_ref = "refs/safe-clean/2027-01-15/branch/future-br"
        for ref in (old_ref, fresh_ref, future_ref):
            _git(repo, "update-ref", ref, head_oid)

        dry_rows = expire_backup_refs(repo, policy, dry_run=True, now=now_dt)
        by_ref = {r["ref"]: r["status"] for r in dry_rows}
        assert by_ref[old_ref] == "would_remove"
        assert by_ref[fresh_ref] == "kept"
        assert by_ref[future_ref] == "skipped"

        apply_rows = expire_backup_refs(repo, policy, dry_run=False, now=now_dt)
        by_ref_apply = {r["ref"]: r["status"] for r in apply_rows}
        assert by_ref_apply[old_ref] == "removed"
        assert by_ref_apply[fresh_ref] == "kept"
        assert by_ref_apply[future_ref] == "skipped"


# ---------------------------------------------------------------------------
# Docker proofs & apply (real executable fake docker)
# ---------------------------------------------------------------------------


class TestDockerProofs:
    def test_missing_or_empty_policy_fails_closed(self, tmp_path: Path) -> None:
        with pytest.raises(PolicyError):
            load_policy(tmp_path / "missing-cfg", require_docker_prefixes=True)

        cfg = tmp_path / "empty-prefix-cfg"
        cfg.mkdir(mode=0o700)
        p = cfg / "policy.json"
        p.write_text(json.dumps(default_policy_dict()), encoding="utf-8")
        os.chmod(p, 0o600)
        with pytest.raises(PolicyError, match="protected_docker_prefixes"):
            load_policy(cfg, require_docker_prefixes=True)

    def test_docker_protections_and_toctou_with_fake_docker(self, tmp_path: Path) -> None:
        policy = _write_policy(tmp_path / "cfg")
        state_dir = tmp_path / "state"
        conn = connect_registry(state_dir, create=True)
        upsert_session(conn, "sess-live")
        upsert_session(conn, "sess-ended")
        mark_session_ended(conn, "sess-ended")
        conn.close()

        old_iso = (datetime.now(UTC) - timedelta(hours=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
        docker_state = {
            "containers": [
                {
                    "Id": "c-running",
                    "Name": "/app-running",
                    "Image": "sha256:img-used-running",
                    "State": {"Running": True},
                    "Config": {"Image": "app:1", "Labels": {"dev-guard.session": "sess-ended"}},
                    "Mounts": [{"Type": "volume", "Name": "vol-attached"}],
                },
                {
                    "Id": "c-stopped-live",
                    "Name": "/live-work",
                    "Image": "sha256:img-used-stopped",
                    "State": {"Running": False},
                    "Config": {"Image": "dev:1", "Labels": {"dev-guard.session": "sess-live"}},
                    "Mounts": [],
                },
                {
                    "Id": "c-stopped-ended",
                    "Name": "/ended-work",
                    "Image": "sha256:img-used-stopped",
                    "State": {"Running": False},
                    "Config": {"Image": "dev:1", "Labels": {"dev-guard.session": "sess-ended"}},
                    "Mounts": [],
                },
                {
                    "Id": "c-protected",
                    "Name": "/keep-stack-web",
                    "Image": "sha256:img-used-stopped",
                    "State": {"Running": False},
                    "Config": {"Image": "web:1", "Labels": {"dev-guard.session": "sess-ended"}},
                    "Mounts": [],
                },
            ],
            "images": [
                {
                    "Id": "sha256:img-used-running",
                    "RepoTags": [],
                    "Created": old_iso,
                    "Size": 1000,
                    "Config": {"Labels": {}},
                },
                {
                    "Id": "sha256:img-used-stopped",
                    "RepoTags": [],
                    "Created": old_iso,
                    "Size": 1000,
                    "Config": {"Labels": {}},
                },
                {
                    "Id": "sha256:img-tagged-unused",
                    "RepoTags": ["myrepo/app:v2"],
                    "Created": old_iso,
                    "Size": 2000,
                    "Config": {"Labels": {}},
                },
                {
                    "Id": "sha256:img-old-dang-001",
                    "RepoTags": ["<none>:<none>"],
                    "Created": old_iso,
                    "Size": 3000,
                    "Config": {"Labels": {}},
                },
                {
                    "Id": "sha256:img-dangling-keep",
                    "RepoTags": ["<none>:<none>"],
                    "Created": old_iso,
                    "Size": 4000,
                    "Config": {"Labels": {"keep": "true"}},
                },
                {
                    "Id": "sha256:img-busybox-local",
                    "RepoTags": ["busybox:latest"],
                    "Created": old_iso,
                    "Size": 1000,
                    "Config": {"Labels": {}},
                },
            ],
            "volumes": [
                {"Name": "vol-attached", "Labels": {"com.docker.volume.anonymous": ""}},
                {"Name": "vol-named-data", "Labels": {}},
                {"Name": "protected-db-data", "Labels": {"com.docker.volume.anonymous": ""}},
                {"Name": "vol-anon-free", "Labels": {"com.docker.volume.anonymous": ""}},
                {"Name": "vol-anon-pgdata", "Labels": {"com.docker.volume.anonymous": ""}},
            ],
            "volume_contents": {
                "vol-anon-free": [],
                "vol-anon-pgdata": ["18", "v.dump"],
            },
            "df": [{"Type": "Build Cache", "Reclaimable": "1.5GB"}],
        }
        state_file = tmp_path / "docker-state.json"
        log_file = tmp_path / "docker-log.jsonl"
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        fake_docker = _make_fake_docker(tmp_path, state_file, log_file)

        cands = prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        by_target = {c.target: c for c in cands}

        # Must be blocked / retained:
        assert not by_target["container:app-running"].eligible
        assert not by_target["container:live-work"].eligible
        assert not by_target["container:keep-stack-web"].eligible
        assert not by_target["image:sha256:img-used-run"].eligible
        assert not by_target["image:sha256:img-used-sto"].eligible
        assert not by_target["image:myrepo/app:v2"].eligible
        assert "manual review" in (by_target["image:myrepo/app:v2"].skip_reason or "")
        assert not by_target["image:sha256:img-dangling"].eligible
        assert not by_target["volume:vol-attached"].eligible
        assert not by_target["volume:vol-named-data"].eligible
        assert not by_target["volume:protected-db-data"].eligible
        assert not by_target["volume:vol-anon-pgdata"].eligible
        assert "not empty" in (by_target["volume:vol-anon-pgdata"].skip_reason or "")

        # Must be eligible:
        assert by_target["container:ended-work"].eligible
        assert by_target["image:sha256:img-old-dang"].eligible
        assert by_target["volume:vol-anon-free"].eligible
        assert by_target["build-cache:until=168h"].eligible

        # Apply container delete -> verify `docker rm` called WITHOUT `-v`!
        res_c = apply_docker_delete(
            by_target["container:ended-work"].to_plan_item(),
            policy,
            run_id="run-0000000000000006",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert res_c.status == "removed"
        invocations = [
            json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()
        ]
        rm_calls = [inv for inv in invocations if inv and inv[0] == "rm"]
        assert rm_calls == [["rm", "--", "c-stopped-ended"]]

        # TOCTOU: attach vol-anon-free to a running container before apply -> must skip!
        cur_state = json.loads(state_file.read_text(encoding="utf-8"))
        cur_state["containers"][0]["Mounts"].append({"Type": "volume", "Name": "vol-anon-free"})
        state_file.write_text(json.dumps(cur_state), encoding="utf-8")

        res_v = apply_docker_delete(
            by_target["volume:vol-anon-free"].to_plan_item(),
            policy,
            run_id="run-0000000000000006",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert res_v.status == "skipped"
        assert "attached" in (res_v.skip_reason or "")


# ---------------------------------------------------------------------------
# Audit, Plan TTL, TTY Gate, and Blast-Radius Caps
# ---------------------------------------------------------------------------


class TestAuditCapsAndGates:
    def test_caps_tighten_only_and_block_before_delete(self, tmp_path: Path) -> None:
        policy = _write_policy(tmp_path / "cfg", max_items_per_run=5, max_gb_per_run=2.0)

        # CLI flags can tighten, never raise, policy caps.
        assert effective_caps(policy, max_items=100, max_gb=50.0) == (5, 2.0)
        assert effective_caps(policy, max_items=2, max_gb=0.5) == (2, 0.5)

        with pytest.raises(CapExceededError, match="exceeding cap of 5"):
            check_blast_radius(6, 100, policy)
        with pytest.raises(CapExceededError, match="exceeding cap of 2.00 GB"):
            check_blast_radius(1, int(2.5e9), policy)
        # --allow-large overrides
        check_blast_radius(100, int(10e9), policy, allow_large=True)

    def test_plan_ttl_expiry_and_tty_gates(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg_dir = tmp_path / "cfg"
        state_dir = tmp_path / "state"
        _write_policy(cfg_dir)

        conn = connect_registry(state_dir, create=True)
        t0 = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
        plan = save_dry_run_plan(conn, mode="standard", items=[], now=t0)
        # Valid within 5 min
        loaded = load_dry_run_plan(
            conn, plan.plan_id, expected_mode="standard", now=t0 + timedelta(seconds=60)
        )
        assert loaded.plan_id == plan.plan_id
        # Expired after 5 min
        with pytest.raises(AuditError, match="expired"):
            load_dry_run_plan(
                conn, plan.plan_id, expected_mode="standard", now=t0 + timedelta(seconds=301)
            )
        conn.close()

        # `--apply` without `--human` or without TTY is refused.
        rc1 = safe_clean.main(
            ["run", "--apply", "--plan", plan.plan_id],
            config_dir=cfg_dir,
            state_dir=state_dir,
            stdin_isatty=lambda: True,
        )
        assert rc1 == 1
        assert "--human" in capsys.readouterr().err

        rc2 = safe_clean.main(
            ["run", "--apply", "--plan", plan.plan_id, "--human"],
            config_dir=cfg_dir,
            state_dir=state_dir,
            stdin_isatty=lambda: False,
        )
        assert rc2 == 1
        assert "interactive TTY" in capsys.readouterr().err

        # `expire-refs --apply` without TTY refused.
        repo, _ = _init_repo_with_origin(tmp_path)
        rc3 = safe_clean.main(
            ["expire-refs", "--repo", str(repo), "--apply", "--human"],
            config_dir=cfg_dir,
            stdin_isatty=lambda: False,
        )
        assert rc3 == 1
        assert "interactive TTY" in capsys.readouterr().err

    def test_audit_log_permissions_0600(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        append_audit_record(
            state_dir,
            run_id="run-0000000000000007",
            kind="branch",
            target="feat/x",
            status="pending",
        )
        log_path = state_dir / "audit.jsonl"
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700


class TestAdversarialProtectionRegressions:
    def test_local_upstream_tracking_branch_not_considered_pushed(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        wt = tmp_path / "wt-local-track"
        _git(repo, "worktree", "add", "-b", "feat/local-track", str(wt), "main")
        (wt / "unpushed.txt").write_text("local only\n", encoding="utf-8")
        _git(wt, "add", "unpushed.txt")
        _git(wt, "commit", "-m", "local commit")
        # Point upstream at local `feat/local-track` (remote = .) so @{upstream}..HEAD == 0.
        _git(wt, "config", "branch.feat/local-track.remote", ".")
        _git(wt, "config", "branch.feat/local-track.merge", "refs/heads/feat/local-track")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg")
        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])

        cand = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand.eligible
        assert "unpushed" in (cand.skip_reason or "")

    def test_submodule_dirty_ignore_all_and_unpushed_commits_block_worktree(
        self, tmp_path: Path
    ) -> None:
        # Local bare origin for submodule + superproject.
        sub_origin = tmp_path / "sub-origin.git"
        sub_origin.mkdir()
        _git(sub_origin, "init", "--bare", "-b", "main")
        sub_src = tmp_path / "sub-src"
        sub_src.mkdir()
        _git(sub_src, "init", "-b", "main")
        (sub_src / "lib.txt").write_text("v1\n", encoding="utf-8")
        _git(sub_src, "add", "lib.txt")
        _git(sub_src, "commit", "-m", "sub init")
        _git(sub_src, "remote", "add", "origin", str(sub_origin))
        _git(sub_src, "push", "-u", "origin", "main")

        repo, _ = _init_repo_with_origin(tmp_path)
        _git(
            repo,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(sub_origin),
            "deps/sub",
        )
        # Set ignore = all in .gitmodules so plain `git status` hides submodule dirt.
        _git(repo, "config", "-f", ".gitmodules", "submodule.deps/sub.ignore", "all")
        _git(repo, "add", ".gitmodules", "deps/sub")
        _git(repo, "commit", "-m", "add submodule")
        _git(repo, "push", "origin", "main")

        wt = tmp_path / "wt-sub"
        _git(repo, "worktree", "add", "-b", "feat/sub", str(wt), "main")
        _git(wt, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
        _git(wt, "push", "-u", "origin", "feat/sub")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        policy = _write_policy(tmp_path / "cfg")
        t3_db = tmp_path / "statev2.sqlite"
        _create_t3_db(t3_db, [])

        # Dirty untracked file inside submodule with ignore=all must STILL block (even when old).
        (wt / "deps" / "sub" / "wip.txt").write_text("unsaved\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)
        cand_dirty = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand_dirty.eligible
        assert "uncommitted" in (cand_dirty.skip_reason or "")

        # Commit inside submodule (not pushed to sub_origin), then record in superproject and push.
        _git(wt / "deps" / "sub", "add", "wip.txt")
        _git(wt / "deps" / "sub", "commit", "-m", "unpushed sub commit")
        _git(wt, "add", "-f", "deps/sub")
        _git(wt, "commit", "-m", "bump sub pointer")
        _git(wt, "push", "origin", "feat/sub")
        _set_tree_mtime(wt, time.time() - 72 * 3600)

        cand_unpushed = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not cand_unpushed.eligible
        assert "submodule" in (cand_unpushed.skip_reason or "")
        assert "unpushed" in (cand_unpushed.skip_reason or "")

    def test_t3_db_empty_sentinels_missing_table_and_missing_file_fail_closed(
        self, tmp_path: Path
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        wt = tmp_path / "wt-t3-edge"
        _git(repo, "worktree", "add", "-b", "feat/t3-edge", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/t3-edge")
        _set_tree_mtime(wt, time.time() - 72 * 3600)
        policy = _write_policy(tmp_path / "cfg")

        # Empty-string archived_at / settledAt must NOT treat thread as archived/settled.
        t3_db = tmp_path / "t3-empty.sqlite"
        _create_t3_db(
            t3_db,
            [
                (
                    "thread-empty-sentinels",
                    "",
                    "",
                    {"worktreePath": str(wt), "settledAt": ""},
                )
            ],
        )
        c1 = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not c1.eligible
        assert "thread-empty-sentinels" in (c1.skip_reason or "")

        # Settled thread with running session status must STILL block.
        t3_db_woken = tmp_path / "t3-woken.sqlite"
        _create_t3_db(
            t3_db_woken,
            [
                (
                    "thread-woken",
                    None,
                    None,
                    {
                        "worktreePath": str(wt),
                        "settledAt": "2026-12-28T00:00:00Z",
                        "session": {"status": "running"},
                    },
                )
            ],
        )
        c2 = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db_woken, cwd=tmp_path)
        assert not c2.eligible
        assert "thread-woken" in (c2.skip_reason or "")

        # New DB shape (missing expected table) fails closed.
        t3_new_shape = tmp_path / "t3-v3.sqlite"
        conn = sqlite3.connect(t3_new_shape)
        conn.execute("CREATE TABLE threads_v3 (id TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        c3 = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_new_shape, cwd=tmp_path)
        assert not c3.eligible
        assert "fail-closed" in (c3.skip_reason or "")

        # Missing DB under existing parent dir fails closed.
        missing_db = tmp_path / "does-not-exist.sqlite"
        c4 = prove_worktree(wt, policy, open_paths=set(), t3_db_path=missing_db, cwd=tmp_path)
        assert not c4.eligible
        assert "fail-closed" in (c4.skip_reason or "")

    def test_zero_commit_branch_on_old_origin_main_and_squash_plus_extra_commit(
        self, tmp_path: Path
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        # Backdate origin/main commit by 72h so `%ct` is old, then cut a brand-new 0-commit branch.
        old_date = "2026-12-20T00:00:00Z"
        (repo / "old.txt").write_text("old\n", encoding="utf-8")
        _git(repo, "add", "old.txt")
        _git(
            repo,
            "commit",
            "-m",
            "old main commit",
            env={"GIT_AUTHOR_DATE": old_date, "GIT_COMMITTER_DATE": old_date},
        )
        _git(repo, "push", "origin", "main")
        _git(repo, "branch", "feat/brand-new-on-old", "origin/main")
        # Pack refs so the loose-ref mtime fallback cannot mask a broken reflog timestamp check.
        _git(repo, "pack-refs", "--all")

        policy = _write_policy(tmp_path / "cfg")
        c_new = prove_branch(repo, "feat/brand-new-on-old", policy)
        assert not c_new.eligible
        assert "0-commit/empty branch newer" in (c_new.skip_reason or "")
        # Positive twin: once branch_idle_hours elapses, it becomes eligible.
        c_aged = prove_branch(
            repo, "feat/brand-new-on-old", policy, now_epoch=time.time() + 72 * 3600
        )
        assert c_aged.eligible

        # Squash-merged branch that THEN received an additional commit must stay.
        _git(repo, "checkout", "-b", "feat/squash-more", "origin/main")
        (repo / "sq.txt").write_text("part 1\n", encoding="utf-8")
        _git(repo, "add", "sq.txt")
        _git(repo, "commit", "-m", "part 1")
        _git(repo, "checkout", "main")
        _git(repo, "merge", "--squash", "feat/squash-more")
        _git(repo, "commit", "-m", "squash part 1")
        _git(repo, "push", "origin", "main")
        _git(repo, "checkout", "feat/squash-more")
        (repo / "sq2.txt").write_text("part 2\n", encoding="utf-8")
        _git(repo, "add", "sq2.txt")
        _git(repo, "commit", "-m", "part 2 after squash")
        _git(repo, "checkout", "main")

        c_more = prove_branch(repo, "feat/squash-more", policy)
        assert not c_more.eligible
        assert "unmerged changes" in (c_more.skip_reason or "")

    def test_branch_collision_backup_restores_original_name_and_14d_tz_boundary(
        self, tmp_path: Path
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        state_dir = tmp_path / "state"
        t_day = datetime(2026, 12, 15, 23, 59, 0, tzinfo=UTC)

        # Delete `feat/reuse` twice on the same UTC day at two different merged commits.
        _git(repo, "checkout", "-b", "feat/reuse", "main")
        (repo / "r1.txt").write_text("1\n", encoding="utf-8")
        _git(repo, "add", "r1.txt")
        _git(repo, "commit", "-m", "r1")
        _git(repo, "checkout", "main")
        _git(repo, "merge", "--no-ff", "feat/reuse", "-m", "merge r1")
        _git(repo, "push", "origin", "main")
        c1 = prove_branch(repo, "feat/reuse", policy)
        res1 = apply_branch_delete(
            c1.to_plan_item(), policy, run_id="run-0000000000000010", state_dir=state_dir, now=t_day
        )
        assert res1.status == "removed"

        _git(repo, "checkout", "-b", "feat/reuse", "main")
        (repo / "r2.txt").write_text("2\n", encoding="utf-8")
        _git(repo, "add", "r2.txt")
        _git(repo, "commit", "-m", "r2")
        oid2 = _git(repo, "rev-parse", "feat/reuse")
        _git(repo, "checkout", "main")
        _git(repo, "merge", "--no-ff", "feat/reuse", "-m", "merge r2")
        _git(repo, "push", "origin", "main")
        c2 = prove_branch(repo, "feat/reuse", policy)
        res2 = apply_branch_delete(
            c2.to_plan_item(), policy, run_id="run-0000000000000011", state_dir=state_dir, now=t_day
        )
        assert res2.status == "removed"
        assert res2.backup_ref is not None and "/branch-dup/" in res2.backup_ref

        restored = restore_backup_ref(repo, res2.backup_ref)
        assert restored["target"] == "refs/heads/feat/reuse"
        assert restored["oid"] == oid2

        # Exact 14-day boundary: day 14 kept, day 15 removed; non-UTC TZ stays day 14.
        day14_utc = datetime(2026, 12, 29, 23, 59, 0, tzinfo=UTC)
        kept = expire_backup_refs(repo, policy, dry_run=True, now=day14_utc)
        assert all(r["status"] == "kept" for r in kept)

        # 2026-12-30T01:00+05:00 == 2026-12-29T20:00Z (still UTC day 14 -> MUST keep).
        tz_plus5 = timezone(timedelta(hours=5))
        day14_non_utc = datetime(2026, 12, 30, 1, 0, 0, tzinfo=tz_plus5)
        kept_tz = expire_backup_refs(repo, policy, dry_run=True, now=day14_non_utc)
        assert all(r["status"] == "kept" for r in kept_tz)

        day15_utc = datetime(2026, 12, 30, 0, 1, 0, tzinfo=UTC)
        removed = expire_backup_refs(repo, policy, dry_run=False, now=day15_utc)
        assert all(r["status"] == "removed" for r in removed)

    def test_stash_staged_index_and_untracked_blocked_and_sort_order(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)

        # Stash with staged change reverted in working tree (parents[1] != parents[0]).
        (repo / "README.md").write_text("staged only\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        _git(repo, "stash", "push", "-m", "staged-reverted")

        # Stash with untracked file (`-u`, 3rd parent).
        (repo / "untracked-note.txt").write_text("keep me\n", encoding="utf-8")
        _git(repo, "stash", "push", "-u", "-m", "with-untracked")

        stashes = discover_stashes(repo)
        assert len(stashes) == 2
        assert all(not s.eligible for s in stashes)
        reasons = {s.skip_reason for s in stashes}
        assert any("staged index" in (r or "") for r in reasons)
        assert any("untracked" in (r or "") for r in reasons)

        # Verify `_apply_sort_key` orders stashes highest-index-first to avoid index shifting.
        items = [
            {"kind": "stash", "precondition": {"stash_index": 0}},
            {"kind": "stash", "precondition": {"stash_index": 2}},
            {"kind": "stash", "precondition": {"stash_index": 1}},
        ]
        ordered = sorted(items, key=safe_clean._apply_sort_key)
        assert [i["precondition"]["stash_index"] for i in ordered] == [2, 1, 0]

    @staticmethod
    def _store_empty_stash(repo: Path, message: str) -> str:
        """Store an eligible stash (tree identical to HEAD) and return its OID."""
        tree = _git(repo, "rev-parse", "HEAD^{tree}")
        idx_commit = _git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "index")
        oid = _git(repo, "commit-tree", tree, "-p", "HEAD", "-p", idx_commit, "-m", message)
        _git(repo, "stash", "store", "-m", message, oid)
        return oid

    @pytest.mark.parametrize("with_older_stash", [False, True])
    def test_stash_created_between_backup_and_drop_is_never_dropped(
        self, tmp_path: Path, with_older_stash: bool
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        survivors: list[str] = []
        if with_older_stash:
            (repo / "README.md").write_text("older work\n", encoding="utf-8")
            _git(repo, "stash", "push", "-m", "older")
            survivors.append(_git(repo, "rev-parse", "stash@{0}"))
        eligible_oid = self._store_empty_stash(repo, "eligible")
        candidate = discover_stashes(repo)[0]
        assert candidate.eligible

        # A real concurrent `git stash store`, fired the moment the backup ref is committed.
        (repo / "README.md").write_text("concurrent work\n", encoding="utf-8")
        new_oid = _git(repo, "stash", "create", "concurrent")
        _git(repo, "checkout", "--", "README.md")
        hook = repo / ".git" / "hooks" / "reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(
            "#!/bin/sh\n"
            '[ "$1" = committed ] || exit 0\n'
            "grep -q ' refs/safe-clean/.*/stash/' || exit 0\n"
            f"git stash store -m concurrent {new_oid}\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        _git(repo, "config", "core.hooksPath", str(hook.parent))

        res = apply_stash_delete(
            candidate.to_plan_item(),
            policy,
            run_id="run-0000000000000040",
            state_dir=tmp_path / "state",
        )

        remaining = _git(repo, "stash", "list", "--format=%H").splitlines()
        assert remaining == [new_oid, *survivors]
        assert _git(repo, "rev-parse", "refs/stash") == new_oid
        assert res.status == "removed"
        assert res.backup_ref is not None
        assert _git(repo, "rev-parse", res.backup_ref) == eligible_oid
        # The rewritten reflog must stay usable by git itself.
        _git(repo, "stash", "drop", "stash@{0}")
        assert _git(repo, "stash", "list", "--format=%H").splitlines() == survivors

    def test_stash_drop_sole_entry_and_locked_ref(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        oid = self._store_empty_stash(repo, "only")
        _git(repo, "pack-refs", "--all")
        item = discover_stashes(repo)[0].to_plan_item()

        # Another git process holds the stash ref lock: nothing is dropped, lock is left alone.
        lock = repo / ".git" / "refs" / "stash.lock"
        lock.touch()
        blocked = apply_stash_delete(
            item, policy, run_id="run-0000000000000041", state_dir=tmp_path / "state"
        )
        assert blocked.status == "failed"
        assert lock.exists()
        assert _git(repo, "stash", "list", "--format=%H") == oid

        lock.unlink()
        res = apply_stash_delete(
            item, policy, run_id="run-0000000000000042", state_dir=tmp_path / "state"
        )
        assert res.status == "removed"
        assert _git(repo, "stash", "list") == ""
        assert _git(repo, "for-each-ref", "refs/stash") == ""

    def test_sole_stash_drop_keeps_stash_pushed_after_lock_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        eligible_oid = self._store_empty_stash(repo, "eligible")
        item = discover_stashes(repo)[0].to_plan_item()
        lock = repo / ".git" / "refs" / "stash.lock"
        real_unlink = Path.unlink
        new_oids: list[str] = []

        # As soon as the cleaner releases the stash lock, push new work and restore the old tip.
        def _racing_unlink(path: Path, missing_ok: bool = False) -> None:
            real_unlink(path, missing_ok=missing_ok)
            if path == lock and not new_oids:
                (repo / "README.md").write_text("concurrent work\n", encoding="utf-8")
                _git(repo, "stash", "push", "-m", "concurrent")
                new_oids.append(_git(repo, "rev-parse", "refs/stash"))
                _git(repo, "stash", "store", "-m", "eligible again", eligible_oid)

        monkeypatch.setattr(Path, "unlink", _racing_unlink)
        res = apply_stash_delete(
            item, policy, run_id="run-0000000000000043", state_dir=tmp_path / "state"
        )

        assert new_oids
        assert new_oids[0] in _git(repo, "stash", "list", "--format=%H").splitlines()
        assert res.status == "failed"
        assert not lock.exists()

    @pytest.mark.parametrize("with_older_stash", [False, True])
    def test_stash_drop_refuses_symbolic_stash_ref(
        self, tmp_path: Path, with_older_stash: bool
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        if with_older_stash:
            self._store_empty_stash(repo, "older")
        oid = self._store_empty_stash(repo, "eligible")
        item = discover_stashes(repo)[0].to_plan_item()
        _git(repo, "update-ref", "refs/heads/keep", oid)
        ref_path = repo / ".git" / "refs" / "stash"
        ref_path.write_text("ref: refs/heads/keep\n", encoding="utf-8")
        before = _git(repo, "stash", "list", "--format=%H")

        res = apply_stash_delete(
            item, policy, run_id="run-0000000000000044", state_dir=tmp_path / "state"
        )

        assert _git(repo, "for-each-ref", "--format=%(objectname)", "refs/heads/keep") == oid
        assert res.status == "failed"
        assert "symbolic" in (res.error or "")
        assert ref_path.read_text(encoding="utf-8") == "ref: refs/heads/keep\n"
        assert _git(repo, "stash", "list", "--format=%H") == before

    def test_stash_drop_refuses_duplicate_oid_in_reflog(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        dup_oid = self._store_empty_stash(repo, "first copy")
        (repo / "README.md").write_text("middle work\n", encoding="utf-8")
        _git(repo, "stash", "push", "-m", "middle")
        middle_oid = _git(repo, "rev-parse", "stash@{0}")
        _git(repo, "stash", "store", "-m", "second copy", dup_oid)
        item = discover_stashes(repo)[0].to_plan_item()
        before = _git(repo, "stash", "list", "--format=%H").splitlines()
        assert before == [dup_oid, middle_oid, dup_oid]

        res = apply_stash_delete(
            item, policy, run_id="run-0000000000000045", state_dir=tmp_path / "state"
        )

        assert res.status == "failed"
        assert "ambiguous" in (res.error or "")
        assert _git(repo, "stash", "list", "--format=%H").splitlines() == before
        assert not (repo / ".git" / "refs" / "stash.lock").exists()

    def test_stash_drop_releases_ref_lock_when_log_lock_held(self, tmp_path: Path) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        self._store_empty_stash(repo, "older")
        self._store_empty_stash(repo, "eligible")
        item = discover_stashes(repo)[0].to_plan_item()
        before = _git(repo, "stash", "list", "--format=%H").splitlines()

        log_lock = repo / ".git" / "logs" / "refs" / "stash.lock"
        ref_lock = repo / ".git" / "refs" / "stash.lock"
        log_lock.write_text("held\n", encoding="utf-8")

        res = apply_stash_delete(
            item, policy, run_id="run-0000000000000046", state_dir=tmp_path / "state"
        )

        assert res.status == "failed"
        assert log_lock.exists()
        assert not ref_lock.exists()
        assert _git(repo, "stash", "list", "--format=%H").splitlines() == before

    def test_stash_drop_fails_closed_on_inconsistent_reflog_and_vanished_oid(
        self, tmp_path: Path
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        policy = _write_policy(tmp_path / "cfg")
        older_oid = self._store_empty_stash(repo, "older")
        eligible_oid = self._store_empty_stash(repo, "eligible")
        item = discover_stashes(repo)[0].to_plan_item()
        log_path = repo / ".git" / "logs" / "refs" / "stash"
        original_log = log_path.read_bytes()

        # 1. Corrupt reflog so top entry disagrees with refs/stash.
        log_path.write_bytes(original_log.splitlines(keepends=True)[0])
        res_bad = apply_stash_delete(
            item, policy, run_id="run-0000000000000047", state_dir=tmp_path / "state"
        )
        assert res_bad.status == "failed"
        assert "inconsistent" in (res_bad.error or "")
        assert _git(repo, "rev-parse", "refs/stash") == eligible_oid
        assert not (repo / ".git" / "refs" / "stash.lock").exists()
        assert not (repo / ".git" / "logs" / "refs" / "stash.lock").exists()

        # 2. Restore reflog, then drop eligible_oid during backup-ref creation so OID vanishes.
        log_path.write_bytes(original_log)
        hook_dir = repo / ".git" / "hooks"
        hook = hook_dir / "reference-transaction"
        flag = tmp_path / "vanished.once"
        hook.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = "committed" ] && [ ! -f "{flag}" ]; then\n'
            f'  : > "{flag}"\n'
            f'  git -C "{repo}" stash drop stash@{{0}} >/dev/null 2>&1 || true\n'
            "fi\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        res_vanished = apply_stash_delete(
            item, policy, run_id="run-0000000000000048", state_dir=tmp_path / "state"
        )
        hook.unlink()
        assert res_vanished.status == "failed"
        assert "vanished" in (res_vanished.error or "")
        assert _git(repo, "stash", "list", "--format=%H").splitlines() == [older_oid]
        assert not (repo / ".git" / "refs" / "stash.lock").exists()
        assert not (repo / ".git" / "logs" / "refs" / "stash.lock").exists()

    def test_stash_with_whitespace_only_untracked_filename_is_not_empty(
        self, tmp_path: Path
    ) -> None:
        repo, _ = _init_repo_with_origin(tmp_path)
        (repo / "   ").write_text("important\n", encoding="utf-8")
        _git(repo, "stash", "push", "-u", "-m", "spaces-file")
        cands = discover_stashes(repo)
        assert len(cands) == 1
        assert not cands[0].eligible
        assert "untracked" in (cands[0].skip_reason or "")

    def test_scratch_plan_rejects_replaced_dir_inode_and_protects_deleting_orphans(
        self, tmp_path: Path
    ) -> None:
        state_dir = tmp_path / "state"
        scratch_root = tmp_path / "scratch"
        conn = connect_registry(state_dir, create=True)
        eid = generate_entry_id()
        sdir = create_scratch_dir(scratch_root, "sess-swap", eid)
        (sdir / "old.txt").write_text("old\n", encoding="utf-8")
        t0 = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
        register_entry(
            conn,
            entry_id=eid,
            session_id="sess-swap",
            thread_id=None,
            label="swap",
            canonical_path=sdir,
            ttl_hours=1.0,
            now=t0,
        )
        mark_session_ended(conn, "sess-swap", now=t0)
        conn.close()

        t1 = t0 + timedelta(hours=2)
        policy = _write_policy(tmp_path / "cfg")
        cands = prove_scratch_caches(
            policy, state_dir=state_dir, scratch_root=scratch_root, open_paths=set(), now=t1
        )
        assert len(cands) == 1 and cands[0].eligible
        plan_item = cands[0].to_plan_item()
        assert "dir_dev" in plan_item["precondition"] and "dir_ino" in plan_item["precondition"]

        # Move original dir aside and replace with a new directory at the same path.
        moved = tmp_path / "moved-orig"
        sdir.rename(moved)
        sdir.mkdir(mode=0o700)
        (sdir / ".lease.lock").write_text("", encoding="utf-8")
        (sdir / "new.txt").write_text("unapproved\n", encoding="utf-8")

        swap_res = apply_scratch_cache_delete(
            plan_item,
            run_id="run-0000000000000097",
            policy=policy,
            state_dir=state_dir,
            open_paths_fn=set,
            now=t1,
        )
        assert swap_res.status == "failed"
        assert "identity (dev/ino) changed" in (swap_res.error or "")
        assert (sdir / "new.txt").read_text(encoding="utf-8") == "unapproved\n"

        # Protected `.deleting/` orphan (by session_id or entry_id) is skipped in prove & apply.
        deleting_dir = scratch_root / ".deleting"
        deleting_dir.mkdir(mode=0o700, exist_ok=True)
        orphan_name = f"{eid}-{'f' * 16}"
        orphan_dir = deleting_dir / orphan_name
        moved.rename(orphan_dir)

        prot_policy = _write_policy(tmp_path / "cfg-prot", protected_cache_names=["sess-swap"])
        prot_cands = prove_scratch_caches(
            prot_policy, state_dir=state_dir, scratch_root=scratch_root, open_paths=set(), now=t1
        )
        orphan_cand = next(c for c in prot_cands if orphan_name in c.target)
        assert not orphan_cand.eligible
        assert orphan_cand.skip_reason == "matches protected_cache_names"

        orphan_plan = {
            "target": str(orphan_dir),
            "proof": "orphan",
            "precondition": {
                "scratch_type": "orphan",
                "orphan_name": orphan_name,
                "scratch_root": str(scratch_root),
            },
        }
        prot_res = apply_scratch_cache_delete(
            orphan_plan,
            run_id="run-0000000000000098",
            policy=prot_policy,
            state_dir=state_dir,
            open_paths_fn=set,
            now=t1,
        )
        assert prot_res.status == "skipped"
        assert "automatic .deleting orphan deletion disabled" in (prot_res.skip_reason or "")
        assert (orphan_dir / "old.txt").read_text(encoding="utf-8") == "old\n"

    def test_plan_single_use_scope_binding_and_cleaner_lock(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg_dir = tmp_path / "cfg"
        state_dir = tmp_path / "state"
        _write_policy(cfg_dir)
        repo, _ = _init_repo_with_origin(tmp_path)

        # Dry-run for `--kind branch`.
        rc_dry = safe_clean.main(
            ["run", "--kind", "branch", "--repo", str(repo), "--dry-run", "--json"],
            config_dir=cfg_dir,
            state_dir=state_dir,
            open_paths_fn=set,
        )
        assert rc_dry == 0
        plan_id = json.loads(capsys.readouterr().out)["plan_id"]

        # Scope substitution (`--kind docker` on a `branch` plan) must fail closed.
        rc_mismatch = safe_clean.main(
            ["run", "--kind", "docker", "--apply", "--plan", plan_id, "--human"],
            config_dir=cfg_dir,
            state_dir=state_dir,
            stdin_isatty=lambda: True,
            open_paths_fn=set,
        )
        assert rc_mismatch == 1
        assert "scope mismatch" in capsys.readouterr().err

        # `--mode backlog --kind cache` must be rejected.
        rc_backlog_kind = safe_clean.main(
            ["run", "--mode", "backlog", "--kind", "cache", "--dry-run"],
            config_dir=cfg_dir,
            state_dir=state_dir,
            open_paths_fn=set,
        )
        assert rc_backlog_kind == 1
        assert "cannot combine" in capsys.readouterr().err

        # Concurrent cleaner lock must block a second apply.
        with acquire_cleaner_lock(state_dir):
            rc_locked = safe_clean.main(
                ["run", "--apply", "--plan", plan_id, "--human"],
                config_dir=cfg_dir,
                state_dir=state_dir,
                stdin_isatty=lambda: True,
                open_paths_fn=set,
            )
            assert rc_locked == 1
            assert "already running" in capsys.readouterr().err

        # First valid apply succeeds and atomically consumes plan_id.
        rc_apply = safe_clean.main(
            ["run", "--apply", "--plan", plan_id, "--human"],
            config_dir=cfg_dir,
            state_dir=state_dir,
            stdin_isatty=lambda: True,
            open_paths_fn=set,
        )
        assert rc_apply == 0
        capsys.readouterr()

        # Replaying the same plan_id must fail closed.
        rc_replay = safe_clean.main(
            ["run", "--apply", "--plan", plan_id, "--human"],
            config_dir=cfg_dir,
            state_dir=state_dir,
            stdin_isatty=lambda: True,
            open_paths_fn=set,
        )
        assert rc_replay == 1
        assert "not found" in capsys.readouterr().err

    def test_safe_remove_tree_nofollow_staging_rollback_and_scratch_recheck(
        self, tmp_path: Path
    ) -> None:
        parent = tmp_path / "cache"
        parent.mkdir()
        target = parent / "old-dir"
        target.mkdir()
        (target / "f.txt").write_text("important\n", encoding="utf-8")

        # Invalid entry names & symlink targets refused.
        with pytest.raises(SafetyError):
            safe_remove_tree_nofollow(parent, "../escape", open_paths_fn=set)
        link = parent / "sym"
        link.symlink_to(target)
        with pytest.raises(SafetyError):
            safe_remove_tree_nofollow(parent, "sym", open_paths_fn=set)

        # Process opens a file AFTER pre-rename check (during staging) -> rolls back intact!
        calls = 0

        def appearing_open_fd() -> set[str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return set()
            # Report the staged directory as open on the post-rename check.
            return {str(p.resolve()) for p in parent.iterdir()}

        with pytest.raises(OpenFdError):
            safe_remove_tree_nofollow(parent, "old-dir", open_paths_fn=appearing_open_fd)
        assert target.exists()
        assert (target / "f.txt").read_text(encoding="utf-8") == "important\n"

        # Legacy cache mtime TOCTOU: bumping mtime after dry-run causes apply to skip.
        policy = _write_policy(tmp_path / "cfg")
        _set_tree_mtime(target, time.time() - 72 * 3600)
        cand = prove_legacy_cache_entry(parent, "old-dir", policy, open_paths=set())
        assert cand.eligible
        (target / "new.txt").write_text("fresh\n", encoding="utf-8")
        res_skip = apply_legacy_cache_delete(
            cand.to_plan_item(),
            policy,
            run_id="run-0000000000000012",
            state_dir=tmp_path / "state",
            open_paths_fn=set,
        )
        assert res_skip.status == "skipped"
        assert target.exists()

        # Scratch cache re-check: re-activated entry between dry-run and apply is skipped.
        state_dir = tmp_path / "state2"
        scratch_root = tmp_path / "agent-scratch"
        conn = connect_registry(state_dir, create=True)
        eid = generate_entry_id()
        sdir = create_scratch_dir(scratch_root, "sess-recheck", eid)
        (sdir / "x.txt").write_text("data\n", encoding="utf-8")
        t0 = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
        register_entry(
            conn,
            entry_id=eid,
            session_id="sess-recheck",
            thread_id=None,
            label="work",
            canonical_path=sdir,
            ttl_hours=1.0,
            now=t0,
        )
        # Owner ended without its entries being marked, so only the TTL makes this eligible.
        conn.execute("UPDATE sessions SET ended_at = started_at")
        conn.commit()
        conn.close()

        t_expired = t0 + timedelta(hours=2)
        sc_cands = prove_scratch_caches(
            policy,
            state_dir=state_dir,
            scratch_root=scratch_root,
            open_paths=set(),
            now=t_expired,
        )
        assert len(sc_cands) == 1 and sc_cands[0].eligible

        # Extend expires_at in scratch.db before apply -> apply must skip!
        conn = connect_registry(state_dir, create=False)
        conn.execute(
            "UPDATE scratch_entries SET expires_at = ? WHERE id = ?",
            ("2026-12-30T10:00:00.000000Z", eid),
        )
        conn.commit()
        conn.close()
        sc_res = apply_scratch_cache_delete(
            sc_cands[0].to_plan_item(),
            run_id="run-0000000000000013",
            policy=policy,
            state_dir=state_dir,
            open_paths_fn=set,
            now=t_expired,
        )
        assert sc_res.status == "skipped"
        assert sdir.exists()

        # Session resumed after the re-check, during deletion's own open-file snapshot.
        conn = connect_registry(state_dir, create=False)
        mark_session_ended(conn, "sess-recheck", now=t0)

        def resume_during_snapshot() -> set[str]:
            upsert_session(conn, "sess-recheck", now=t_expired)
            return set()

        try:
            race_res = apply_scratch_cache_delete(
                sc_cands[0].to_plan_item(),
                run_id="run-0000000000000014",
                policy=policy,
                state_dir=state_dir,
                open_paths_fn=resume_during_snapshot,
                now=t_expired,
            )
            entry = get_entry(conn, eid)
        finally:
            conn.close()
        assert race_res.status == "skipped"
        assert "no longer eligible" in (race_res.skip_reason or "")
        assert (sdir / "x.txt").exists()
        assert entry is not None and entry.state == "active"

        # Active entry's `.deleting/` orphan must be skipped by prove_scratch_caches and apply.
        deleting_dir = scratch_root / ".deleting"
        deleting_dir.mkdir(mode=0o700, exist_ok=True)
        orphan_name = f"{eid}-{'b' * 16}"
        orphan_dir = deleting_dir / orphan_name
        orphan_dir.mkdir(mode=0o700)
        (orphan_dir / ".lease.lock").write_text("", encoding="utf-8")
        (orphan_dir / "keep.txt").write_text("important\n", encoding="utf-8")

        orphan_cands = prove_scratch_caches(
            policy,
            state_dir=state_dir,
            scratch_root=scratch_root,
            open_paths=set(),
            now=t_expired,
        )
        assert not any(c.eligible and orphan_name in c.target for c in orphan_cands)

        # `.deleting/` orphans are listed for manual inspection, never auto-deleted by safe-clean.
        conn = connect_registry(state_dir, create=False)
        mark_session_ended(conn, "sess-recheck", now=t0)
        conn.close()
        orphan_cands_ended = prove_scratch_caches(
            policy,
            state_dir=state_dir,
            scratch_root=scratch_root,
            open_paths=set(),
            now=t_expired,
        )
        orphan_cand = next(c for c in orphan_cands_ended if orphan_name in c.target)
        assert not orphan_cand.eligible
        assert "manual" in (orphan_cand.skip_reason or "")

        orphan_res = apply_scratch_cache_delete(
            {
                "target": str(orphan_dir),
                "proof": "orphan",
                "precondition": {
                    "scratch_type": "orphan",
                    "orphan_name": orphan_name,
                    "scratch_root": str(scratch_root),
                },
            },
            run_id="run-0000000000000015",
            policy=policy,
            state_dir=state_dir,
            open_paths_fn=set,
            now=t_expired,
        )
        assert orphan_res.status == "skipped"
        assert "automatic .deleting orphan deletion disabled" in (orphan_res.skip_reason or "")
        assert (orphan_dir / "keep.txt").exists()

        # walk_size_and_max_mtime enforces max_entries and symlink refusal.
        with pytest.raises(ProofWalkError):
            walk_size_and_max_mtime(target, max_entries=1)
        with pytest.raises(ProofWalkError):
            walk_size_and_max_mtime(link)

    def test_docker_image_apply_rechecks_dangling_and_session_resumed(self, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "cfg"
        state_dir = tmp_path / "state"
        policy = _write_policy(cfg_dir, protected_docker_prefixes=["keep-stack-"])

        conn = connect_registry(state_dir, create=True)
        upsert_session(conn, "sess-resumed", thread_id="t1")
        mark_session_ended(conn, "sess-resumed")
        conn.close()

        old_iso = (datetime.now(UTC) - timedelta(hours=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
        docker_state = {
            "containers": [],
            "images": [
                {
                    "Id": "sha256:dangling1",
                    "RepoTags": ["<none>:<none>"],
                    "Size": 1000,
                    "Created": old_iso,
                    "Config": {"Labels": {}},
                },
                {
                    "Id": "sha256:sessimg1",
                    "RepoTags": ["<none>:<none>"],
                    "Size": 2000,
                    "Created": old_iso,
                    "Config": {"Labels": {"dev-guard.session": "sess-resumed"}},
                },
            ],
            "volumes": [],
            "df": [],
        }
        state_file = tmp_path / "docker-state.json"
        log_file = tmp_path / "docker-calls.jsonl"
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        fake_docker = _make_fake_docker(tmp_path, state_file, log_file)

        cands = {
            c.target: c
            for c in prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        }
        assert cands["image:sha256:dangling1"].eligible
        assert cands["image:sha256:sessimg1"].eligible

        # TOCTOU 1: dangling1 gets tagged after dry-run -> apply must skip!
        docker_state["images"][0]["RepoTags"] = ["myapp:latest"]
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        r1 = apply_docker_delete(
            cands["image:sha256:dangling1"].to_plan_item(),
            policy,
            run_id="run-0000000000000014",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert r1.status == "skipped"
        assert "tagged" in (r1.skip_reason or "")

        # TOCTOU 2: sess-resumed is resumed (ended_at cleared to NULL) -> apply must skip!
        conn = connect_registry(state_dir, create=False)
        conn.execute("UPDATE sessions SET ended_at = NULL WHERE session_id = 'sess-resumed'")
        conn.commit()
        conn.close()
        r2 = apply_docker_delete(
            cands["image:sha256:sessimg1"].to_plan_item(),
            policy,
            run_id="run-0000000000000015",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert r2.status == "skipped"
        assert "no longer ended" in (r2.skip_reason or "")

        # TOCTOU 3: container started after dry-run + volume session resumed -> both skip!
        docker_state["containers"] = [
            {
                "Id": "cid-start",
                "Name": "/sess-start",
                "State": {"Running": True},
                "Config": {
                    "Image": "alpine",
                    "Labels": {"dev-guard.session": "sess-resumed"},
                },
                "Mounts": [],
            }
        ]
        docker_state["volumes"] = [
            {
                "Name": "vol-sess-resumed",
                "Labels": {"dev-guard.session": "sess-resumed"},
            }
        ]
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        r3 = apply_docker_delete(
            {
                "kind": "docker",
                "target": "container:sess-start",
                "proof": "stopped",
                "precondition": {"docker_type": "container", "object_id": "cid-start"},
            },
            policy,
            run_id="run-0000000000000016",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert r3.status == "skipped"
        assert "not stopped since dry-run" in (r3.skip_reason or "")

        r4 = apply_docker_delete(
            {
                "kind": "docker",
                "target": "volume:vol-sess-resumed",
                "proof": "ended",
                "precondition": {"docker_type": "volume", "object_id": "vol-sess-resumed"},
            },
            policy,
            run_id="run-0000000000000017",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert r4.status == "skipped"
        assert "session active" in (r4.skip_reason or "")

    def test_anonymous_volume_emptiness_proof_helper_flags_and_toctou(self, tmp_path: Path) -> None:
        policy = _write_policy(tmp_path / "cfg")
        state_dir = tmp_path / "state"
        conn = connect_registry(state_dir, create=True)
        upsert_session(conn, "sess-ended")
        mark_session_ended(conn, "sess-ended")
        conn.close()

        old_iso = (datetime.now(UTC) - timedelta(hours=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
        docker_state: dict[str, Any] = {
            "containers": [],
            "images": [
                {
                    "Id": "sha256:helper-alpine",
                    "RepoTags": ["alpine:3.21"],
                    "Created": old_iso,
                    "Size": 1000,
                    "Config": {"Labels": {}},
                },
            ],
            "volumes": [
                {"Name": "vol-anon-empty", "Labels": {"com.docker.volume.anonymous": ""}},
                {"Name": "vol-anon-pg", "Labels": {"com.docker.volume.anonymous": ""}},
                {
                    "Name": "vol-ended-session",
                    "Labels": {
                        "dev-guard.session": "sess-ended",
                        "com.docker.volume.anonymous": "",
                    },
                },
                {
                    "Name": "vol-named-session",
                    "Labels": {"dev-guard.session": "sess-ended"},
                },
            ],
            "volume_contents": {
                "vol-anon-empty": [],
                "vol-anon-pg": ["18", "v.dump"],
            },
            "df": [],
        }
        state_file = tmp_path / "docker-state.json"
        log_file = tmp_path / "docker-calls.jsonl"
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        fake_docker = _make_fake_docker(tmp_path, state_file, log_file)

        cands = {
            c.target: c
            for c in prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        }
        # Non-empty anonymous volume MUST be retained.
        assert not cands["volume:vol-anon-pg"].eligible
        assert "not empty" in (cands["volume:vol-anon-pg"].skip_reason or "")
        # A session label does not make a named volume disposable, at proof or apply time.
        assert not cands["volume:vol-named-session"].eligible
        assert cands["volume:vol-named-session"].skip_reason == "named volume retained"
        res_named = apply_docker_delete(
            {
                "kind": "docker",
                "target": "volume:vol-named-session",
                "proof": "plan persisted before named volumes were retained",
                "precondition": {"docker_type": "volume", "object_id": "vol-named-session"},
            },
            policy,
            run_id="run-0000000000000019",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert (res_named.status, res_named.skip_reason) == ("skipped", "named volume retained")
        # Provably empty anonymous volume and ended-session anonymous volume ARE eligible.
        assert cands["volume:vol-anon-empty"].eligible
        assert "verified empty" in cands["volume:vol-anon-empty"].proof
        assert cands["volume:vol-ended-session"].eligible

        # Verify helper container flags: labelled, read-only, networkless, --rm, --pull=never.
        invocations = [
            json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()
        ]
        run_calls = [inv for inv in invocations if inv and inv[0] == "run"]
        assert len(run_calls) == 1  # vol-anon-empty and vol-anon-pg batched; NOT vol-ended-session
        for call in run_calls:
            assert "--rm" in call
            assert "--pull=never" in call
            assert "--network=none" in call
            assert "--read-only" in call
            assert "--cap-drop=ALL" in call
            assert "--security-opt=no-new-privileges" in call
            assert "safe-clean.helper=volume-empty-check" in call
            mount_specs = [
                tok
                for tok in call
                if tok.startswith("type=volume,source=") and tok.endswith(",readonly")
            ]
            assert any("source=vol-anon-empty," in m for m in mount_specs)
            assert any("source=vol-anon-pg," in m for m in mount_specs)
            assert not any("source=vol-ended-session," in m for m in mount_specs)

        # TOCTOU: vol-anon-empty gets populated before apply -> apply MUST skip!
        docker_state["volume_contents"]["vol-anon-empty"] = ["18"]
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        res_toctou = apply_docker_delete(
            cands["volume:vol-anon-empty"].to_plan_item(),
            policy,
            run_id="run-0000000000000020",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert res_toctou.status == "skipped"
        assert "not empty" in (res_toctou.skip_reason or "")

        # Fail-closed when helper run errors: volume stays AND forced cleanup `docker rm -f` runs.
        docker_state["volume_contents"]["vol-anon-empty"] = []
        docker_state["run_error"] = "simulated probe failure"
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        log_file.write_text("", encoding="utf-8")
        cands_err = {
            c.target: c
            for c in prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        }
        assert not cands_err["volume:vol-anon-empty"].eligible
        assert "simulated probe failure" in (cands_err["volume:vol-anon-empty"].skip_reason or "")
        err_calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert any(
            inv[:3] == ["rm", "-f", "--"] and inv[3].startswith("safe-clean-volcheck-")
            for inv in err_calls
        )

        # Fail-closed when no local busybox/alpine helper image exists (never pulls).
        docker_state["run_error"] = ""
        docker_state["images"] = []
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        cands_no_img = {
            c.target: c
            for c in prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        }
        assert not cands_no_img["volume:vol-anon-empty"].eligible
        assert "no local busybox/alpine helper image" in (
            cands_no_img["volume:vol-anon-empty"].skip_reason or ""
        )

    def test_docker_vanished_container_skipped_but_real_error_fails_closed(
        self, tmp_path: Path
    ) -> None:
        policy = _write_policy(tmp_path / "cfg")
        state_dir = tmp_path / "state"
        conn = connect_registry(state_dir, create=True)
        upsert_session(conn, "sess-ended")
        mark_session_ended(conn, "sess-ended")
        conn.close()

        for partial_json in (True, False):
            docker_state: dict[str, Any] = {
                "containers": [
                    {
                        "Id": "cid-surviving",
                        "Name": "/surviving-ended",
                        "Image": "sha256:img-used",
                        "State": {"Running": False, "Status": "exited"},
                        "Config": {
                            "Image": "dev:1",
                            "Labels": {"dev-guard.session": "sess-ended"},
                        },
                        "Mounts": [],
                    },
                ],
                "ps_only_vanished_ids": ["cid-vanished-mid-scan"],
                "partial_inspect_json": partial_json,
                "images": [],
                "volumes": [],
                "df": [],
            }
            state_file = tmp_path / f"docker-vanish-{partial_json}.json"
            log_file = tmp_path / f"docker-vanish-{partial_json}.jsonl"
            state_file.write_text(json.dumps(docker_state), encoding="utf-8")
            fake_docker = _make_fake_docker(tmp_path, state_file, log_file)

            cands = {
                c.target: c
                for c in prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
            }
            assert cands["container:surviving-ended"].eligible
            assert not cands["container:cid-vanished"].eligible
            assert "vanished" in (cands["container:cid-vanished"].skip_reason or "")

        # Real Docker daemon error MUST still fail closed (raise ProofError), never look empty.
        docker_state_err: dict[str, Any] = {
            "containers": [
                {
                    "Id": "cid-any",
                    "Name": "/any",
                    "State": {"Running": False},
                    "Config": {"Image": "dev:1", "Labels": {}},
                    "Mounts": [],
                }
            ],
            "inspect_error": "Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
            "inspect_error_type": "container",
            "images": [],
            "volumes": [],
            "df": [],
        }
        state_file_err = tmp_path / "docker-daemon-err.json"
        log_file_err = tmp_path / "docker-daemon-err.jsonl"
        state_file_err.write_text(json.dumps(docker_state_err), encoding="utf-8")
        fake_docker_err = _make_fake_docker(tmp_path, state_file_err, log_file_err)

        with pytest.raises(ProofError, match="Cannot connect to the Docker daemon"):
            prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker_err))

    def test_worktree_collapsed_ignored_dir_subpath_globs(self, tmp_path: Path) -> None:
        main_repo, _remote = _init_repo_with_origin(tmp_path)
        (main_repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        _git(main_repo, "add", ".gitignore")
        _git(main_repo, "commit", "-m", "ignore .cache directory")
        _git(main_repo, "push", "origin", "main")

        wt_dir = tmp_path / "wt-subpath-cache"
        _git(main_repo, "worktree", "add", "-b", "feat/subpath-cache", str(wt_dir))
        _git(wt_dir, "push", "-u", "origin", "feat/subpath-cache")

        t3_db = tmp_path / "t3" / "statev2.sqlite"
        t3_db.parent.mkdir(parents=True, exist_ok=True)
        _create_t3_db(t3_db, [])

        # Policy names ONLY specific .cache/* subdirectories (NOT .cache/ as a whole).
        policy = _write_policy(
            tmp_path / "cfg-subpath",
            disposable_ignored_globs=[".cache/uv/", ".cache/ruff/"],
        )

        # Case A: .cache/ contains only allowlisted tool caches -> worktree IS eligible.
        (wt_dir / ".cache" / "uv" / "wheels").mkdir(parents=True)
        (wt_dir / ".cache" / "uv" / "wheels" / "pkg.whl").write_text("wheel", encoding="utf-8")
        (wt_dir / ".cache" / "ruff").mkdir(parents=True)
        (wt_dir / ".cache" / "ruff" / "cache.db").write_text("db", encoding="utf-8")

        old_ts = time.time() - 72 * 3600
        _set_tree_mtime(wt_dir, old_ts)
        cand_ok = prove_worktree(wt_dir, policy, open_paths=set(), t3_db_path=t3_db)
        assert cand_ok.eligible, f"expected eligible, got skip_reason={cand_ok.skip_reason}"

        # Case B: adding a note inside .cache/ MUST block deletion.
        note = wt_dir / ".cache" / "notes.md"
        note.write_text("important thread note\n", encoding="utf-8")
        _set_tree_mtime(wt_dir, old_ts)
        cand_note = prove_worktree(wt_dir, policy, open_paths=set(), t3_db_path=t3_db)
        assert not cand_note.eligible
        assert ".cache/notes.md" in (cand_note.skip_reason or "")
        note.unlink()

        # Case C: adding an unlisted subdirectory inside .cache/ MUST block deletion.
        clusters_dir = wt_dir / ".cache" / "clusters"
        clusters_dir.mkdir(parents=True)
        (clusters_dir / "dev.yaml").write_text("cluster: dev\n", encoding="utf-8")
        _set_tree_mtime(wt_dir, old_ts)
        cand_clusters = prove_worktree(wt_dir, policy, open_paths=set(), t3_db_path=t3_db)
        assert not cand_clusters.eligible
        assert ".cache/clusters/" in (cand_clusters.skip_reason or "")
        shutil.rmtree(clusters_dir)

        # Case D: a symlink inside .cache/ MUST fail closed.
        link = wt_dir / ".cache" / "escape"
        link.symlink_to(tmp_path)
        _set_tree_mtime(wt_dir, old_ts)
        cand_link = prove_worktree(wt_dir, policy, open_paths=set(), t3_db_path=t3_db)
        assert not cand_link.eligible
        assert "symlink" in (cand_link.skip_reason or "")
        link.unlink()

        # Case E: default policy includes .cache/.
        default_policy = _write_policy(tmp_path / "cfg-default")
        assert ".cache/" in default_policy.disposable_ignored_globs

    def test_pr258_hardening_and_coverage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from safe_clean_lib import proofs as proofs_mod

        # 1. _matches_disposable_glob: '*' must not cross '/' boundaries, and file-only
        #    globs must never match directories.
        assert proofs_mod._matches_disposable_glob(".cache/a/cache/", [".cache/*/cache/"])
        assert not proofs_mod._matches_disposable_glob(
            ".cache/important/secrets/cache/", [".cache/*/cache/"]
        )
        assert proofs_mod._matches_disposable_glob(".cache/a/file.tmp", [".cache/*/*.tmp"])
        assert not proofs_mod._matches_disposable_glob(".cache/a/b/file.tmp", [".cache/*/*.tmp"])
        assert not proofs_mod._matches_disposable_glob(".DS_Store/", [".DS_Store"])
        assert not proofs_mod._matches_disposable_glob(".cache/foo.tmp/", [".cache/*.tmp"])

        # 2. _verify_ignored_dir_allowlisted: 3-segment nested globs, file-glob dir rejection,
        #    non-regular FIFO, entry limit, timeout, wide breadth, depth limit, and '..' rejection.
        work_root = tmp_path / "nested-wt"
        (work_root / ".cache" / "tools" / "uv").mkdir(parents=True)
        (work_root / ".cache" / "tools" / "uv" / "wheel.whl").write_text("ok", encoding="utf-8")
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(
            work_root, ".cache/", [".cache/tools/uv/"]
        )
        assert ok and err is None

        # A directory named to match a file-only glob MUST be rejected, not skipped.
        (work_root / ".cache" / "sneaky.tmp").mkdir()
        (work_root / ".cache" / "sneaky.tmp" / "secret.key").write_text("k", encoding="utf-8")
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(
            work_root, ".cache/", [".cache/tools/uv/", ".cache/*.tmp"]
        )
        assert not ok and ".cache/sneaky.tmp/" in (err or "")
        shutil.rmtree(work_root / ".cache" / "sneaky.tmp")

        # Unlisted sibling under .cache/tools/ must block.
        (work_root / ".cache" / "tools" / "secret.txt").write_text("x", encoding="utf-8")
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(
            work_root, ".cache/", [".cache/tools/uv/"]
        )
        assert not ok and ".cache/tools/secret.txt" in (err or "")
        (work_root / ".cache" / "tools" / "secret.txt").unlink()

        # Non-regular special file (FIFO) inside ignored dir must fail closed even if glob matches.
        fifo_path = work_root / ".cache" / "tools" / "pipe.tmp"
        os.mkfifo(fifo_path)
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(
            work_root, ".cache/", [".cache/tools/uv/", ".cache/tools/*.tmp"]
        )
        assert not ok and "non-regular file" in (err or "")
        fifo_path.unlink()

        # Entry limit, timeout, and '..' traversal rejection.
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(
            work_root, ".cache/", [".cache/tools/uv/"], max_entries=1
        )
        assert not ok and "entry limit" in (err or "")
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(
            work_root, ".cache/", [".cache/tools/uv/"], timeout_seconds=-1.0
        )
        assert not ok and "timed out" in (err or "")
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(
            work_root, ".cache/../etc/", [".cache/tools/uv/"]
        )
        assert not ok and "unrecognized ignored file" in (err or "")

        # Wide breadth (>32 matching siblings) succeeds with bounded open FDs.
        wide_root = tmp_path / "wide-wt"
        for idx in range(35):
            (wide_root / ".cache" / f"s{idx:02d}" / "uv").mkdir(parents=True)
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(wide_root, ".cache/", [".cache/*/uv/"])
        assert ok and err is None

        # Deep nesting (>= _MAX_WALK_OPEN_FDS) fails closed with depth limit.
        deep_root = tmp_path / "deep-wt"
        deep_segs = ["d"] * 33
        (deep_root / ".cache" / Path(*deep_segs)).mkdir(parents=True)
        deep_glob = ".cache/" + "/".join(deep_segs) + "/uv/"
        ok, err = proofs_mod._verify_ignored_dir_allowlisted(deep_root, ".cache/", [deep_glob])
        assert not ok and "depth limit" in (err or "")

        # 3. Submodule collapsed ignored dir with nested disposable globs.
        submod_parent_dir = tmp_path / "submod-parent"
        submod_parent_dir.mkdir()
        parent_repo, _ = _init_repo_with_origin(submod_parent_dir)
        sub_origin = tmp_path / "submod-origin"
        sub_origin.mkdir()
        _git(sub_origin, "init", "-b", "main")
        (sub_origin / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        (sub_origin / "lib.txt").write_text("v1\n", encoding="utf-8")
        _git(sub_origin, "add", ".gitignore", "lib.txt")
        _git(sub_origin, "commit", "-m", "init sub")
        _git(
            parent_repo,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(sub_origin),
            "deps/sub",
        )
        _git(parent_repo, "commit", "-m", "add sub")
        _git(parent_repo, "push", "origin", "main")
        sub_wt = tmp_path / "wt-submod-nested"
        _git(parent_repo, "worktree", "add", "-b", "feat/sub-nested", str(sub_wt))
        _git(
            sub_wt,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "update",
            "--init",
            "--recursive",
        )
        _git(sub_wt, "push", "-u", "origin", "feat/sub-nested")
        (sub_wt / "deps" / "sub" / ".cache" / "uv").mkdir(parents=True)
        (sub_wt / "deps" / "sub" / ".cache" / "uv" / "w.whl").write_text("w", encoding="utf-8")
        ok, reason = proofs_mod._check_submodules_clean_and_pushed(sub_wt, [".cache/uv/"])
        assert ok and reason is None
        (sub_wt / "deps" / "sub" / ".cache" / "notes.md").write_text("keep", encoding="utf-8")
        ok, reason = proofs_mod._check_submodules_clean_and_pushed(sub_wt, [".cache/uv/"])
        assert not ok and "notes.md" in (reason or "")

        # 4. _normalize_docker_repo variants & find_local_helper_image fallback + precedence.
        assert proofs_mod._normalize_docker_repo("docker.io/library/busybox:1.36") == "busybox"
        assert (
            proofs_mod._normalize_docker_repo("registry-1.docker.io/library/alpine@sha256:abc")
            == "alpine"
        )
        assert proofs_mod._normalize_docker_repo("library/Alpine:3.21") == "alpine"
        assert (
            proofs_mod._normalize_docker_repo("localhost:5000/busybox:1")
            == "localhost:5000/busybox"
        )

        # 5. _parse_missing_container_errors: mixed stderr, empty stderr, daemon 'No such object'.
        assert proofs_mod._parse_missing_container_errors("") is None
        assert (
            proofs_mod._parse_missing_container_errors(
                "Error: No such container: c1\nCannot connect to daemon\n"
            )
            is None
        )
        assert proofs_mod._parse_missing_container_errors(
            "Error response from daemon: No such object: abcdef123456"
        ) == ["abcdef123456"]

        # 6. Docker volume emptiness: unexpected stderr on exit 0, invalid volume name,
        #    ProofError timeout cleanup, batch probing + single-volume fallback,
        #    apply happy path + disappeared helper image.
        policy = _write_policy(tmp_path / "cfg-dkr", protected_docker_prefixes=["keep-"])
        state_dir = tmp_path / "state-dkr"
        state_file = tmp_path / "dkr-state.json"
        log_file = tmp_path / "dkr-log.jsonl"
        docker_state: dict[str, Any] = {
            "containers": [],
            "images": [
                {
                    "Id": "sha256:alpine1",
                    "RepoTags": ["alpine:3.21"],
                    "Created": "2026-01-01T00:00:00Z",
                },
                {
                    "Id": "sha256:busy1",
                    "RepoTags": ["busybox:latest"],
                    "Created": "2026-01-01T00:00:00Z",
                },
            ],
            "volumes": [
                {"Name": "vol-empty-1", "Labels": {"com.docker.volume.anonymous": ""}},
                {"Name": "vol-empty-2", "Labels": {"com.docker.volume.anonymous": ""}},
                {"Name": "vol-bad,readonly=false", "Labels": {"com.docker.volume.anonymous": ""}},
            ],
            "volume_contents": {"vol-empty-1": [], "vol-empty-2": []},
            "df": [],
        }
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        fake_docker = _make_fake_docker(tmp_path, state_file, log_file)

        # Prefers busybox over alpine.
        assert proofs_mod.find_local_helper_image(str(fake_docker)) == "sha256:busy1"

        # Batch probes 2 valid anonymous volumes in ONE `docker run`; invalid name never mounted.
        log_file.write_text("", encoding="utf-8")
        cands = {
            c.target: c
            for c in prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        }
        assert cands["volume:vol-empty-1"].eligible
        assert cands["volume:vol-empty-2"].eligible
        assert not cands["volume:vol-bad,readonly=false"].eligible
        assert "cannot safely mount volume" in (
            cands["volume:vol-bad,readonly=false"].skip_reason or ""
        )
        run_calls = [
            json.loads(line)
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if json.loads(line)[:1] == ["run"]
        ]
        assert len(run_calls) == 1

        # Batch fallback when one volume errors: the other still passes via per-volume probe.
        docker_state["run_error_on_vols"] = ["vol-empty-2"]
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        cands_fb = {
            c.target: c
            for c in prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        }
        assert cands_fb["volume:vol-empty-1"].eligible
        assert not cands_fb["volume:vol-empty-2"].eligible
        docker_state.pop("run_error_on_vols")

        # Unexpected stderr on exit 0 MUST fail closed.
        docker_state["run_stderr"] = "WARNING: platform mismatch"
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        is_empty, reason = proofs_mod._is_docker_volume_empty(
            str(fake_docker), "vol-empty-1", "sha256:busy1"
        )
        assert not is_empty and "unexpected stderr" in (reason or "")
        docker_state.pop("run_stderr")
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")

        # apply_docker_delete: skips when helper image disappears, removes when empty + present.
        vol_plan_item = {
            "kind": "docker",
            "target": "volume:vol-empty-1",
            "proof": "unattached anonymous volume verified empty (read-only probe)",
            "bytes_estimate": 0,
            "precondition": {
                "docker_type": "volume",
                "object_id": "vol-empty-1",
                "session_id": None,
            },
        }
        docker_state["images"] = []
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        res_no_helper = apply_docker_delete(
            vol_plan_item,
            policy,
            run_id="r-no-helper",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
        )
        assert res_no_helper.status == "skipped"
        assert "no local busybox/alpine helper image" in (res_no_helper.skip_reason or "")

        docker_state["images"] = [
            {
                "Id": "sha256:busy1",
                "RepoTags": ["busybox:latest"],
                "Created": "2026-01-01T00:00:00Z",
            }
        ]
        state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        res_removed = apply_docker_delete(
            vol_plan_item,
            policy,
            run_id="r-ok",
            state_dir=state_dir,
            docker_bin=str(fake_docker),
            helper_image="sha256:busy1",
        )
        assert res_removed.status == "removed"
        assert all(
            v["Name"] != "vol-empty-1" for v in json.loads(state_file.read_text())["volumes"]
        )

        # ProofError (timeout) in _is_docker_volume_empty fails closed and runs `docker rm -f`.
        cleanup_calls: list[list[str]] = []

        def _fake_run_timeout(argv: list[str], **_: Any) -> Any:
            if argv[1] == "run":
                raise ProofError("Command timed out (docker)")
            cleanup_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(proofs_mod, "_run_cmd", _fake_run_timeout)
        is_empty, reason = proofs_mod._is_docker_volume_empty("docker", "vol-t", "sha256:busy1")
        assert not is_empty and "timed out" in (reason or "")
        assert len(cleanup_calls) == 1 and cleanup_calls[0][1:4] == ["rm", "-f", "--"]
        monkeypatch.undo()

        # 7. _docker_inspect_containers_tolerate_vanished:
        #    (a) mismatched stderr token fails closed,
        #    (b) '[]' stdout with partial stderr triggers retry instead of dropping survivor,
        #    (c) single vanished ID returns ([], [cid]).
        van_state: dict[str, Any] = {
            "containers": [
                {"Id": "aaaaaaaaaaaa1111", "Name": "/alive", "State": {"Running": True}}
            ],
            "images": [],
            "volumes": [],
            "df": [],
            "inspect_wrong_stderr_token": "/containers/json",
        }
        van_file = tmp_path / "van-state.json"
        van_log = tmp_path / "van-log.jsonl"
        van_file.write_text(json.dumps(van_state), encoding="utf-8")
        van_docker = _make_fake_docker(tmp_path, van_file, van_log)
        with pytest.raises(ProofError):
            proofs_mod._docker_inspect_containers_tolerate_vanished(
                str(van_docker), ["aaaaaaaaaaaa1111", "bbbbbbbbbbbb2222"]
            )

        van_state.pop("inspect_wrong_stderr_token")
        van_state["inspect_empty_array_on_missing"] = True
        van_file.write_text(json.dumps(van_state), encoding="utf-8")
        van_log.write_text("", encoding="utf-8")
        inspected, vanished = proofs_mod._docker_inspect_containers_tolerate_vanished(
            str(van_docker), ["aaaaaaaaaaaa1111", "bbbbbbbbbbbb2222"]
        )
        assert [c["Id"] for c in inspected] == ["aaaaaaaaaaaa1111"]
        assert vanished == ["bbbbbbbbbbbb2222"]
        # Reduced-batch retry took only 2 docker inspect calls (initial batch + surviving batch).
        inspect_calls = [
            json.loads(line) for line in van_log.read_text(encoding="utf-8").splitlines()
        ]
        assert len(inspect_calls) == 2

        # Single vanished ID with empty stdout.
        van_state["partial_inspect_json"] = False
        van_state.pop("inspect_empty_array_on_missing")
        van_file.write_text(json.dumps(van_state), encoding="utf-8")
        inspected_one, vanished_one = proofs_mod._docker_inspect_containers_tolerate_vanished(
            str(van_docker), ["bbbbbbbbbbbb2222"]
        )
        assert inspected_one == [] and vanished_one == ["bbbbbbbbbbbb2222"]

        # 8. find_local_helper_image: <none> tag skip, <none> repo inspect fallback, ProofError.
        def _fake_helper_cmd(argv: list[str], **_: Any) -> Any:
            if argv[1] == "images":
                lines = [
                    json.dumps({"ID": "sha256:badtag", "Repository": "busybox", "Tag": "<none>"}),
                    json.dumps({"ID": "sha256:norepo", "Repository": "<none>", "Tag": "<none>"}),
                ]
                return subprocess.CompletedProcess(argv, 0, "\n".join(lines) + "\n", "")
            if argv[1] == "inspect":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    json.dumps([{"Id": "sha256:norepo", "RepoTags": ["alpine:3.21"]}]),
                    "",
                )
            raise ProofError("unexpected")

        monkeypatch.setattr(proofs_mod, "_run_cmd", _fake_helper_cmd)
        assert proofs_mod.find_local_helper_image("docker") == "sha256:norepo"
        monkeypatch.setattr(
            proofs_mod, "_run_cmd", lambda *a, **kw: (_ for _ in ()).throw(ProofError("down"))
        )
        assert proofs_mod.find_local_helper_image("docker") is None
        monkeypatch.undo()

        # 9. _docker_inspect_containers_tolerate_vanished per-ID fallback after 3 batch retries
        #    and real error failing closed inside per-ID fallback.
        call_num = 0

        def _fake_vanish_cascade(argv: list[str], **_: Any) -> Any:
            nonlocal call_num
            call_num += 1
            ids_arg = argv[argv.index("--") + 1 :]
            if call_num <= 3:
                return subprocess.CompletedProcess(
                    argv, 1, "", f"Error: No such container: {ids_arg[0]}\n"
                )
            if ids_arg == ["dddddddddddd4444"]:
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps([{"Id": "dddddddddddd4444"}]), ""
                )
            return subprocess.CompletedProcess(argv, 1, "", "Cannot connect to daemon\n")

        monkeypatch.setattr(proofs_mod, "_run_cmd", _fake_vanish_cascade)
        ins_fb, van_fb = proofs_mod._docker_inspect_containers_tolerate_vanished(
            "docker",
            ["aaaaaaaaaaaa1111", "bbbbbbbbbbbb2222", "cccccccccccc3333", "dddddddddddd4444"],
        )
        assert [c["Id"] for c in ins_fb] == ["dddddddddddd4444"]
        assert van_fb == ["aaaaaaaaaaaa1111", "bbbbbbbbbbbb2222", "cccccccccccc3333"]

        call_num = 0
        with pytest.raises(ProofError, match="Cannot connect to daemon"):
            proofs_mod._docker_inspect_containers_tolerate_vanished(
                "docker",
                [
                    "aaaaaaaaaaaa1111",
                    "bbbbbbbbbbbb2222",
                    "cccccccccccc3333",
                    "eeeeeeeeeeee5555",
                ],
            )
        monkeypatch.undo()

        # 10. safe_clean CLI apply resolves find_local_helper_image once across multiple anon vols.
        import contextlib
        import io

        import safe_clean as safe_clean_cli

        cli_cfg = tmp_path / "cli-cfg"
        _write_policy(cli_cfg, protected_docker_prefixes=["keep-"])
        cli_state = tmp_path / "cli-state"
        cli_dkr_file = tmp_path / "cli-dkr.json"
        cli_dkr_log = tmp_path / "cli-dkr.jsonl"
        cli_dkr_file.write_text(
            json.dumps(
                {
                    "containers": [],
                    "images": [
                        {
                            "Id": "sha256:busy1",
                            "RepoTags": ["busybox:latest"],
                            "Created": "2026-01-01T00:00:00Z",
                        }
                    ],
                    "volumes": [
                        {"Name": "vol-cli-1", "Labels": {"com.docker.volume.anonymous": ""}},
                        {"Name": "vol-cli-2", "Labels": {"com.docker.volume.anonymous": ""}},
                    ],
                    "volume_contents": {"vol-cli-1": [], "vol-cli-2": []},
                    "df": [],
                }
            ),
            encoding="utf-8",
        )
        cli_docker = _make_fake_docker(tmp_path, cli_dkr_file, cli_dkr_log)
        monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = safe_clean_cli.main(
                ["run", "--kind", "docker", "--dry-run", "--json"],
                config_dir=cli_cfg,
                state_dir=cli_state,
                stdin_isatty=lambda: True,
                docker_bin=str(cli_docker),
            )
        assert rc == 0
        plan_id = json.loads(buf.getvalue())["plan_id"]
        cli_dkr_log.write_text("", encoding="utf-8")
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = safe_clean_cli.main(
                [
                    "run",
                    "--kind",
                    "docker",
                    "--apply",
                    "--plan",
                    plan_id,
                    "--human",
                    "--json",
                ],
                config_dir=cli_cfg,
                state_dir=cli_state,
                stdin_isatty=lambda: True,
                docker_bin=str(cli_docker),
            )
        assert rc2 == 0
        apply_payload = json.loads(buf2.getvalue())
        assert apply_payload["removed_count"] == 2
        images_calls = [
            json.loads(line)
            for line in cli_dkr_log.read_text(encoding="utf-8").splitlines()
            if json.loads(line)[:1] == ["images"]
        ]
        assert len(images_calls) == 1

        # 11. Uninitialized policy dir / missing policy.json fails closed with init-policy guidance.
        from safe_clean_lib.policy import PolicyError, load_policy

        missing_cfg = tmp_path / "never-initialized-cfg"
        with pytest.raises(PolicyError, match="safe-clean init-policy --human"):
            load_policy(missing_cfg)
        empty_cfg = tmp_path / "empty-cfg-dir"
        empty_cfg.mkdir(mode=0o700)
        with pytest.raises(PolicyError, match="safe-clean init-policy --human"):
            load_policy(empty_cfg)

    def test_layer2_adversarial_regressions(self, tmp_path: Path) -> None:
        # 1. Directory-only glob (`target/`) must NOT match an ignored regular file `target`.
        repo, _ = _init_repo_with_origin(tmp_path)
        (repo / ".gitignore").write_text("target\n", encoding="utf-8")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-m", "ignore target")
        _git(repo, "push", "origin", "main")
        wt = tmp_path / "wt-regfile"
        _git(repo, "worktree", "add", "-b", "feat/regfile", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/regfile")
        (wt / "target").write_text("SECRET_API_KEY=12345\n", encoding="utf-8")
        _set_tree_mtime(wt, time.time() - 72 * 3600)
        policy = _write_policy(tmp_path / "cfg")
        t3_db = tmp_path / "t3-l2.sqlite"
        _create_t3_db(t3_db, [])
        c_file = prove_worktree(wt, policy, open_paths=set(), t3_db_path=t3_db, cwd=tmp_path)
        assert not c_file.eligible
        assert "unrecognized ignored file" in (c_file.skip_reason or "")

        # 2. Brand-new 0-commit branch cut before origin/main advanced by 1 commit stays protected.
        _git(repo, "branch", "feat/cut-before-advance", "origin/main")
        (repo / "next.txt").write_text("advance\n", encoding="utf-8")
        _git(repo, "add", "next.txt")
        _git(repo, "commit", "-m", "advance main")
        _git(repo, "push", "origin", "main")
        c_br = prove_branch(repo, "feat/cut-before-advance", policy)
        assert not c_br.eligible
        assert "0-commit/empty branch newer" in (c_br.skip_reason or "")

        # 3. Numeric unsettledAt and unknown session.status fail closed in T3 DB.
        (wt / "target").unlink()
        _set_tree_mtime(wt, time.time() - 72 * 3600)
        t3_num = tmp_path / "t3-num.sqlite"
        _create_t3_db(
            t3_num,
            [
                (
                    "thread-num-unsettled",
                    None,
                    None,
                    {
                        "worktreePath": str(wt),
                        "settledAt": "2026-12-28T00:00:00Z",
                        "unsettledAt": 1798561343000,
                    },
                )
            ],
        )
        assert not prove_worktree(
            wt, policy, open_paths=set(), t3_db_path=t3_num, cwd=tmp_path
        ).eligible

        t3_unk = tmp_path / "t3-unk.sqlite"
        _create_t3_db(
            t3_unk,
            [
                (
                    "thread-unk-status",
                    None,
                    None,
                    {
                        "worktreePath": str(wt),
                        "settledAt": "2026-12-28T00:00:00Z",
                        "session": {"status": "streaming"},
                    },
                )
            ],
        )
        assert not prove_worktree(
            wt, policy, open_paths=set(), t3_db_path=t3_unk, cwd=tmp_path
        ).eligible

        # 4. Restarting or malformed-State Docker containers fail closed.
        state_dir = tmp_path / "state-l2"
        conn = connect_registry(state_dir, create=True)
        upsert_session(conn, "sess-l2", thread_id="t-l2")
        mark_session_ended(conn, "sess-l2")
        conn.close()
        docker_state = {
            "containers": [
                {
                    "Id": "cid-restart",
                    "Name": "/restarting-c",
                    "State": {"Running": False, "Restarting": True, "Status": "restarting"},
                    "Config": {"Image": "alpine", "Labels": {"dev-guard.session": "sess-l2"}},
                    "Mounts": [],
                },
                {
                    "Id": "cid-nostate",
                    "Name": "/malformed-c",
                    "Config": {"Image": "alpine", "Labels": {"dev-guard.session": "sess-l2"}},
                    "Mounts": [],
                },
            ],
            "images": [],
            "volumes": [],
            "df": [],
        }
        sf = tmp_path / "docker-l2.json"
        lf = tmp_path / "docker-l2.jsonl"
        sf.write_text(json.dumps(docker_state), encoding="utf-8")
        fake_docker = _make_fake_docker(tmp_path, sf, lf)
        dc = prove_docker(policy, state_dir=state_dir, docker_bin=str(fake_docker))
        assert len(dc) == 2
        assert all(not c.eligible for c in dc)
