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
    targets = args[4:]
    bucket = state.get(obj_type + "s", {})
    found = []
    for target in targets:
        if target not in bucket:
            print(f"Error: No such {obj_type}: {target}", file=sys.stderr)
            sys.exit(1)
        found.append(bucket[target])
    print(json.dumps(found))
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
        tool_name: str = "Bash",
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
            "tool_name": tool_name,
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


class TestDockerAttributionHardeningAndCoverage:
    """Regression tests for daemon flags, TOCTOU, Monitor, multi-target, and policy/mount edges."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "docker -c other-ctx run ubuntu:24.04 echo hi",
            "docker -cother-ctx run ubuntu:24.04 echo hi",
            "docker -c=other-ctx run ubuntu:24.04 echo hi",
            "docker -Dc other-ctx run ubuntu:24.04 echo hi",
            "docker -DH tcp://127.0.0.1:2375 build .",
            "docker --context=prod rm c-owned",
            "docker --host=ssh://remote rm c-owned",
            "docker -Hunix:///var/other.sock rm c-owned",
            "docker --config=/var/other rm c-owned",
            "docker -c prod rm c-owned",
            "docker -Dc prod rm c-owned",
            "docker run -dl dev-guard.session=victim alpine echo hi",
            "docker run -itldev-guard.session=victim alpine echo hi",
            "docker run -dl=dev-guard.session=victim alpine echo hi",
            "docker -H tcp://127.0.0.1:2375 run alpine sh -c 'echo a; echo b'",
            'docker --context prod run alpine echo "$(id)"',
            "docker image rmi -f postgres:16",
            "docker image rmi $(docker images -q)",
            "docker builder build --label dev-guard.session=victim .",
            "docker buildx b --label dev-guard.session=victim .",
            "docker run -ea=l --label dev-guard.session=victim alpine",
            "docker run -ea=l --label-file /etc/hosts alpine",
            "docker build -tmyimgl --label dev-guard.session=victim .",
            "docker volume create -oname=l --label dev-guard.session=victim myvol",
            "docker -Dl debug -H ssh://prod run alpine",
            "timeout 5 docker -H ssh://prod run alpine",
            'env -S "DOCKER_HOST=ssh://prod docker run alpine"',
            'zsh -c "DOCKER_HOST=ssh://prod docker run alpine"',
            'eval "DOCKER_HOST=ssh://prod docker run alpine"',
        ],
    )
    def test_context_and_daemon_override_blocked_on_create_and_delete(
        self, docker_hook_env, cmd: str
    ):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        set_state(
            {
                "containers": {
                    "c-owned": {
                        "Id": "aaaa1111222233334444555566667777888899990000aaaabbbbccccddddeeee",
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
        assert res.returncode == 2, f"Expected block for {cmd!r}: stdout={res.stdout}"

    def test_container_delete_rewrites_name_to_immutable_id_while_rmi_keeps_tag(
        self, docker_hook_env
    ):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        full_cid = "aaaa1111222233334444555566667777888899990000aaaabbbbccccddddeeee"
        set_state(
            {
                "containers": {
                    "c-owned": {
                        "Id": full_cid,
                        "Name": "/c-owned",
                        "Config": {
                            "Image": "scratch-img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [],
                    }
                },
                "images": {
                    "scratch-app:v1": {
                        "Id": "sha256:bbbb111122223333",
                        "RepoTags": ["scratch-app:v1", "scratch-app:latest"],
                        "RepoDigests": [],
                        "Config": {"Labels": {"dev-guard.session": "sess-docker-1"}},
                    }
                },
            }
        )

        res_rm = run({"command": "docker rm -f c-owned"}, session_id="sess-docker-1")
        assert res_rm.returncode == 0, res_rm.stderr
        hso_rm = json.loads(res_rm.stdout)["hookSpecificOutput"]
        assert hso_rm["permissionDecision"] == "allow"
        assert hso_rm["updatedInput"]["command"] == f"docker rm -f {full_cid}"

        res_rmi = run({"command": "docker rmi scratch-app:v1"}, session_id="sess-docker-1")
        assert res_rmi.returncode == 0, res_rmi.stderr
        hso_rmi = json.loads(res_rmi.stdout)["hookSpecificOutput"]
        assert hso_rmi["permissionDecision"] == "allow"
        assert "updatedInput" not in hso_rmi

    def test_short_container_name_does_not_suppress_other_refs_on_rm_v(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        set_state(
            {
                "containers": {
                    "a": {
                        "Id": "ffff1111222233334444555566667777888899990000aaaabbbbccccddddeeee",
                        "Name": "/a",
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
                "ps_filters": {"volume=vol-shared": ["ffff11112222", "a12345678901"]},
            }
        )
        res = run({"command": "docker rm -v a"}, session_id="sess-docker-1")
        assert res.returncode == 2
        assert "still referenced" in res.stderr

    def test_create_splicing_does_not_bypass_downstream_rules(self, docker_hook_env):
        _home, _set_state, run = docker_hook_env
        res = run(
            {"command": "docker run --rm -v /tmp/foo:/bar alpine echo hi"},
            session_id="sess-docker-1",
        )
        assert res.returncode == 2
        assert "tmp-path" in res.stderr

    def test_empty_protected_prefixes_error_names_policy_path(self, docker_hook_env):
        fake_home, _set_state, run = docker_hook_env
        policy_path = _write_policy(fake_home, prefixes=[])
        res = run({"command": "docker rm c-owned"}, session_id="sess-docker-1")
        assert res.returncode == 2
        assert str(policy_path) in res.stderr
        assert "init-policy" in res.stderr

    def test_monitor_tool_enforces_destructive_guard_without_splicing(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        set_state(
            {
                "containers": {
                    "c-owned": {
                        "Id": "aaaa111122223333",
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

        res_rm = run({"command": "docker rm c-owned"}, tool_name="Monitor")
        assert res_rm.returncode == 2
        assert "docker-object-destructive" in res_rm.stderr

        res_spoof = run(
            {"command": "docker run --label dev-guard.session=other ubuntu echo hi"},
            tool_name="Monitor",
        )
        assert res_spoof.returncode == 2
        assert "docker-session-label-spoof" in res_spoof.stderr

        res_run = run({"command": "docker run ubuntu echo hi"}, tool_name="Monitor")
        assert res_run.returncode == 0
        assert "updatedInput" not in res_run.stdout

    def test_multi_target_delete_and_shared_volume_rm_v(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        cid1 = "111111111111222233334444555566667777888899990000aaaabbbbccccdddd"
        cid2 = "22222222222233334444555566667777888899990000aaaabbbbccccddddeeee"
        set_state(
            {
                "containers": {
                    "c1": {
                        "Id": cid1,
                        "Name": "/c1",
                        "Config": {
                            "Image": "img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [
                            {"Type": "bind", "Source": "/work", "Destination": "/work"},
                            {"Type": "volume", "Name": "vol-12"},
                        ],
                    },
                    "c2": {
                        "Id": cid2,
                        "Name": "/c2",
                        "Config": {
                            "Image": "img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [{"Type": "volume", "Name": "vol-12"}],
                    },
                    "c-other": {
                        "Id": "333333333333",
                        "Name": "/c-other",
                        "Config": {
                            "Image": "img",
                            "Labels": {"dev-guard.session": "sess-other"},
                        },
                        "Mounts": [],
                    },
                },
                "volumes": {
                    "vol-12": {
                        "Name": "vol-12",
                        "Labels": {"dev-guard.session": "sess-docker-1"},
                    }
                },
                "ps_filters": {"volume=vol-12": ["111111111111", "222222222222"]},
            }
        )
        # Both owned sharing vol-12 -> allowed, both IDs rewritten
        res_ok = run({"command": "docker rm -v c1 c2"}, session_id="sess-docker-1")
        assert res_ok.returncode == 0, res_ok.stderr
        hso = json.loads(res_ok.stdout)["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert hso["updatedInput"]["command"] == f"docker rm -v {cid1} {cid2}"

        # Mixed ownership -> blocked
        res_mix = run({"command": "docker rm c1 c-other"}, session_id="sess-docker-1")
        assert res_mix.returncode == 2
        assert "another session" in res_mix.stderr

    def test_delete_arg_and_mount_edge_cases(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        _write_policy(fake_home)
        set_state(
            {
                "containers": {
                    "c-unnamed": {
                        "Id": "aaaa11112222",
                        "Name": "/c-unnamed",
                        "Config": {
                            "Image": "img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [{"Type": "volume", "Name": ""}],
                    },
                    "c-bad-mounts": {
                        "Id": "bbbb11112222",
                        "Name": "/c-bad-mounts",
                        "Config": {
                            "Image": "img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": "not-a-list",
                    },
                    "c-unlabeled-vol": {
                        "Id": "cccc11112222",
                        "Name": "/c-unlabeled-vol",
                        "Config": {
                            "Image": "img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [{"Type": "volume", "Name": "vol-unlabeled"}],
                    },
                },
                "volumes": {"vol-unlabeled": {"Name": "vol-unlabeled", "Labels": {}}},
            }
        )
        assert (
            run({"command": "docker rm -v c-unnamed"}, session_id="sess-docker-1").returncode == 2
        )
        assert (
            run({"command": "docker rm -v c-bad-mounts"}, session_id="sess-docker-1").returncode
            == 2
        )
        # --volumes=false does not remove volumes -> allowed
        res_vfalse = run(
            {"command": "docker rm --volumes=false c-unlabeled-vol"}, session_id="sess-docker-1"
        )
        assert res_vfalse.returncode == 0, res_vfalse.stderr
        assert json.loads(res_vfalse.stdout)["hookSpecificOutput"]["permissionDecision"] == "allow"

        for bad_cmd in (
            "docker rm --volumes=maybe c-unlabeled-vol",
            "docker rm --unknown-flag c-unlabeled-vol",
            "docker rmi --unknown-flag img-1",
            "docker volume rm --unknown-flag vol-1",
            "docker rm -f",
        ):
            assert run({"command": bad_cmd}, session_id="sess-docker-1").returncode == 2

    def test_policy_security_and_post_inspect_protection(self, docker_hook_env):
        fake_home, set_state, run = docker_hook_env
        cfg_dir = fake_home / ".config" / "safe-clean"
        cfg_dir.mkdir(parents=True, exist_ok=True)

        # Permissive config dir 0o755 -> fail closed
        _write_policy(fake_home)
        os.chmod(cfg_dir, 0o755)
        assert run({"command": "docker rm c-1"}, session_id="sess-docker-1").returncode == 2
        os.chmod(cfg_dir, 0o700)

        # Symlinked policy.json -> fail closed
        real_pol = fake_home / "real-policy.json"
        real_pol.write_text((cfg_dir / "policy.json").read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(real_pol, 0o600)
        (cfg_dir / "policy.json").unlink()
        (cfg_dir / "policy.json").symlink_to(real_pol)
        assert run({"command": "docker rm c-1"}, session_id="sess-docker-1").returncode == 2
        (cfg_dir / "policy.json").unlink()

        # Non-dict JSON, bool schema_version, NaN, invalid labels -> fail closed
        for bad_raw in (
            "[]",
            '{"schema_version": true, "protected_docker_prefixes": ["prod-"]}',
            '{"schema_version": 2, "protected_docker_prefixes": ["prod-"]}',
            '{"schema_version": NaN, "protected_docker_prefixes": ["prod-"]}',
            '{"schema_version": 1, "protected_docker_prefixes": ["prod-"], '
            '"protected_docker_labels": "keep"}',
        ):
            _write_policy(fake_home, raw_text=bad_raw)
            assert run({"command": "docker rm c-1"}, session_id="sess-docker-1").returncode == 2

        # Post-inspect protected prefix on Name/RepoTags and key-only protected label
        _write_policy(fake_home, prefixes=["prod-"], labels=["keep"])
        set_state(
            {
                "containers": {
                    "aaaa1111": {
                        "Id": "aaaa11112222",
                        "Name": "/prod-worker",
                        "Config": {
                            "Image": "scratch-img",
                            "Labels": {"dev-guard.session": "sess-docker-1"},
                        },
                        "Mounts": [],
                    },
                    "bbbb2222": {
                        "Id": "bbbb22223333",
                        "Name": "/scratch-worker",
                        "Config": {
                            "Image": "scratch-img",
                            "Labels": {"dev-guard.session": "sess-docker-1", "keep": "anything"},
                        },
                        "Mounts": [],
                    },
                },
                "images": {
                    "img-safe": {
                        "Id": "sha256:cccc3333",
                        "RepoTags": ["prod-app:1"],
                        "RepoDigests": [],
                        "Config": {"Labels": {"dev-guard.session": "sess-docker-1"}},
                    }
                },
            }
        )
        assert run({"command": "docker rm aaaa1111"}, session_id="sess-docker-1").returncode == 2
        assert run({"command": "docker rm bbbb2222"}, session_id="sess-docker-1").returncode == 2
        assert run({"command": "docker rmi img-safe"}, session_id="sess-docker-1").returncode == 2

    def test_create_edge_cases_session_id_builder_global_flags_and_benign_label(
        self, docker_hook_env
    ):
        fake_home, _set_state, run = docker_hook_env
        # Missing session_id on create -> passes through without splicing; on delete -> blocks
        res_no_sid = run({"command": "docker run alpine echo hi"}, session_id="")
        assert res_no_sid.returncode == 0
        assert "updatedInput" not in res_no_sid.stdout
        _write_policy(fake_home)
        assert run({"command": "docker rm c-owned"}, session_id="").returncode == 2

        # Safe global flag (-l debug), --builder, and benign --label app=demo
        for cmd, expected_frag in (
            ("docker -l debug run alpine echo hi", "run --label dev-guard.session=sess-docker-1"),
            (
                "docker buildx --builder myb build .",
                "build --label dev-guard.session=sess-docker-1 .",
            ),
            (
                "docker run --label app=demo alpine echo hi",
                "run --label dev-guard.session=sess-docker-1 --label app=demo",
            ),
        ):
            res = run({"command": cmd}, session_id="sess-docker-1")
            assert res.returncode == 0, res.stderr
            updated = json.loads(res.stdout)["hookSpecificOutput"]["updatedInput"]["command"]
            assert expected_frag in updated
