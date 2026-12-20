from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import urlparse


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_https_url(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlparse(value.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    return parsed.username is None and parsed.password is None and "@" not in parsed.netloc


def _is_str_list(value: Any) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _placeholder_count(cmd: list[str], token: str) -> int:
    return sum(arg.count(token) for arg in cmd)


def load(path: str | Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: profile must be a JSON object")
    return data


def check(profile: Any, path: str | Path | None = None) -> list[str]:
    problems: list[str] = []
    if not isinstance(profile, dict):
        return ["profile must be a JSON object"]

    # operator
    operator = profile.get("operator")
    if not isinstance(operator, dict):
        problems.append("operator must be an object")
    else:
        for field in ("github_login", "display_name"):
            val = operator.get(field)
            if not isinstance(val, str) or not val.strip():
                problems.append(f"operator.{field} must be a non-empty string")

    # repos (checked before t3.projects so we can cross-check keys)
    repos = profile.get("repos")
    repo_keys: set[str] = set()
    repo_forks: set[str] = set()
    if not isinstance(repos, dict):
        problems.append("repos must be an object")
    else:
        for repo_name, repo_cfg in repos.items():
            if not isinstance(repo_name, str) or not repo_name:
                problems.append("repos keys must be non-empty strings")
                continue
            repo_keys.add(repo_name)
            if not isinstance(repo_cfg, dict):
                problems.append(f"repos.{repo_name} must be an object")
                continue
            repo_path = repo_cfg.get("path")
            if not isinstance(repo_path, str) or not os.path.isabs(repo_path):
                problems.append(f"repos.{repo_name}.path must be an absolute path")
            fork = repo_cfg.get("fork")
            if not isinstance(fork, str):
                problems.append(f"repos.{repo_name}.fork must be a string")
            elif fork.strip():
                repo_forks.add(fork.strip())

    # t3
    t3 = profile.get("t3")
    if not isinstance(t3, dict):
        problems.append("t3 must be an object")
    else:
        if not _is_https_url(t3.get("base_url")):
            problems.append("t3.base_url must be an https URL with a host")
        for field in ("environment_id", "feature_project_id"):
            if not isinstance(t3.get(field), str):
                problems.append(f"t3.{field} must be a string")
        projects = t3.get("projects")
        if not isinstance(projects, dict):
            problems.append("t3.projects must be an object")
        else:
            for proj_repo, proj_cfg in projects.items():
                if not isinstance(proj_repo, str) or not proj_repo:
                    problems.append("t3.projects keys must be non-empty strings")
                    continue
                if isinstance(repos, dict) and proj_repo not in repo_keys:
                    problems.append(f"t3.projects.{proj_repo} must exist in repos")
                if not isinstance(proj_cfg, dict):
                    problems.append(f"t3.projects.{proj_repo} must be an object")
                    continue
                for field in ("project_id", "workspace", "base_ref"):
                    if not isinstance(proj_cfg.get(field), str):
                        problems.append(f"t3.projects.{proj_repo}.{field} must be a string")

    # review_bot
    review_bot = profile.get("review_bot")
    if not isinstance(review_bot, dict):
        problems.append("review_bot must be an object")
    else:
        for field in ("login", "resume", "review", "approve", "paused_marker"):
            if not isinstance(review_bot.get(field), str):
                problems.append(f"review_bot.{field} must be a string")

    # ci
    ci = profile.get("ci")
    if not isinstance(ci, dict):
        problems.append("ci must be an object")
    else:
        if not _is_str_list(ci.get("ignore_checks")):
            problems.append("ci.ignore_checks must be a list of strings")

    # jira
    jira = profile.get("jira")
    if not isinstance(jira, dict):
        problems.append("jira must be an object")
    else:
        if not _is_https_url(jira.get("base_url")):
            problems.append("jira.base_url must be an https URL with a host")
        for field in ("project", "done_resolution"):
            if not isinstance(jira.get(field), str):
                problems.append(f"jira.{field} must be a string")
        access = jira.get("access")
        if access not in ("rw", "ro", "none"):
            problems.append("jira.access must be one of: rw, ro, none")
        statuses = jira.get("statuses")
        if not isinstance(statuses, dict):
            problems.append("jira.statuses must be an object")
        else:
            for key in ("in_progress", "done"):
                val = statuses.get(key)
                if not isinstance(val, str) or not val.strip():
                    problems.append(f"jira.statuses.{key} must be a non-empty string")
        create_defaults = jira.get("create_defaults")
        if not isinstance(create_defaults, dict):
            problems.append("jira.create_defaults must be an object")
        elif not isinstance(create_defaults.get("component"), str):
            problems.append("jira.create_defaults.component must be a string")

    # slack
    slack = profile.get("slack")
    if not isinstance(slack, dict):
        problems.append("slack must be an object")
    else:
        if not _is_https_url(slack.get("archive_base")):
            problems.append("slack.archive_base must be an https URL with a host")
        dm_cmd = slack.get("dm_command")
        if not _is_str_list(dm_cmd) or not dm_cmd or _placeholder_count(dm_cmd, "{file}") != 1:
            problems.append(
                "slack.dm_command must be a non-empty list of strings containing {file} once"
            )
        search_cmd = slack.get("search_command")
        if search_cmd is not None and (
            not _is_str_list(search_cmd)
            or not search_cmd
            or _placeholder_count(search_cmd, "{since}") != 1
        ):
            problems.append(
                "slack.search_command must be null or a non-empty list of strings "
                "containing {since} once"
            )
        read_cmd = slack.get("read_command")
        if read_cmd is not None and (
            not _is_str_list(read_cmd)
            or not read_cmd
            or _placeholder_count(read_cmd, "{channel}") != 1
            or _placeholder_count(read_cmd, "{ts}") != 1
        ):
            problems.append(
                "slack.read_command must be null or a non-empty list of strings "
                "containing {channel} and {ts} once each"
            )

    # models
    models = profile.get("models")
    if not isinstance(models, dict):
        problems.append("models must be an object")
    else:
        for role in ("orchestrator", "worker", "tracker", "pulse", "e2e"):
            if not isinstance(models.get(role), dict):
                problems.append(f"models.{role} must be an object")

    # pulse
    pulse = profile.get("pulse")
    if not isinstance(pulse, dict):
        problems.append("pulse must be an object")
    else:
        every_minutes = pulse.get("every_minutes")
        if not _is_int(every_minutes) or not (1 <= every_minutes <= 1440):
            problems.append("pulse.every_minutes must be an integer from 1 to 1440")
        if not isinstance(pulse.get("digest_time"), str):
            problems.append("pulse.digest_time must be a string")
        weekdays = pulse.get("digest_weekdays")
        if not isinstance(weekdays, list) or not all(_is_int(d) for d in weekdays):
            problems.append("pulse.digest_weekdays must be a list of integers")
        watch_timeout = pulse.get("watch_timeout_minutes")
        if not _is_int(watch_timeout):
            problems.append("pulse.watch_timeout_minutes must be an integer")

    # private_denylist_path
    if "private_denylist_path" not in profile:
        problems.append("private_denylist_path must be present (null or path string)")
    else:
        denylist_path = profile.get("private_denylist_path")
        if denylist_path is not None:
            if not isinstance(denylist_path, str) or not denylist_path:
                problems.append("private_denylist_path must be null or a non-empty string")
            else:
                try:
                    if not os.path.isfile(denylist_path):
                        problems.append(
                            f"private_denylist_path does not name an existing regular file: "
                            f"{denylist_path}"
                        )
                    else:
                        with open(denylist_path, encoding="utf-8") as fh:
                            fh.read(1)
                except (OSError, UnicodeDecodeError):
                    problems.append(f"private_denylist_path is not readable: {denylist_path}")

    # File permissions and product-repo containment check
    if path is not None:
        abs_path = os.path.abspath(os.fspath(path))
        if os.name == "posix":
            try:
                st = os.stat(abs_path)
            except OSError as exc:
                problems.append(f"cannot stat profile file {abs_path}: {exc}")
            else:
                if st.st_mode & 0o077 != 0:
                    problems.append("profile.json must have mode 0600")

        parent_dir = os.path.dirname(abs_path)
        try:
            proc = subprocess.run(
                ["git", "-C", parent_dir, "remote", "-v"],
                capture_output=True,
                text=True,
                check=False,
                shell=False,
            )
        except OSError:
            proc = None
        if proc is not None and proc.returncode == 0:
            remotes_text = proc.stdout
            needles = repo_keys | repo_forks
            if any(needle in remotes_text for needle in needles):
                problems.append("profile must not live inside a product repository")

    return problems
