from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_ROOT = REPO_ROOT / "feature-delivery"
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
FEATCTL_SCRIPT = SCRIPTS_DIR / "featctl.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def synthetic_profile() -> dict[str, object]:
    return {
        "operator": {"github_login": "operator", "display_name": "Operator Example"},
        "t3": {
            "base_url": "https://t3.example.com",
            "environment_id": "env-demo",
            "feature_project_id": "proj-feature",
            "projects": {
                "example-org/example-repo": {
                    "project_id": "proj-repo",
                    "workspace": "worktree",
                    "base_ref": "upstream/main",
                }
            },
        },
        "repos": {
            "example-org/example-repo": {
                "path": "/abs/path/example-repo",
                "fork": "operator/example-repo",
            }
        },
        "review_bot": {
            "login": "review-bot",
            "resume": "@review-bot resume",
            "review": "@review-bot review",
            "approve": "@review-bot approve",
            "paused_marker": "paused",
        },
        "ci": {"ignore_checks": []},
        "jira": {
            "base_url": "https://jira.example.com",
            "project": "DEMO",
            "statuses": {"in_progress": "In Progress", "done": "Closed"},
            "done_resolution": "",
            "create_defaults": {"component": ""},
            "access": "rw",
        },
        "slack": {
            "dm_command": ["slackdm", "--file", "{file}"],
            "search_command": ["slacksearch", "--since", "{since}"],
            "read_command": ["slackread", "{channel}", "{ts}"],
            "archive_base": "https://example.slack.com/archives",
        },
        "models": {
            "orchestrator": {},
            "worker": {},
            "tracker": {},
            "pulse": {},
            "e2e": {},
        },
        "pulse": {
            "every_minutes": 20,
            "digest_time": "09:00",
            "digest_weekdays": [1, 2, 3, 4, 5],
            "watch_timeout_minutes": 60,
        },
        "private_denylist_path": None,
    }


def run_cli_subprocess(
    feature_dir: Path,
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(FEATCTL_SCRIPT), "--feature-dir", str(feature_dir), *args],
        capture_output=True,
        text=True,
        check=False,
        env=merged_env,
    )


_FAKE_TOOL_TEMPLATE = """#!{python}
from __future__ import annotations

import fcntl
import json
import os
import sys
from pathlib import Path

TOOL = {tool!r}
DATA_DIR = Path({data_dir!r})


def main() -> int:
    argv = sys.argv[1:]
    entry: dict[str, object] = {{"tool": TOOL, "argv": argv}}

    probe_lock = os.environ.get("FAKE_PROBE_LOCK", "").strip()
    if probe_lock:
        fd = os.open(probe_lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                entry["lock_free"] = True
            except BlockingIOError:
                entry["lock_free"] = False
        finally:
            os.close(fd)

    calls_path = DATA_DIR / "calls.jsonl"
    with calls_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

    routes_path = DATA_DIR / "routes.json"
    routes = json.loads(routes_path.read_text(encoding="utf-8")) if routes_path.exists() else []
    joined = " ".join(argv)
    for route in routes:
        if route.get("tool") != TOOL:
            continue
        matches = route.get("match") or []
        if all(m in joined for m in matches):
            stdout_file = route.get("stdout_file")
            if stdout_file:
                sys.stdout.write(Path(stdout_file).read_text(encoding="utf-8"))
            elif route.get("stdout"):
                sys.stdout.write(str(route["stdout"]))
            stderr = route.get("stderr")
            if stderr:
                sys.stderr.write(str(stderr))
            return int(route.get("exit", 0))

    sys.stderr.write(f"unexpected call: {{TOOL}} {{joined}}\\n")
    return 97


if __name__ == "__main__":
    raise SystemExit(main())
"""


def write_fake_tools(bin_dir: Path, data_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    for tool_name in ("gh", "jira", "slacksearch", "slackread", "slackdm"):
        script_path = bin_dir / tool_name
        script_path.write_text(
            _FAKE_TOOL_TEMPLATE.format(
                python=sys.executable,
                tool=tool_name,
                data_dir=str(data_dir),
            ),
            encoding="utf-8",
        )
        os.chmod(script_path, 0o755)


class FakeTools:
    def __init__(self, bin_dir: Path, data_dir: Path, profile_path: Path | None = None) -> None:
        self.bin_dir = bin_dir
        self.data_dir = data_dir
        self.profile_path = profile_path
        self.routes_path = data_dir / "routes.json"
        self.calls_path = data_dir / "calls.jsonl"

    def _load_prof(self) -> dict[str, Any]:
        if self.profile_path and self.profile_path.exists():
            return json.loads(self.profile_path.read_text(encoding="utf-8"))
        return synthetic_profile()

    def set_routes(self, routes: list[dict[str, Any]]) -> None:
        self.routes_path.write_text(json.dumps(routes, indent=2), encoding="utf-8")

    def calls(self) -> list[dict[str, Any]]:
        if not self.calls_path.exists():
            return []
        lines = [
            ln for ln in self.calls_path.read_text(encoding="utf-8").splitlines() if ln.strip()
        ]
        return [json.loads(ln) for ln in lines]

    def writes(self, profile: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        from feature_delivery import collect

        prof = profile if profile is not None else self._load_prof()
        return [
            c
            for c in self.calls()
            if not collect.is_read_command(c["tool"], c["argv"], profile=prof)
        ]
