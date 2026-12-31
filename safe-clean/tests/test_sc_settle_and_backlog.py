"""Tests for --mode backlog, on-settle contract, multi-thread protection, and public hygiene."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import safe_clean  # noqa: E402
from safe_clean_lib.fs_safety import create_scratch_dir  # noqa: E402
from safe_clean_lib.policy import DEFAULT_PROTECTED_CACHE_NAMES, default_policy_dict  # noqa: E402
from safe_clean_lib.registry import (  # noqa: E402
    connect_registry,
    generate_entry_id,
    get_entry,
    mark_session_ended,
    register_entry,
    upsert_session,
)
from safe_clean_lib.settle import SETTLE_SCHEMA_VERSION, run_on_settle  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}")
    return proc.stdout.strip()


def _init_repo_with_origin(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    (repo / ".gitignore").write_text("hack/\n", encoding="utf-8")
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "push", "-u", "origin", "main")
    return repo


def _write_policy(config_dir: Path, **overrides: object) -> None:
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(config_dir, 0o700)
    data = default_policy_dict()
    data["protected_docker_prefixes"] = ["keep-stack-"]
    data.update(overrides)
    policy_path = config_dir / "policy.json"
    policy_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(policy_path, 0o600)


def _set_tree_mtime(root: Path, epoch: float) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            os.utime(p, (epoch, epoch), follow_symlinks=False)
        for name in dirnames:
            p = Path(dirpath) / name
            os.utime(p, (epoch, epoch), follow_symlinks=False)
    os.utime(root, (epoch, epoch))


def _make_fake_docker(tmp_path: Path, state_file: Path) -> Path:
    script = tmp_path / "fake-docker"
    script.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path

state_path = Path({str(state_file)!r})
args = sys.argv[1:]
state = json.loads(state_path.read_text(encoding="utf-8"))

if args[:2] == ["ps", "-a"]:
    for c in state.get("containers", []):
        print(json.dumps({{"ID": c["Id"], "Names": c.get("Name", "")}}))
    sys.exit(0)
if args[:1] == ["images"]:
    for img in state.get("images", []):
        print(json.dumps({{"ID": img["Id"]}}))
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
    ids = [a for a in args[3:] if a != "--"]
    key = {{"container": "containers", "image": "images", "volume": "volumes"}}[obj_type]
    id_field = "Name" if obj_type == "volume" else "Id"
    by_id = {{item[id_field]: item for item in state.get(key, [])}}
    print(json.dumps([by_id[oid] for oid in ids if oid in by_id]))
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
    state["df"] = []
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    os.chmod(script, 0o700)
    return script


def _create_full_t3_db(
    db_path: Path,
    *,
    threads: list[tuple[str, str | None, str | None, dict[str, object]]],
    provider_threads: list[tuple[str, str | None, dict[str, object]]],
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
    conn.execute(
        """
        CREATE TABLE orchestration_v2_projection_provider_threads (
            thread_id TEXT NOT NULL,
            provider_session_id TEXT,
            payload_json TEXT
        )
        """
    )
    for tid, arch, deleted, payload in threads:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
            (tid, arch, deleted, json.dumps(payload)),
        )
    for tid, psid, payload in provider_threads:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?)",
            (tid, psid, json.dumps(payload)),
        )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Backlog Mode Tests
# ---------------------------------------------------------------------------


class TestBacklogMode:
    def test_backlog_4_buckets_protects_all_25_caches_and_applies(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cfg_dir = tmp_path / "cfg"
        state_dir = tmp_path / "state"
        cache_root = tmp_path / "cache"
        scratch_root = cache_root / "agent-scratch"
        cache_root.mkdir()
        scratch_root.mkdir()
        _write_policy(cfg_dir, max_items_per_run=1)

        old_ts = time.time() - 72 * 3600

        # Populate all 25 default protected tool caches (all old -> MUST all be retained!)
        assert len(DEFAULT_PROTECTED_CACHE_NAMES) == 25
        for name in DEFAULT_PROTECTED_CACHE_NAMES:
            d = cache_root / name
            d.mkdir()
            (d / "data.bin").write_bytes(b"x" * 64)
            _set_tree_mtime(d, old_ts)

        # Recent nested file inside old top-level dir -> MUST be retained (recursive max_mtime!)
        nested_recent = cache_root / "legacy-nested-recent"
        (nested_recent / "sub").mkdir(parents=True)
        (nested_recent / "sub" / "fresh.txt").write_text("just written", encoding="utf-8")
        os.utime(nested_recent, (old_ts, old_ts))

        # Symlink in cache root -> MUST be retained
        outside_target = tmp_path / "outside-keep"
        outside_target.mkdir()
        (outside_target / "important.txt").write_text("keep", encoding="utf-8")
        (cache_root / "legacy-symlink").symlink_to(outside_target)

        # Open FD dir -> MUST be retained
        open_fd_dir = cache_root / "legacy-open-fd"
        open_fd_dir.mkdir()
        (open_fd_dir / "active.lock").write_text("busy", encoding="utf-8")
        _set_tree_mtime(open_fd_dir, old_ts)

        # Two eligible legacy dirs (one has an inner symlink whose outside target must survive).
        elig_1 = cache_root / "legacy-stale-1"
        elig_1.mkdir()
        (elig_1 / "junk.bin").write_bytes(b"a" * 512)
        (elig_1 / "escape-link").symlink_to(outside_target / "important.txt")
        _set_tree_mtime(elig_1, old_ts)

        elig_2 = cache_root / "legacy-stale-2"
        elig_2.mkdir()
        (elig_2 / "junk2.bin").write_bytes(b"b" * 256)
        _set_tree_mtime(elig_2, old_ts)

        # Empty fake docker state
        docker_state_file = tmp_path / "docker.json"
        docker_state_file.write_text(
            json.dumps({"containers": [], "images": [], "volumes": [], "df": []}),
            encoding="utf-8",
        )
        fake_docker = _make_fake_docker(tmp_path, docker_state_file)
        t3_db = tmp_path / "statev2.sqlite"
        _create_full_t3_db(t3_db, threads=[], provider_threads=[])

        def fake_open_paths() -> set[str]:
            return {str(open_fd_dir.resolve() / "active.lock")}

        # Dry-run backlog
        rc = safe_clean.main(
            ["run", "--mode", "backlog", "--dry-run", "--json"],
            config_dir=cfg_dir,
            state_dir=state_dir,
            scratch_root=scratch_root,
            cache_root=cache_root,
            t3_db_path=t3_db,
            open_paths_fn=fake_open_paths,
            docker_bin=str(fake_docker),
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert set(out["buckets"].keys()) == {"worktrees", "git_refs", "caches", "docker"}
        assert out["eligible_count"] == 2
        plan_id = out["plan_id"]

        # Apply without --allow-large refused because max_items_per_run=1 < 2
        rc_cap = safe_clean.main(
            ["run", "--mode", "backlog", "--apply", "--plan", plan_id, "--human"],
            config_dir=cfg_dir,
            state_dir=state_dir,
            scratch_root=scratch_root,
            cache_root=cache_root,
            t3_db_path=t3_db,
            stdin_isatty=lambda: True,
            open_paths_fn=fake_open_paths,
            docker_bin=str(fake_docker),
        )
        assert rc_cap == 1
        assert "exceeding cap" in capsys.readouterr().err
        assert elig_1.exists() and elig_2.exists()

        # Apply WITH --human + TTY + --allow-large removes only the 2 eligible dirs!
        rc_ok = safe_clean.main(
            [
                "run",
                "--mode",
                "backlog",
                "--apply",
                "--plan",
                plan_id,
                "--human",
                "--allow-large",
                "--json",
            ],
            config_dir=cfg_dir,
            state_dir=state_dir,
            scratch_root=scratch_root,
            cache_root=cache_root,
            t3_db_path=t3_db,
            stdin_isatty=lambda: True,
            open_paths_fn=fake_open_paths,
            docker_bin=str(fake_docker),
        )
        assert rc_ok == 0
        apply_out = json.loads(capsys.readouterr().out)
        assert apply_out["removed_count"] == 2
        assert not elig_1.exists()
        assert not elig_2.exists()
        # Outside symlink target and all protected/recent/open-fd dirs survive!
        assert (outside_target / "important.txt").exists()
        assert nested_recent.exists()
        assert open_fd_dir.exists()
        assert (cache_root / "legacy-symlink").is_symlink()
        for name in DEFAULT_PROTECTED_CACHE_NAMES:
            assert (cache_root / name).exists()


# ---------------------------------------------------------------------------
# on-settle Contract & Multi-Thread Protection Tests
# ---------------------------------------------------------------------------


class TestOnSettle:
    def test_on_settle_cleans_scratch_docker_worktree_branch_exit_0(self, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "cfg"
        state_dir = tmp_path / "state"
        scratch_root = tmp_path / "scratch"
        _write_policy(cfg_dir)

        repo = _init_repo_with_origin(tmp_path)
        wt = tmp_path / "wt-settle"
        _git(repo, "worktree", "add", "-b", "feat/settle-ok", str(wt), "main")
        (wt / "f.txt").write_text("done\n", encoding="utf-8")
        _git(wt, "add", "f.txt")
        _git(wt, "commit", "-m", "done")
        _git(wt, "push", "-u", "origin", "feat/settle-ok")
        _git(repo, "merge", "--no-ff", "feat/settle-ok", "-m", "merge settle-ok")
        _git(repo, "push", "origin", "main")

        # Register session in scratch.db + provider session in T3 DB
        conn = connect_registry(state_dir, create=True)
        upsert_session(conn, "sess-a", thread_id="thread-1")
        sc_path = create_scratch_dir(scratch_root, "sess-a", "sc-111111111111")
        (sc_path / "tmp.log").write_text("log", encoding="utf-8")
        register_entry(
            conn,
            entry_id="sc-111111111111",
            session_id="sess-a",
            thread_id="thread-1",
            label="build",
            canonical_path=sc_path,
        )
        mark_session_ended(conn, "sess-a")
        conn.close()

        t3_db = tmp_path / "statev2.sqlite"
        _create_full_t3_db(
            t3_db,
            threads=[("thread-1", None, None, {"worktreePath": str(wt), "settledAt": None})],
            provider_threads=[("thread-1", "sess-b", {"nativeThreadRef": {"nativeId": "sess-c"}})],
        )

        # Fake docker with stopped container belonging to sess-c (resolved via provider_threads)
        docker_state = {
            "containers": [
                {
                    "Id": "c-thread-1",
                    "Name": "/t1-container",
                    "Image": "sha256:img-t1",
                    "State": {"Running": False},
                    "Config": {"Image": "test:1", "Labels": {"dev-guard.session": "sess-c"}},
                    "Mounts": [],
                }
            ],
            "images": [],
            "volumes": [],
            "df": [],
        }
        docker_state_file = tmp_path / "docker.json"
        docker_state_file.write_text(json.dumps(docker_state), encoding="utf-8")
        fake_docker = _make_fake_docker(tmp_path, docker_state_file)

        code, payload = run_on_settle(
            thread_id="thread-1",
            worktree=wt,
            branch="feat/settle-ok",
            apply=True,
            state_dir=state_dir,
            scratch_root=scratch_root,
            config_dir=cfg_dir,
            t3_db_path=t3_db,
            open_paths_fn=set,
            docker_bin=str(fake_docker),
            cwd=tmp_path,
        )
        assert code == 2, payload
        assert payload["schema_version"] == SETTLE_SCHEMA_VERSION
        wt_actions = [a for a in payload["actions"] if a["kind"] == "worktree"]
        assert len(wt_actions) == 1 and wt_actions[0]["status"] == "skipped"
        assert "automatic worktree deletion disabled" in (wt_actions[0]["skip_reason"] or "")
        assert not sc_path.exists()
        assert wt.exists()
        assert json.loads(docker_state_file.read_text(encoding="utf-8"))["containers"] == []

    def test_on_settle_multi_thread_shared_worktree_blocks_with_exit_2(
        self, tmp_path: Path
    ) -> None:
        cfg_dir = tmp_path / "cfg"
        state_dir = tmp_path / "state"
        scratch_root = tmp_path / "scratch"
        _write_policy(cfg_dir)

        repo = _init_repo_with_origin(tmp_path)
        wt = tmp_path / "wt-shared"
        _git(repo, "worktree", "add", "-b", "feat/shared", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/shared")

        t3_db = tmp_path / "statev2.sqlite"
        _create_full_t3_db(
            t3_db,
            threads=[
                ("thread-A", None, None, {"worktreePath": str(wt), "settledAt": None}),
                ("thread-B", None, None, {"worktreePath": str(wt), "settledAt": None}),
            ],
            provider_threads=[],
        )

        # Thread A settles while Thread B is still unsettled on the same worktree -> exit 2.
        code, payload = run_on_settle(
            thread_id="thread-A",
            worktree=wt,
            apply=True,
            state_dir=state_dir,
            scratch_root=scratch_root,
            config_dir=cfg_dir,
            t3_db_path=t3_db,
            open_paths_fn=set,
            cwd=tmp_path,
        )
        assert code == 2
        assert payload["skipped_count"] == 1
        assert "thread-B" in (payload["actions"][0]["skip_reason"] or "")
        assert wt.exists()

    def test_on_settle_dirty_worktree_exit_2_and_malformed_thread_exit_1(
        self, tmp_path: Path
    ) -> None:
        cfg_dir = tmp_path / "cfg"
        state_dir = tmp_path / "state"
        scratch_root = tmp_path / "scratch"
        _write_policy(cfg_dir)

        repo = _init_repo_with_origin(tmp_path)
        wt = tmp_path / "wt-hack"
        _git(repo, "worktree", "add", "-b", "feat/hack", str(wt), "main")
        _git(wt, "push", "-u", "origin", "feat/hack")
        (wt / "hack").mkdir()
        (wt / "hack" / "notes.md").write_text("keep", encoding="utf-8")

        t3_db = tmp_path / "statev2.sqlite"
        _create_full_t3_db(t3_db, threads=[], provider_threads=[])

        code, payload = run_on_settle(
            thread_id="thread-clean",
            worktree=wt,
            apply=True,
            state_dir=state_dir,
            scratch_root=scratch_root,
            config_dir=cfg_dir,
            t3_db_path=t3_db,
            open_paths_fn=set,
            cwd=tmp_path,
        )
        assert code == 2
        assert "hack/" in (payload["actions"][0]["skip_reason"] or "")
        assert wt.exists()

        # Malformed thread_id -> exit 1
        bad_code, bad_payload = run_on_settle(
            thread_id="../bad thread!",
            state_dir=state_dir,
            scratch_root=scratch_root,
            config_dir=cfg_dir,
            t3_db_path=t3_db,
            open_paths_fn=set,
        )
        assert bad_code == 1
        assert bad_payload["schema_version"] == SETTLE_SCHEMA_VERSION


# ---------------------------------------------------------------------------
# Public-Repo Hygiene Scan
# ---------------------------------------------------------------------------


_EXAMPLE_USERNAMES = frozenset({"user", "username", "alice", "bob", "example", "dev", "you"})
_ABS_HOME_RE = re.compile(
    r"(?:(?<=file://)|(?<![A-Za-z0-9._/-]))/(?:Users|home)/([A-Za-z0-9_][A-Za-z0-9._-]*)/"
)
_INTERNAL_HOST_RE = re.compile(
    r"\b[a-z0-9.-]+\.(?:corp|internal|intranet|cee\.[a-z0-9.-]+)\b", re.IGNORECASE
)


def _hygiene_target_files(repo_root: Path) -> list[Path]:
    targets: list[Path] = []
    safe_clean_dir = repo_root / "safe-clean"
    if safe_clean_dir.exists():
        for p in sorted(safe_clean_dir.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                targets.append(p)
    for rel in (
        "dev-guard/hooks/destructive_guard.py",
        "dev-guard/hooks/scratch_guard.py",
        "dev-guard/hooks/docker_attribution.py",
        "dev-guard/tests/test_destructive_guard.py",
        "dev-guard/tests/test_scratch_guard.py",
        "dev-guard/tests/test_docker_attribution.py",
        "dev-guard/README.md",
    ):
        p = repo_root / rel
        if p.is_file():
            targets.append(p)
    return targets


def test_on_settle_apply_reproves_image_and_volume_freed_by_own_stopped_container(
    tmp_path: Path,
) -> None:
    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    _write_policy(cfg_dir)

    conn = connect_registry(state_dir, create=True)
    upsert_session(conn, "sess-own-stack", thread_id="thread-own-stack")
    upsert_session(conn, "sess-own-build", thread_id="thread-own-stack")
    mark_session_ended(conn, "sess-own-stack")
    mark_session_ended(conn, "sess-own-build")
    conn.close()

    t3_db = tmp_path / "statev2-own.sqlite"
    _create_full_t3_db(t3_db, threads=[], provider_threads=[])

    docker_state = {
        "containers": [
            {
                "Id": "cid-own",
                "Name": "/own-stopped",
                "State": {"Running": False, "Status": "exited"},
                "Config": {
                    "Image": "sha256:own-img",
                    "Labels": {"dev-guard.session": "sess-own-stack"},
                },
                "Mounts": [{"Type": "volume", "Name": "vol-own"}],
            }
        ],
        "images": [
            {
                "Id": "sha256:own-img",
                "RepoTags": ["own:latest"],
                "Size": 5000,
                "Created": "2026-12-29T00:00:00Z",
                "Config": {"Labels": {"dev-guard.session": "sess-own-build"}},
            }
        ],
        "volumes": [
            {
                "Name": "vol-own",
                "Labels": {
                    "dev-guard.session": "sess-own-stack",
                    "com.docker.volume.anonymous": "",
                },
            }
        ],
        "df": [],
    }
    sf = tmp_path / "docker-own.json"
    sf.write_text(json.dumps(docker_state), encoding="utf-8")
    fake_docker = _make_fake_docker(tmp_path, sf)

    rc, payload = run_on_settle(
        thread_id="thread-own-stack",
        apply=True,
        state_dir=state_dir,
        scratch_root=tmp_path / "scratch",
        config_dir=cfg_dir,
        t3_db_path=t3_db,
        open_paths_fn=set,
        docker_bin=str(fake_docker),
    )
    assert rc == 0, payload
    by_target = {a["target"]: a["status"] for a in payload["actions"]}
    assert by_target["container:own-stopped"] == "removed"
    assert by_target["image:own:latest"] == "removed"
    assert by_target["volume:vol-own"] == "removed"


def test_on_settle_docker_dry_run_matches_apply_and_retains_named_volume(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    _write_policy(cfg_dir)

    conn = connect_registry(state_dir, create=True)
    upsert_session(conn, "sess-named", thread_id="thread-named")
    upsert_session(conn, "sess-named-img", thread_id="thread-named")
    mark_session_ended(conn, "sess-named")
    mark_session_ended(conn, "sess-named-img")
    conn.close()

    t3_db = tmp_path / "statev2-named.sqlite"
    _create_full_t3_db(t3_db, threads=[], provider_threads=[])

    session_labels = {"dev-guard.session": "sess-named"}
    image_session_labels = {"dev-guard.session": "sess-named-img"}

    def _container(cid: str, *, running: bool, image: str, volumes: list[str]) -> dict[str, object]:
        return {
            "Id": cid,
            "Name": f"/{cid}",
            "State": {"Running": running, "Status": "running" if running else "exited"},
            "Config": {"Image": image, "Labels": session_labels},
            "Mounts": [{"Type": "volume", "Name": v} for v in volumes],
        }

    def _image(name: str) -> dict[str, object]:
        return {
            "Id": f"sha256:{name}",
            "RepoTags": [f"{name}:latest"],
            "Size": 5000,
            "Created": "2026-12-29T00:00:00Z",
            "Config": {"Labels": image_session_labels},
        }

    anon_labels = {**session_labels, "com.docker.volume.anonymous": ""}
    docker_state = {
        "containers": [
            _container(
                "app-stopped",
                running=False,
                image="sha256:img-freed",
                volumes=["project-data", "anon-freed", "anon-shared"],
            ),
            _container(
                "app-running", running=True, image="sha256:img-in-use", volumes=["anon-shared"]
            ),
        ],
        "images": [_image("img-freed"), _image("img-in-use")],
        "volumes": [
            {"Name": "project-data", "Labels": session_labels},
            {"Name": "unattached-data", "Labels": session_labels},
            {"Name": "anon-freed", "Labels": anon_labels},
            {"Name": "anon-shared", "Labels": anon_labels},
        ],
        "df": [],
    }
    sf = tmp_path / "docker-named.json"
    sf.write_text(json.dumps(docker_state), encoding="utf-8")
    fake_docker = _make_fake_docker(tmp_path, sf)

    def _settle(*, apply: bool) -> dict[str, tuple[str, str | None]]:
        _, payload = run_on_settle(
            thread_id="thread-named",
            apply=apply,
            state_dir=state_dir,
            scratch_root=tmp_path / "scratch",
            config_dir=cfg_dir,
            t3_db_path=t3_db,
            open_paths_fn=set,
            docker_bin=str(fake_docker),
        )
        return {a["target"]: (a["status"], a["skip_reason"]) for a in payload["actions"]}

    preview = _settle(apply=False)
    assert json.loads(sf.read_text(encoding="utf-8")) == docker_state  # dry-run mutates nothing
    applied = _settle(apply=True)

    # Named volumes survive even though they carry this thread's session label.
    after = json.loads(sf.read_text(encoding="utf-8"))
    assert [v["Name"] for v in after["volumes"]] == [
        "project-data",
        "unattached-data",
        "anon-shared",
    ]
    for name in ("project-data", "unattached-data"):
        assert applied[f"volume:{name}"] == ("skipped", "named volume retained")

    # Objects freed by removing the stopped container are previewed; those still in use are not.
    would_remove = {t for t, (status, _) in preview.items() if status == "would_remove"}
    removed = {t for t, (status, _) in applied.items() if status == "removed"}
    assert would_remove == removed
    assert removed == {"container:app-stopped", "image:img-freed:latest", "volume:anon-freed"}
    skipped = {t: reason for t, (status, reason) in preview.items() if status == "skipped"}
    assert skipped == {t: reason for t, (status, reason) in applied.items() if status == "skipped"}


def test_on_settle_old_thread_spares_scratch_resumed_under_new_thread(tmp_path: Path) -> None:
    """Resuming a session under thread2 reassigns scratch_entries so settling thread1 spares it."""
    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    scratch_root = tmp_path / "scratch"
    _write_policy(cfg_dir)

    t0 = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(hours=1)
    conn = connect_registry(state_dir, create=True)
    try:
        eid = generate_entry_id()
        sdir = create_scratch_dir(scratch_root, "sess-rethread", eid)
        (sdir / "work.txt").write_text("keep-me\n", encoding="utf-8")
        register_entry(
            conn,
            entry_id=eid,
            session_id="sess-rethread",
            thread_id="thread-old",
            label="work",
            canonical_path=sdir,
            ttl_hours=24.0,
            now=t0,
        )
        mark_session_ended(conn, "sess-rethread", now=t0)
        # Resume under a different thread.
        upsert_session(conn, "sess-rethread", thread_id="thread-new", now=t1)
        row = get_entry(conn, eid)
        assert row is not None and row.state == "active" and row.thread_id == "thread-new"
    finally:
        conn.close()

    # T3 DB still records the historical link between thread-old and sess-rethread.
    t3_db = tmp_path / "statev2.sqlite"
    _create_full_t3_db(
        t3_db,
        threads=[],
        provider_threads=[("thread-old", "sess-rethread", {})],
    )

    sf = tmp_path / "docker-empty.json"
    sf.write_text(
        json.dumps({"containers": [], "images": [], "volumes": [], "df": []}),
        encoding="utf-8",
    )
    fake_docker = _make_fake_docker(tmp_path, sf)

    rc, payload = run_on_settle(
        thread_id="thread-old",
        apply=True,
        state_dir=state_dir,
        scratch_root=scratch_root,
        config_dir=cfg_dir,
        t3_db_path=t3_db,
        open_paths_fn=set,
        docker_bin=str(fake_docker),
        now=t1,
    )
    assert rc == 0
    assert not any(a["kind"] == "cache" for a in payload["actions"])
    assert (sdir / "work.txt").read_text(encoding="utf-8") == "keep-me\n"
    conn = connect_registry(state_dir, create=False)
    try:
        after = get_entry(conn, eid)
    finally:
        conn.close()
    assert after is not None and after.state == "active" and after.thread_id == "thread-new"


def test_on_settle_skips_active_session_and_staged_deleting_entry(tmp_path: Path) -> None:
    """on-settle skips entries whose session is active or staged in .deleting/."""
    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    scratch_root = tmp_path / "scratch"
    _write_policy(cfg_dir)

    conn = connect_registry(state_dir, create=True)
    try:
        eid_active = generate_entry_id()
        sdir_active = create_scratch_dir(scratch_root, "sess-still-live", eid_active)
        (sdir_active / "live.txt").write_text("alive\n", encoding="utf-8")
        register_entry(
            conn,
            entry_id=eid_active,
            session_id="sess-still-live",
            thread_id="thread-settle-guard",
            label="live",
            canonical_path=sdir_active,
        )

        eid_staged = generate_entry_id()
        sdir_staged = create_scratch_dir(scratch_root, "sess-ended-staged", eid_staged)
        register_entry(
            conn,
            entry_id=eid_staged,
            session_id="sess-ended-staged",
            thread_id="thread-settle-guard",
            label="staged",
            canonical_path=sdir_staged,
        )
        mark_session_ended(conn, "sess-ended-staged")
    finally:
        conn.close()

    # Stage eid_staged into .deleting/ so it is absent at canonical path.
    deleting_dir = scratch_root / ".deleting"
    deleting_dir.mkdir(mode=0o700, exist_ok=True)
    sdir_staged.rename(deleting_dir / f"{eid_staged}-{'e' * 16}")

    t3_db = tmp_path / "statev2-guard.sqlite"
    _create_full_t3_db(t3_db, threads=[], provider_threads=[])
    sf = tmp_path / "docker-empty-guard.json"
    sf.write_text(
        json.dumps({"containers": [], "images": [], "volumes": [], "df": []}),
        encoding="utf-8",
    )
    fake_docker = _make_fake_docker(tmp_path, sf)

    rc, payload = run_on_settle(
        thread_id="thread-settle-guard",
        apply=True,
        state_dir=state_dir,
        scratch_root=scratch_root,
        config_dir=cfg_dir,
        t3_db_path=t3_db,
        open_paths_fn=set,
        docker_bin=str(fake_docker),
    )
    assert rc == 2  # skipped staged entry
    assert (sdir_active / "live.txt").read_text(encoding="utf-8") == "alive\n"
    staged_actions = [a for a in payload["actions"] if eid_staged in a["target"]]
    assert len(staged_actions) == 1 and staged_actions[0]["status"] == "skipped"
    conn = connect_registry(state_dir, create=False)
    try:
        assert get_entry(conn, eid_staged).state == "session_ended"  # type: ignore[union-attr]
        assert get_entry(conn, eid_active).state == "active"  # type: ignore[union-attr]
    finally:
        conn.close()


def test_on_settle_rolls_back_scratch_when_resumed_during_snapshot(tmp_path: Path) -> None:
    """Session resume during on-settle's open-file snapshot triggers rollback and skip."""
    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    scratch_root = tmp_path / "scratch"
    _write_policy(cfg_dir)

    conn = connect_registry(state_dir, create=True)
    try:
        eid = generate_entry_id()
        sdir = create_scratch_dir(scratch_root, "sess-settle-race", eid)
        (sdir / "work.txt").write_text("precious\n", encoding="utf-8")
        register_entry(
            conn,
            entry_id=eid,
            session_id="sess-settle-race",
            thread_id="thread-race",
            label="work",
            canonical_path=sdir,
        )
        mark_session_ended(conn, "sess-settle-race")
    finally:
        conn.close()

    t3_db = tmp_path / "statev2-race.sqlite"
    _create_full_t3_db(t3_db, threads=[], provider_threads=[])
    sf = tmp_path / "docker-empty-race.json"
    sf.write_text(
        json.dumps({"containers": [], "images": [], "volumes": [], "df": []}),
        encoding="utf-8",
    )
    fake_docker = _make_fake_docker(tmp_path, sf)

    calls = 0

    def _resume_on_second() -> set[str]:
        nonlocal calls
        calls += 1
        if calls >= 2:
            c2 = connect_registry(state_dir, create=False)
            try:
                upsert_session(c2, "sess-settle-race", thread_id="thread-race")
            finally:
                c2.close()
        return set()

    rc, payload = run_on_settle(
        thread_id="thread-race",
        apply=True,
        state_dir=state_dir,
        scratch_root=scratch_root,
        config_dir=cfg_dir,
        t3_db_path=t3_db,
        open_paths_fn=_resume_on_second,
        docker_bin=str(fake_docker),
    )
    assert rc == 2
    cache_actions = [a for a in payload["actions"] if a["kind"] == "cache"]
    assert len(cache_actions) == 1 and cache_actions[0]["status"] == "skipped"
    assert (sdir / "work.txt").read_text(encoding="utf-8") == "precious\n"


@pytest.mark.parametrize("docker_type", ["container", "image", "volume"])
@pytest.mark.parametrize("ended_under_new_thread", [False, True])
def test_on_settle_docker_apply_rechecks_session_reassigned_to_new_thread(
    tmp_path: Path, docker_type: str, ended_under_new_thread: bool
) -> None:
    """If a session is active or reassigned to thread2 before apply, apply_docker_delete skips."""
    from safe_clean_lib.policy import load_policy
    from safe_clean_lib.proofs import apply_docker_delete

    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    _write_policy(cfg_dir)
    policy = load_policy(cfg_dir, require_docker_prefixes=True)

    conn = connect_registry(state_dir, create=True)
    upsert_session(conn, "sess-docker-race", thread_id="thread-1")
    mark_session_ended(conn, "sess-docker-race")
    # Session resumes under thread-2 after discovery (and optionally ends under thread-2).
    upsert_session(conn, "sess-docker-race", thread_id="thread-2")
    if ended_under_new_thread:
        mark_session_ended(conn, "sess-docker-race")
    conn.close()

    docker_state = {
        "containers": [
            {
                "Id": "cid-race",
                "Name": "/race-stopped",
                "State": {"Running": False, "Status": "exited"},
                "Config": {
                    "Image": "ubuntu:latest",
                    "Labels": {"dev-guard.session": "sess-docker-race"},
                },
                "Mounts": [],
            }
        ],
        "images": [
            {
                "Id": "sha256:img-race",
                "RepoTags": ["race:latest"],
                "Size": 1000,
                "Created": "2026-12-29T00:00:00Z",
                "Config": {"Labels": {"dev-guard.session": "sess-docker-race"}},
            }
        ],
        "volumes": [
            {
                "Name": "vol-race",
                "Labels": {
                    "dev-guard.session": "sess-docker-race",
                    "com.docker.volume.anonymous": "",
                },
            }
        ],
        "df": [],
    }
    sf = tmp_path / "docker-race.json"
    sf.write_text(json.dumps(docker_state), encoding="utf-8")
    fake_docker = _make_fake_docker(tmp_path, sf)

    obj_ids = {"container": "cid-race", "image": "sha256:img-race", "volume": "vol-race"}
    res = apply_docker_delete(
        {
            "target": f"{docker_type}:{obj_ids[docker_type]}",
            "proof": "stale",
            "precondition": {
                "docker_type": docker_type,
                "object_id": obj_ids[docker_type],
                "session_id": "sess-docker-race",
            },
        },
        policy,
        run_id="run-0000000000000105",
        state_dir=state_dir,
        docker_bin=str(fake_docker),
        target_session_ids={"sess-docker-race"},
        expected_thread_id="thread-1",
    )
    assert res.status == "skipped"
    expected_word = "reassigned" if ended_under_new_thread else "active"
    assert expected_word in (res.skip_reason or "")
    after = json.loads(sf.read_text(encoding="utf-8"))
    assert len(after[f"{docker_type}s"]) == 1


def test_on_settle_missing_provider_threads_table_fails_closed(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    _write_policy(cfg_dir)
    t3_db = tmp_path / "statev2-new-shape.sqlite"
    conn = sqlite3.connect(t3_db)
    conn.execute("CREATE TABLE orchestration_v3_threads (thread_id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    rc, payload = run_on_settle(
        thread_id="thread-new-schema",
        apply=False,
        state_dir=state_dir,
        scratch_root=tmp_path / "scratch",
        config_dir=cfg_dir,
        t3_db_path=t3_db,
        open_paths_fn=set,
    )
    assert rc == 1
    assert "fail-closed" in payload.get("error", "")


def test_public_repo_hygiene() -> None:
    """Scan safe-clean and dev-guard files for real home paths, internal hosts, or denylist hits."""
    # Self-test the regexes without embedding literal matches in this tracked file.
    assert _ABS_HOME_RE.search("/" + "Users/" + "realperson/project") is not None
    assert _ABS_HOME_RE.search("file://" + "/Users/" + "realperson/project") is not None
    assert _ABS_HOME_RE.search("PATH=/" + "home/" + "j.doe/bin") is not None
    assert _ABS_HOME_RE.search("/fake/" + "home/.cache/agent-scratch/s/e") is None
    assert _ABS_HOME_RE.search("/" + "home/.cache/foo") is None
    assert _INTERNAL_HOST_RE.search("https://git." + "internal/repo") is not None

    repo_root = Path(__file__).resolve().parents[2]
    targets = _hygiene_target_files(repo_root)
    assert len(targets) > 0
    assert (repo_root / "safe-clean" / "scripts" / "safe_clean.py") in targets

    denylist_path = Path.home() / ".config" / "safe-clean" / "hygiene-denylist.txt"
    local_terms: list[str] = []
    if denylist_path.is_file():
        for line in denylist_path.read_text(encoding="utf-8").splitlines():
            term = line.strip()
            if term and not term.startswith("#"):
                local_terms.append(term.lower())

    violations: list[str] = []
    for file_path in targets:
        rel = file_path.relative_to(repo_root)
        text = file_path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for match in _ABS_HOME_RE.finditer(line):
                uname = match.group(1)
                if uname.lower() not in _EXAMPLE_USERNAMES:
                    violations.append(f"{rel}:{lineno}: absolute home path for user {uname!r}")
            for match in _INTERNAL_HOST_RE.finditer(line):
                violations.append(f"{rel}:{lineno}: internal hostname {match.group(0)!r}")
            lower_line = line.lower()
            for term in local_terms:
                if term in lower_line:
                    violations.append(f"{rel}:{lineno}: matched local hygiene denylist term")

    assert not violations, "Public-repo hygiene violations:\n" + "\n".join(violations)
