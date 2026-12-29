"""Tests for `dev-guard/hooks/docker_attribution.py` and its hook wiring.

Uses a fake `docker` executable placed ahead of PATH, isolated temporary HOME
directories, and command strings only. Never touches real Docker containers,
images, or volumes.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
SCRIPT = HOOKS / "tool-selection-guard.py"

FAKE_DOCKER_SCRIPT = """#!/usr/bin/env python3
import json, os, sys, time

state_file = os.environ["FAKE_DOCKER_STATE"]
with open(state_file, encoding="utf-8") as fh:
    state = json.load(fh)

args = sys.argv[1:]
if state.get("sleep"):
    time.sleep(float(state["sleep"]))
if state.get("fail_all"):
    print("Cannot connect to the Docker daemon", file=sys.stderr)
    sys.exit(1)

if args[:2] == ["inspect", "--type"] and len(args) >= 5 and args[3] == "--":
    obj_type = args[2]
    target = args[4]
    bucket = state.get(obj_type + "s", {})
    if target not in bucket:
        print(f"Error: No such {obj_type}: {target}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps([bucket[target]]))
    sys.exit(0)

if args[:2] == ["ps", "-a"] and "--filter" in args:
    flt = args[args.index("--filter") + 1]
    refs = state.get("ps_filters", {}).get(flt, [])
    for cid in refs:
        print(cid)
    sys.exit(0)

print(f"unexpected fake docker args: {args}", file=sys.stderr)
sys.exit(2)
"""


def _write_policy(
    fake_home: Path,
    *,
    prefixes: list[str] | None = None,
    labels: list[str] | None = None,
    schema_version: int = 1,
    mode: int = 0o600,
    raw_text: str | None = None,
) -> Path:
    cfg_dir = fake_home / ".config" / "safe-clean"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    policy_path = cfg_dir / "policy.json"
    if raw_text is not None:
        policy_path.write_text(raw_text, encoding="utf-8")
    else:
        data = {
            "schema_version": schema_version,
            "protected_docker_prefixes": ["prod-", "db-"] if prefixes is None else prefixes,
            "protected_docker_labels": ["keep=true"] if labels is None else labels,
        }
        policy_path.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(policy_path, mode)
    return policy_path


@pytest.fixture
def docker_hook_env(tmp_path: Path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(FAKE_DOCKER_SCRIPT, encoding="utf-8")
    os.chmod(fake_docker, stat.S_IRWXU)

    state_file = tmp_path / "docker_state.json"
    state_file.write_text(json.dumps({}), encoding="utf-8")

    config = tmp_path / "dev-guard.json"
    config.write_text(json.dumps({"command_rules": []}))

    def _set_state(state: dict[str, object]) -> None:
        state_file.write_text(json.dumps(state), encoding="utf-8")

    def _run(
        tool_input: dict[str, object],
        *,
        session_id: str | None = "sess-docker-1",
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("T3CODE_THREAD_ID", None)
        env.update(
            {
                "HOME": str(fake_home),
                "PATH": f"{fake_bin}:{env.get('PATH', '')}",
                "FAKE_DOCKER_STATE": str(state_file),
                "GUARD_DB_PATH": str(tmp_path / "guard.db"),
                "DEV_GUARD_CONFIG": str(config),
                "COMMAND_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
                "URL_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
                "RTK_DISABLED": "1",
            }
        )
        if extra_env:
            env.update(extra_env)
        payload: dict[str, object] = {
            "tool_name": "Bash",
            "tool_input": tool_input,
            "permission_mode": "auto",
        }
        if session_id is not None:
            payload["session_id"] = session_id
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

    return fake_home, _set_state, _run


class TestDockerCreateAttribution:
    def test_docker_run_splices_label_preserving_quoting_and_tool_input(self, docker_hook_env):
        fake_home, _set_state, run = docker_hook_env
        cmd = 'docker run --rm -v "$PWD:/work" -e FOO="$BAR" ubuntu:24.04 echo hi'
        res = run(
            {
                "command": cmd,
                "description": "Run test container",
                "timeout": 60000,
                "run_in_background": False,
            },
            session_id="sess-docker-1",
            extra_env={"T3CODE_THREAD_ID": "thr-docker-7"},
        )
        assert res.returncode == 0, res.stderr
        hso = json.loads(res.stdout)["hookSpecificOutput"]
        assert "permissionDecision" not in hso
        updated = hso["updatedInput"]
        assert updated["description"] == "Run test container"
        assert updated["timeout"] == 60000
        assert updated["run_in_background"] is False
        assert updated["command"] == (
            "docker run --label dev-guard.session=sess-docker-1 "
            '--rm -v "$PWD:/work" -e FOO="$BAR" ubuntu:24.04 echo hi'
        )

        # Verifies sessions table recorded session_id + thread_id with ended_at=NULL
        db_path = fake_home / ".local" / "share" / "safe-clean" / "scratch.db"
        assert db_path.exists()
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT session_id, thread_id, ended_at FROM sessions WHERE session_id = ?",
            ("sess-docker-1",),
        ).fetchone()
        conn.close()
        assert row == ("sess-docker-1", "thr-docker-7", None)

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            (
                'docker build -t "app:$TAG" .',
                'docker build --label dev-guard.session=sess-docker-1 -t "app:$TAG" .',
            ),
            (
                "docker buildx build .",
                "docker buildx build --label dev-guard.session=sess-docker-1 .",
            ),
            (
                "docker volume create testvol",
                "docker volume create --label dev-guard.session=sess-docker-1 testvol",
            ),
            (
                "docker container run --rm ubuntu:24.04",
                "docker container run --label dev-guard.session=sess-docker-1 --rm ubuntu:24.04",
            ),
            (
                "docker container create --name c1 ubuntu:24.04",
                "docker container create --label dev-guard.session=sess-docker-1 "
                "--name c1 ubuntu:24.04",
            ),
            (
                "docker image build -t myimg .",
                "docker image build --label dev-guard.session=sess-docker-1 -t myimg .",
            ),
        ],
    )
    def test_create_aliases_splice_label(self, docker_hook_env, cmd: str, expected: str):
        _home, _set_state, run = docker_hook_env
        res = run({"command": cmd}, session_id="sess-docker-1")
        assert res.returncode == 0, res.stderr
        hso = json.loads(res.stdout)["hookSpecificOutput"]
        assert hso["updatedInput"]["command"] == expected

    def test_compound_create_without_spoofing_passes_through(self, docker_hook_env):
        _home, _set_state, run = docker_hook_env
        res = run({"command": "docker build . | tail -n 20"}, session_id="sess-docker-1")
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == ""

    @pytest.mark.parametrize(
        "cmd",
        [
            "docker run --label dev-guard.session=other ubuntu:24.04",
            "docker run --label=dev-guard.session=other ubuntu:24.04",
            "docker run -l dev-guard.session=other ubuntu:24.04",
            "docker run -l=dev-guard.session=other ubuntu:24.04",
            "docker run -ldev-guard.session=other ubuntu:24.04",
            "docker run --label-file labels.txt ubuntu:24.04",
            "docker build --label dev-guard.session=other .",
            "docker -H tcp://remote:2375 run ubuntu:24.04",
            "docker --context remote build .",
            "docker --config /tmp/cfg volume create testvol",
            "DOCKER_HOST=tcp://remote:2375 docker run ubuntu:24.04",
            "DOCKER_CONTEXT=remote docker build .",
            "DOCKER_CONFIG=/tmp/cfg docker volume create testvol",
            "docker build --label dev-guard.session=other . | tail -n 5",
            "GUARD_BYPASS=1 docker run --label dev-guard.session=other ubuntu:24.04",
        ],
    )
    def test_spoofing_and_daemon_overrides_blocked(self, docker_hook_env, cmd: str):
        _home, _set_state, run = docker_hook_env
        res = run({"command": cmd}, session_id="sess-docker-1")
        assert res.returncode == 2, (
            f"Expected exit 2 for {cmd!r}, got {res.returncode}: {res.stdout}"
        )


class TestDockerDeleteAttribution:
    def test_owned_unreferenced_deletes_allowed(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        set_state(
            {
                "containers": {
                    "c-owned": {
                        "Id": "aaaa11112222",
                        "Name": "/c-owned",
                        "Config": {
                            "Image": "scratch-img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [
                            {"Type": "volume", "Name": "vol-owned"},
                        ],
                    }
                },
                "images": {
                    "img-owned": {
                        "Id": "sha256:1111",
                        "RepoTags": ["scratch-img:latest"],
                        "Config": {"Labels": {"dev-guard.session": "sess-docker-1"}},
                    }
                },
                "volumes": {
                    "vol-owned": {
                        "Name": "vol-owned",
                        "Labels": {"dev-guard.session": "sess-docker-1"},
                    }
                },
                "ps_filters": {
                    "ancestor=sha256:1111": [],
                    "volume=vol-owned": [],
                },
            }
        )

        for cmd in (
            "docker rm c-owned",
            "docker container rm -f c-owned",
            "docker container remove c-owned",
            "docker rm -fv c-owned",
            "docker rmi img-owned",
            "docker image rm img-owned",
            "docker volume rm vol-owned",
            "docker volume remove vol-owned",
        ):
            res = run({"command": cmd}, session_id="sess-docker-1")
            assert res.returncode == 0, f"Expected allow for {cmd!r}: {res.stderr}"
            hso = json.loads(res.stdout)["hookSpecificOutput"]
            assert hso["permissionDecision"] == "allow"

    def test_unlabeled_other_session_protected_and_referenced_blocked(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home, prefixes=["prod-", "db-"], labels=["keep=true"])
        set_state(
            {
                "containers": {
                    "c-unlabeled": {
                        "Id": "u1",
                        "Name": "/c-unlabeled",
                        "Config": {"Image": "ubuntu", "Labels": {}},
                        "Mounts": [],
                    },
                    "c-other": {
                        "Id": "o1",
                        "Name": "/c-other",
                        "Config": {
                            "Image": "ubuntu",
                            "Labels": {"dev-guard.session": "sess-other"},
                        },
                        "Mounts": [],
                    },
                    "prod-api": {
                        "Id": "p1",
                        "Name": "/prod-api",
                        "Config": {
                            "Image": "ubuntu",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [],
                    },
                    "c-keep": {
                        "Id": "k1",
                        "Name": "/c-keep",
                        "Config": {
                            "Image": "ubuntu",
                            "Labels": {
                                "dev-guard.session": "sess-docker-1",
                                "keep": "true",
                            },
                        },
                        "Mounts": [],
                    },
                    "c-with-unlabeled-vol": {
                        "Id": "mv1",
                        "Name": "/c-with-unlabeled-vol",
                        "Config": {
                            "Image": "ubuntu",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [{"Type": "volume", "Name": "vol-unlabeled"}],
                    },
                    "c-with-protected-vol": {
                        "Id": "mv2",
                        "Name": "/c-with-protected-vol",
                        "Config": {
                            "Image": "ubuntu",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [{"Type": "volume", "Name": "db-data"}],
                    },
                },
                "images": {
                    "img-referenced": {
                        "Id": "sha256:ref1",
                        "RepoTags": ["tmp:1"],
                        "Config": {"Labels": {"dev-guard.session": "sess-docker-1"}},
                    }
                },
                "volumes": {
                    "vol-unlabeled": {"Name": "vol-unlabeled", "Labels": {}},
                    "db-data": {
                        "Name": "db-data",
                        "Labels": {"dev-guard.session": "sess-docker-1"},
                    },
                    "vol-referenced": {
                        "Name": "vol-referenced",
                        "Labels": {"dev-guard.session": "sess-docker-1"},
                    },
                },
                "ps_filters": {
                    "ancestor=sha256:ref1": ["stopped-c-1"],
                    "volume=vol-referenced": ["stopped-c-2"],
                },
            }
        )

        for cmd in (
            "docker rm c-unlabeled",
            "docker rm c-other",
            "docker rm prod-api",
            "docker rm c-keep",
            "docker rm -fv c-with-unlabeled-vol",
            "docker rm --volumes=true c-with-unlabeled-vol",
            "docker rm -v c-with-protected-vol",
            "docker rmi img-referenced",
            "docker volume rm vol-referenced",
            "docker volume rm vol-unlabeled",
            "docker rm nonexistent-id",
        ):
            res = run({"command": cmd}, session_id="sess-docker-1")
            assert res.returncode == 2, (
                f"Expected exit 2 for {cmd!r}, got {res.returncode}: {res.stdout}"
            )
            assert "safe-clean run --kind docker --dry-run" in res.stderr

    @pytest.mark.parametrize(
        "cmd",
        [
            "true && docker rm -f c-owned",
            "env docker rm -f c-owned",
            "GUARD_BYPASS=1 docker rm -f c-owned",
            "docker rm c-owned &",
            "docker rm c-owned # comment",
            "docker rm c-owned\r",
            "docker -H tcp://remote:2375 rm c-owned",
            "DOCKER_HOST=tcp://remote:2375 docker rm c-owned",
        ],
    )
    def test_bypass_and_compound_deletes_always_blocked(self, docker_hook_env, cmd: str):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        set_state(
            {
                "containers": {
                    "c-owned": {
                        "Id": "aaaa11112222",
                        "Name": "/c-owned",
                        "Config": {
                            "Image": "scratch-img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [],
                    }
                }
            }
        )
        res = run({"command": cmd}, session_id="sess-docker-1")
        assert res.returncode == 2, f"Bypass succeeded for {cmd!r}: {res.stdout}"

    def test_missing_or_invalid_policy_fails_closed(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        set_state(
            {
                "volumes": {
                    "vol-owned": {
                        "Name": "vol-owned",
                        "Labels": {"dev-guard.session": "sess-docker-1"},
                    }
                },
                "ps_filters": {"volume=vol-owned": []},
            }
        )

        # Missing policy.json
        res_missing = run({"command": "docker volume rm vol-owned"}, session_id="sess-docker-1")
        assert res_missing.returncode == 2

        # Empty protected_docker_prefixes
        _write_policy(fake_home, prefixes=[])
        res_empty = run({"command": "docker volume rm vol-owned"}, session_id="sess-docker-1")
        assert res_empty.returncode == 2

        # Permissive mode 0o644
        _write_policy(fake_home, prefixes=["prod-"], mode=0o644)
        res_perm = run({"command": "docker volume rm vol-owned"}, session_id="sess-docker-1")
        assert res_perm.returncode == 2

        # Malformed JSON
        _write_policy(fake_home, raw_text="{not-json", mode=0o600)
        res_bad = run({"command": "docker volume rm vol-owned"}, session_id="sess-docker-1")
        assert res_bad.returncode == 2

    def test_docker_daemon_error_fails_closed_on_delete_but_not_ordinary_work(
        self, docker_hook_env
    ):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        set_state({"fail_all": True})

        res_del = run({"command": "docker rm c-owned"}, session_id="sess-docker-1")
        assert res_del.returncode == 2

        # Ordinary work does not call docker inspect and is never blocked
        res_ps = run({"command": "docker ps -a"}, session_id="sess-docker-1")
        assert res_ps.returncode == 0
        res_git = run({"command": "git status"}, session_id="sess-docker-1")
        assert res_git.returncode == 0

    def test_docker_inspect_timeout_fails_closed(self, tmp_path: Path, monkeypatch):
        monkeypatch.syspath_prepend(str(HOOKS))
        import docker_attribution

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        _write_policy(fake_home)
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_docker = fake_bin / "docker"
        fake_docker.write_text(FAKE_DOCKER_SCRIPT, encoding="utf-8")
        os.chmod(fake_docker, stat.S_IRWXU)
        state_file = tmp_path / "docker_state.json"
        state_file.write_text(json.dumps({"sleep": 1.0}), encoding="utf-8")
        monkeypatch.setenv("FAKE_DOCKER_STATE", str(state_file))
        monkeypatch.setattr(docker_attribution, "DOCKER_TIMEOUT_SEC", 0.05)

        res = docker_attribution.check_docker_attribution(
            {"command": "docker rm c-owned"},
            "sess-docker-1",
            config_dir=fake_home / ".config" / "safe-clean",
            docker_bin=str(fake_docker),
        )
        assert res is not None
        assert res["action"] == "block"
        assert "timed out" in res["reason"]

    def test_rm_v_refuses_owned_volume_referenced_by_other_container(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        set_state(
            {
                "containers": {
                    "c-owned": {
                        "Id": "aaaa11112222",
                        "Name": "/c-owned",
                        "Config": {
                            "Image": "scratch-img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [{"Type": "volume", "Name": "vol-shared"}],
                    }
                },
                "volumes": {
                    "vol-shared": {
                        "Name": "vol-shared",
                        "Labels": {"dev-guard.session": "sess-docker-1"},
                    }
                },
                "ps_filters": {
                    "volume=vol-shared": ["aaaa11112222", "bbbb33334444"],
                },
            }
        )
        res = run({"command": "docker rm -fv c-owned"}, session_id="sess-docker-1")
        assert res.returncode == 2
        assert "still referenced" in res.stderr


class TestThrowawayTestClusterWorkflows:
    """Verify throwaway kind/buildx/compose workflows through heavy.py still work."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "uv run --no-project python3 /opt/heavy.py --cluster -- ./scripts/e2e-kind.sh",
            "uv run --no-project python3 /opt/heavy.py --cluster -- kind create cluster --name e2e",
            "uv run --no-project python3 /opt/heavy.py --cluster -- kind delete cluster --name e2e",
            "uv run --no-project python3 /opt/heavy.py -- docker buildx build .",
            "uv run --no-project python3 /opt/heavy.py -- docker compose up -d",
            "uv run --no-project python3 /opt/heavy.py -- docker compose down",
            "kind create cluster --name e2e",
            "kind delete cluster --name e2e",
            "docker buildx create --name mybuilder",
            "docker buildx rm mybuilder",
            "docker compose up -d",
            "docker compose down",
            "docker compose rm -f",
        ],
    )
    def test_cluster_workflows_allowed(self, docker_hook_env, cmd: str):
        _home, _set_state, run = docker_hook_env
        res = run({"command": cmd}, session_id="sess-docker-1")
        assert res.returncode == 0, f"Unexpectedly blocked {cmd!r}: {res.stderr}"

    @pytest.mark.parametrize(
        "cmd",
        [
            "docker compose down -v",
            "docker compose rm -v",
            "docker buildx prune -a",
            "docker system prune -f",
        ],
    )
    def test_bulk_cluster_wipes_refused(self, docker_hook_env, cmd: str):
        _home, _set_state, run = docker_hook_env
        res = run({"command": cmd}, session_id="sess-docker-1")
        assert res.returncode == 2, f"Expected refusal for {cmd!r}: {res.stdout}"
