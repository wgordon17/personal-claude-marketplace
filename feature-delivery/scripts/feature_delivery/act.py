from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from feature_delivery import clock, collect, gates, model, render, store, textsafe

SUITE_RE = re.compile(r"^[a-z0-9-]+$")
_POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
_REPLIES_PATH_RE = re.compile(
    r"^repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pulls/([1-9][0-9]*)/comments/([1-9][0-9]*)/replies$"
)
_DECISION_HEADING_RE = re.compile(r"^### D-([0-9]+)\b", re.MULTILINE)
_PENDING_HEADING_RE = re.compile(r"^### (D-[0-9]+)\b([^\n]*)\[pending-review\]\s*$", re.MULTILINE)

VOICE_QUERY = """query($n: Int!) {
  viewer {
    issueComments(last: $n) {
      nodes {
        bodyText
        repository { isPrivate nameWithOwner }
      }
    }
  }
}"""


class NotAllowed(Exception):
    pass


class CheckFailed(Exception):
    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        super().__init__("\n".join(reasons))


class WriteFailed(Exception):
    pass


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _match_slack_dm(argv: list[str], profile: dict[str, Any] | None) -> bool:
    if profile is None:
        return False
    slack_cfg = profile.get("slack") or {}
    tmpl = slack_cfg.get("dm_command")
    if not isinstance(tmpl, list) or not tmpl or not all(isinstance(t, str) for t in tmpl):
        return False
    if len(argv) != len(tmpl):
        return False
    if argv[0] != tmpl[0]:
        return False
    for tmpl_arg, actual_arg in zip(tmpl[1:], argv[1:], strict=True):
        if "{file}" in tmpl_arg:
            pattern = "^" + re.escape(tmpl_arg).replace(re.escape("{file}"), r"(.+)") + "$"
            m = re.fullmatch(pattern, actual_arg)
            if not m:
                return False
            file_arg = m.group(1)
            if not os.path.isabs(file_arg) or file_arg.startswith("-"):
                return False
        elif actual_arg != tmpl_arg:
            return False
    return True


def _is_write_command(argv: list[str], profile: dict[str, Any] | None = None) -> bool:
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return False
    for arg in argv:
        if (
            "\x00" in arg
            or arg == "--debug"
            or arg.startswith("--debug=")
            or arg == "--hostname"
            or arg.startswith("--hostname=")
        ):
            return False

    tool = argv[0]
    rest = argv[1:]

    if tool == "gh":
        if (
            len(rest) == 7
            and rest[0] == "pr"
            and rest[1] == "comment"
            and bool(_POS_INT_RE.fullmatch(rest[2]))
            and rest[3] == "--repo"
            and textsafe.is_valid_repo(rest[4])
            and rest[5] == "--body"
        ):
            return True
        if len(rest) == 4 and rest[0] == "api" and rest[2] == "-f" and rest[3].startswith("body="):
            m = _REPLIES_PATH_RE.fullmatch(rest[1])
            return bool(m and textsafe.is_valid_repo(m.group(1)))
        return (
            len(rest) == 5
            and rest[0] == "pr"
            and rest[1] == "ready"
            and bool(_POS_INT_RE.fullmatch(rest[2]))
            and rest[3] == "--repo"
            and textsafe.is_valid_repo(rest[4])
        )

    if tool == "jira":
        if (
            len(rest) in (4, 6)
            and rest[0] == "issue"
            and rest[1] == "move"
            and model.is_valid_key(rest[2])
            and bool(rest[3])
            and not rest[3].startswith("-")
        ):
            if len(rest) == 4:
                return True
            return rest[4] == "-R" and bool(rest[5]) and not rest[5].startswith("-")
        return False

    return _match_slack_dm(argv, profile)


def _run_write(
    argv: list[str],
    timeout: int = 120,
    profile: dict[str, Any] | None = None,
) -> str:
    if not _is_write_command(argv, profile=profile):
        raise NotAllowed(f"refused write command: {argv[0] if argv else '<empty>'}")
    tool = os.path.basename(argv[0])
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            shell=False,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise collect.ToolMissing(f"{tool} not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise WriteFailed(f"{tool} timed out after {timeout}s") from exc

    if proc.returncode != 0:
        err = textsafe.strip_tokens((proc.stderr or proc.stdout).strip())
        raise WriteFailed(err or f"{tool} exited {proc.returncode}")
    return proc.stdout


def _verify_outbox_file(feature_dir: Path, path: str | Path) -> Path:
    fdir = Path(os.path.abspath(os.fspath(feature_dir)))
    outbox_dir = fdir / "outbox"
    try:
        outbox_st = os.lstat(outbox_dir)
    except OSError as exc:
        raise CheckFailed(["outbox directory is missing"]) from exc
    if stat.S_ISLNK(outbox_st.st_mode) or not stat.S_ISDIR(outbox_st.st_mode):
        raise CheckFailed(["outbox directory is invalid"])

    resolved_outbox = outbox_dir.resolve()
    raw_path = Path(os.path.abspath(os.fspath(path)))
    resolved_file = raw_path.resolve()

    if not resolved_file.is_relative_to(resolved_outbox) or resolved_file == resolved_outbox:
        raise CheckFailed(["file must be inside outbox/"])

    if raw_path.is_relative_to(outbox_dir) and raw_path != outbox_dir:
        base = outbox_dir
    elif raw_path.is_relative_to(resolved_outbox) and raw_path != resolved_outbox:
        base = resolved_outbox
    else:
        raise CheckFailed(["file must be inside outbox/"])

    cur = base
    for part in raw_path.relative_to(base).parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError as exc:
            raise CheckFailed(["outbox file does not exist"]) from exc
        if stat.S_ISLNK(st.st_mode):
            raise CheckFailed(["symbolic links are not allowed inside outbox/"])

    try:
        fd = os.open(raw_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise CheckFailed(["outbox file cannot be opened safely"]) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise CheckFailed(["outbox path must be a regular file"])
    finally:
        os.close(fd)

    return raw_path


def _read_outbox_text(feature_dir: Path, path: str | Path) -> tuple[Path, str]:
    verified = _verify_outbox_file(feature_dir, path)
    try:
        fd = os.open(verified, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise CheckFailed(["outbox file cannot be opened safely"]) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise CheckFailed(["outbox path must be a regular file"])
    except Exception:
        os.close(fd)
        raise
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            return verified, fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise CheckFailed(["outbox file is unreadable"]) from exc


def _atomic_write_text(path: Path, content: str) -> None:
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.name}.tmp.",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        raise


def _own_pr(repo: str, number: int, profile: dict[str, Any]) -> dict[str, Any]:
    reasons: list[str] = []
    if not textsafe.is_valid_repo(repo) or repo not in (profile.get("repos") or {}):
        reasons.append(f"repo {repo} is not in profile")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        reasons.append(f"invalid PR number: {number}")
    op_login = str(((profile.get("operator") or {}).get("github_login")) or "").strip()
    if not op_login:
        reasons.append("operator.github_login is empty in profile")
    if reasons:
        raise CheckFailed(reasons)

    raw = collect._run_read(["gh", "api", f"repos/{repo}/pulls/{number}"])
    try:
        pr_data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise collect.ReadFailed(f"invalid JSON from gh api PR read: {exc}") from exc
    if not isinstance(pr_data, dict):
        raise collect.ReadFailed("gh api PR read did not return an object")

    author_login = (pr_data.get("user") or {}).get("login")
    if not textsafe.same_login(author_login, op_login):
        raise CheckFailed([f"PR {repo}#{number} author is not the operator"])
    return pr_data


def _body_ok(body: str, profile: dict[str, Any]) -> None:
    findings = textsafe.outbound_check(body, profile)
    if findings:
        raise CheckFailed(findings)


def check_outbound(feature_dir: Path, file_path: str | Path, profile: dict[str, Any]) -> list[str]:
    _, text = _read_outbox_text(feature_dir, file_path)
    return textsafe.outbound_check(text, profile)


def pr_comment(
    store_obj: store.Store,
    profile: dict[str, Any],
    repo: str,
    number: int,
    kind: str,
    suite: str | None = None,
    reply_kind: str | None = None,
    in_reply_to: str | None = None,
    body_file: str | None = None,
    dry_run: bool = False,
) -> int:
    if kind == "test" and suite is not None and not SUITE_RE.fullmatch(suite):
        raise model.Invalid(f"invalid --suite: {suite!r}")

    pr_data = _own_pr(repo, number, profile)
    head = str(((pr_data.get("head") or {}).get("sha")) or "")
    cursor_key = ""

    if kind == "test":
        body = f"/test {suite}" if suite else "/test"
        _body_ok(body, profile)
        cursor_key = f"test:{repo}#{number}:{suite or 'all'}"
        state = store_obj.read()
        if head and (state.get("cursors") or {}).get(cursor_key) == head:
            print("already posted on this head")
            return 0
        argv = ["gh", "pr", "comment", str(number), "--repo", repo, "--body", body]

    elif kind in ("bot-resume", "bot-review"):
        field = "resume" if kind == "bot-resume" else "review"
        body = str(((profile.get("review_bot") or {}).get(field)) or "")
        if not body.strip():
            raise CheckFailed([f"review_bot.{field} is empty in profile"])
        _body_ok(body, profile)
        argv = ["gh", "pr", "comment", str(number), "--repo", repo, "--body", body]

    elif kind == "bot-approve":
        body = str(((profile.get("review_bot") or {}).get("approve")) or "")
        if not body.strip():
            raise CheckFailed(["review_bot.approve is empty in profile"])
        _body_ok(body, profile)
        raw_pr = collect.read_pr(repo, number)
        obs = collect.derive(raw_pr, profile)
        reasons: list[str] = []
        if not obs.get("head") or obs.get("bot_head") != obs.get("head"):
            reasons.append("review bot has not reviewed the current head")
        if int(obs.get("bot_open_threads", 0)) > 0:
            reasons.append(f"review bot has {obs['bot_open_threads']} open threads")
        if reasons:
            raise CheckFailed(reasons)
        argv = ["gh", "pr", "comment", str(number), "--repo", repo, "--body", body]

    elif kind == "bot-reply":
        if reply_kind not in ("review-comment", "issue-comment"):
            raise CheckFailed(["--reply-kind must be review-comment or issue-comment"])
        if not in_reply_to or not _POS_INT_RE.fullmatch(in_reply_to):
            raise CheckFailed(["--in-reply-to must be a positive integer"])
        if not body_file:
            raise CheckFailed(["--body-file is required for bot-reply"])

        _, body = _read_outbox_text(store_obj.feature_dir, body_file)
        if not body.strip():
            raise CheckFailed(["reply body is empty"])
        if len(body) > 4000:
            raise CheckFailed(["reply body exceeds 4000 characters"])
        for line in body.splitlines():
            ls = line.lstrip()
            if ls.startswith("/") or ls.startswith("@"):
                raise CheckFailed(["reply body has a line starting with / or @"])
        if re.search(r"@[A-Za-z0-9]", body):
            raise CheckFailed(["reply body contains an @mention"])
        _body_ok(body, profile)

        endpoint = (
            f"repos/{repo}/pulls/comments/{in_reply_to}"
            if reply_kind == "review-comment"
            else f"repos/{repo}/issues/comments/{in_reply_to}"
        )
        raw_comment = collect._run_read(["gh", "api", endpoint])
        try:
            comment_data = json.loads(raw_comment)
        except json.JSONDecodeError as exc:
            raise collect.ReadFailed(f"invalid JSON from gh api comment read: {exc}") from exc
        if not isinstance(comment_data, dict):
            raise collect.ReadFailed("gh api comment read did not return an object")

        if reply_kind == "review-comment":
            pr_url = str(comment_data.get("pull_request_url") or "")
            if not pr_url.endswith(f"/repos/{repo}/pulls/{number}"):
                raise CheckFailed(["target comment does not belong to this PR"])
            if comment_data.get("in_reply_to_id") is not None:
                raise CheckFailed(["target review comment is not a root comment"])
        else:
            issue_url = str(comment_data.get("issue_url") or "")
            if not issue_url.endswith(f"/repos/{repo}/issues/{number}"):
                raise CheckFailed(["target comment does not belong to this PR"])

        user = comment_data.get("user") or {}
        bot_login = str(((profile.get("review_bot") or {}).get("login")) or "").strip()
        if user.get("type") != "Bot" or not textsafe.same_login(user.get("login"), bot_login):
            raise CheckFailed(["target comment author is not the review bot"])

        if reply_kind == "review-comment":
            argv = [
                "gh",
                "api",
                f"repos/{repo}/pulls/{number}/comments/{in_reply_to}/replies",
                "-f",
                f"body={body}",
            ]
        else:
            argv = [
                "gh",
                "pr",
                "comment",
                str(number),
                "--repo",
                repo,
                "--body",
                f"@{bot_login} {body}",
            ]
    else:
        raise model.Invalid(f"unsupported pr-comment kind: {kind!r}")

    if dry_run:
        print(f"would run: {json.dumps(argv)}")
        return 0

    _run_write(argv, profile=profile)
    if kind == "test" and head:
        store_obj.mutate(lambda s: s["cursors"].__setitem__(cursor_key, head))
    return 0


def pr_ready(
    store_obj: store.Store,
    profile: dict[str, Any],
    story_key: str,
    number: int,
    dry_run: bool = False,
) -> int:
    state = store_obj.read()
    errs = model.validate(state)
    if errs:
        raise model.Invalid("\n".join(errs))

    story, _ = gates._find_story_and_pr(state, story_key, number)
    repo = str(story["repo"])

    _own_pr(repo, number, profile)

    if not dry_run:
        _, failures = collect.run(
            store_obj,
            profile,
            pr_filter=f"{repo}#{number}",
            dry_run=False,
        )
        if failures:
            raise collect.ReadFailed("\n".join(failures))
        state = store_obj.read()

    reasons = gates.gate_ready(state, story_key, number)
    if reasons:
        raise CheckFailed(reasons)

    argv = ["gh", "pr", "ready", str(number), "--repo", repo]
    if dry_run:
        print(f"would run: {json.dumps(argv)}")
        return 0

    _run_write(argv, profile=profile)
    return 0


def jira_move(
    store_obj: store.Store,
    profile: dict[str, Any],
    key: str,
    to: str,
    dry_run: bool = False,
) -> int:
    if not model.is_valid_key(key):
        raise model.Invalid(f"invalid Jira key: {key!r}")

    jira_cfg = profile.get("jira") or {}
    access = str(jira_cfg.get("access") or "none")
    if access != "rw":
        raise CheckFailed([f"jira access is {access}; raise a need for the operator instead"])

    state = store_obj.read()
    errs = model.validate(state)
    if errs:
        raise model.Invalid("\n".join(errs))

    feature_key = str((state.get("feature") or {}).get("key") or "")
    epic_keys = {str(e.get("key") or "") for e in state.get("epics", [])}
    story_keys = {str(s.get("key") or "") for s in state.get("stories", [])}

    if key != feature_key and key not in epic_keys and key not in story_keys:
        raise CheckFailed([f"{key} is not in the feature tree"])
    if to == "done" and key not in story_keys:
        raise CheckFailed(["--to done is allowed for story keys only"])

    statuses = jira_cfg.get("statuses") or {}
    status_name = str(statuses.get(to) or "").strip()
    if not status_name:
        raise CheckFailed([f"jira.statuses.{to} is not configured"])

    op_display = str(((profile.get("operator") or {}).get("display_name")) or "").strip()
    if not op_display:
        raise CheckFailed(["operator.display_name is empty in profile"])

    info = collect.read_issue(key)
    assignee = str(info.get("assignee") or "").strip()
    if not assignee:
        raise CheckFailed([f"{key} is unassigned"])
    if assignee != op_display:
        raise CheckFailed([f"{key} is assigned to {assignee}, not {op_display}"])

    argv = ["jira", "issue", "move", key, status_name]
    done_res = str(jira_cfg.get("done_resolution") or "").strip()
    if to == "done" and done_res:
        argv.extend(["-R", done_res])

    if dry_run:
        print(f"would run: {json.dumps(argv)}")
        return 0

    _run_write(argv, profile=profile)
    return 0


def _build_slack_dm_argv(profile: dict[str, Any], file_path: Path) -> list[str]:
    dm_tmpl = (profile.get("slack") or {}).get("dm_command")
    if not isinstance(dm_tmpl, list) or not dm_tmpl or not all(isinstance(t, str) for t in dm_tmpl):
        raise CheckFailed(["slack.dm_command is not configured"])
    return [arg.replace("{file}", str(file_path)) for arg in dm_tmpl]


def slack_dm(
    store_obj: store.Store,
    profile: dict[str, Any],
    file_path: str | Path,
    dry_run: bool = False,
) -> int:
    verified = _verify_outbox_file(store_obj.feature_dir, file_path)
    argv = _build_slack_dm_argv(profile, verified)
    if dry_run:
        print(f"would run: {json.dumps(argv)}")
        return 0
    _run_write(argv, profile=profile)
    return 0


def slack_dm_needs(
    store_obj: store.Store,
    profile: dict[str, Any],
    dry_run: bool = False,
) -> int:
    state = store_obj.read()
    errs = model.validate(state)
    if errs:
        raise model.Invalid("\n".join(errs))

    now_str = clock.now()
    now_dt = _parse_iso(now_str)

    def _select_due(s: dict[str, Any]) -> list[str]:
        age_min = int((s.get("settings") or {}).get("need_age_dm_minutes", 120))
        due: list[str] = []
        for need in s.get("needs", []):
            if need.get("resolved_at") is not None:
                continue
            if need.get("dm_at") is not None:
                continue
            since_dt = _parse_iso(str(need.get("since") or ""))
            if (
                now_dt is not None
                and since_dt is not None
                and (now_dt - since_dt >= timedelta(minutes=age_min))
            ):
                due.append(str(need["id"]))
        return due

    selected_ids = _select_due(state)
    if not selected_ids:
        print("nothing to send")
        return 0

    now_dt_eff = now_dt or datetime.now(UTC)
    ts_slug = now_dt_eff.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    outbox = store_obj.feature_dir / "outbox"
    out_path = outbox / f"needs-{ts_slug}-{os.getpid()}-{secrets.token_hex(4)}.txt"
    argv = _build_slack_dm_argv(profile, out_path)

    if dry_run:
        print(f"would run: {json.dumps(argv)}")
        return 0

    reserved_ids: list[str] = []
    rendered_text: list[str] = []

    def _reserve(s: dict[str, Any]) -> None:
        due = _select_due(s)
        if not due:
            return
        due_set = set(due)
        rendered_text.append(render.slack(s, profile, "needs", now_str))
        for need in s.get("needs", []):
            if need.get("id") in due_set and need.get("dm_at") is None:
                need["dm_at"] = now_str
        reserved_ids.extend(due)

    store_obj.mutate(_reserve)
    if not reserved_ids:
        print("nothing to send")
        return 0

    outbox.mkdir(exist_ok=True)
    os.chmod(outbox, 0o700)
    _atomic_write_text(out_path, rendered_text[0] + "\n")
    try:
        _run_write(argv, profile=profile)
    except BaseException:
        reserved_set = set(reserved_ids)

        def _rollback(s: dict[str, Any]) -> None:
            for need in s.get("needs", []):
                if need.get("id") in reserved_set and need.get("dm_at") == now_str:
                    need["dm_at"] = None

        store_obj.mutate(_rollback)
        raise

    return 0


def _cleanup_stale_decision_temps(feature_dir: Path) -> None:
    for entry in feature_dir.glob("decisions.md.tmp.*"):
        with contextlib.suppress(OSError):
            entry.unlink()


def decide_add(
    store_obj: store.Store,
    question_class: str,
    question: str,
    answer: str,
    story: str | None = None,
) -> int:
    if question_class != "impl":
        raise CheckFailed(
            ["only implementation-level questions may be decided here; ask the operator"]
        )

    dec_path = store_obj.feature_dir / "decisions.md"
    if not dec_path.exists():
        raise model.Invalid("create decisions.md from the template first")

    if story:
        state = store_obj.read()
        model._find_story(state, story)

    q_clean = (
        textsafe.clean(question, 1000).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    )
    a_clean = (
        textsafe.clean(answer, 1000).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    )
    story_val = story if story else "-"
    ts = clock.now()

    with store_obj.lock():
        _cleanup_stale_decision_temps(store_obj.feature_dir)
        content = dec_path.read_text(encoding="utf-8")
        max_num = 0
        for m in _DECISION_HEADING_RE.finditer(content):
            max_num = max(max_num, int(m.group(1)))
        next_id = f"D-{max_num + 1}"
        entry = (
            f"### {next_id} ({ts}) [pending-review]\n"
            f"- Class: impl\n"
            f"- Story: {story_val}\n"
            f"- Question: {q_clean}\n"
            f"- Answer: {a_clean}\n"
        )
        sep = (
            ""
            if (not content or content.endswith("\n\n"))
            else ("\n" if content.endswith("\n") else "\n\n")
        )
        _atomic_write_text(dec_path, content + sep + entry)

    print(next_id)
    print(f"[orchestrator decision {next_id}; not the operator] {a_clean}")
    return 0


def decide_list(store_obj: store.Store, pending: bool = False) -> int:
    dec_path = store_obj.feature_dir / "decisions.md"
    if not dec_path.exists():
        raise model.Invalid("create decisions.md from the template first")
    content = dec_path.read_text(encoding="utf-8")
    if pending:
        for m in _PENDING_HEADING_RE.finditer(content):
            print(m.group(1))
    else:
        for m in _DECISION_HEADING_RE.finditer(content):
            print(f"D-{m.group(1)}")
    return 0


def decide_ack(store_obj: store.Store, ids: list[str]) -> int:
    if not ids:
        raise model.Invalid("at least one decision id is required")
    dec_path = store_obj.feature_dir / "decisions.md"
    if not dec_path.exists():
        raise model.Invalid("create decisions.md from the template first")

    utc_date = clock.now()[:10]
    with store_obj.lock():
        _cleanup_stale_decision_temps(store_obj.feature_dir)
        content = dec_path.read_text(encoding="utf-8")
        new_content = content
        for dec_id in ids:
            pat = re.compile(
                rf"^(### {re.escape(dec_id)}\b[^\n]*)\[pending-review\]\s*$",
                re.MULTILINE,
            )
            if not pat.search(new_content):
                raise model.Invalid(f"decision {dec_id} is missing or already acknowledged")
            new_content = pat.sub(rf"\1[acknowledged {utc_date}]", new_content, count=1)
        _atomic_write_text(dec_path, new_content)
    return 0


def voice_collect(
    home_dir: Path,
    profile: dict[str, Any] | None,
    limit: int = 30,
) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise model.Invalid("--limit must be a positive integer")

    out = collect._run_read(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={VOICE_QUERY}",
            "-F",
            f"n={limit}",
        ]
    )
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise collect.ReadFailed(f"invalid JSON from gh voice query: {exc}") from exc
    if not isinstance(data, dict):
        raise collect.ReadFailed("gh voice query did not return a JSON object")

    data_obj = data.get("data")
    if data_obj is None:
        data_obj = {}
    if not isinstance(data_obj, dict):
        raise collect.ReadFailed("gh voice query data must be an object")
    viewer_obj = data_obj.get("viewer")
    if viewer_obj is None:
        viewer_obj = {}
    if not isinstance(viewer_obj, dict):
        raise collect.ReadFailed("gh voice query viewer must be an object")
    ic_obj = viewer_obj.get("issueComments")
    if ic_obj is None:
        ic_obj = {}
    if not isinstance(ic_obj, dict):
        raise collect.ReadFailed("gh voice query issueComments must be an object")
    nodes = ic_obj.get("nodes")
    if nodes is None:
        nodes = []
    elif not isinstance(nodes, list):
        raise collect.ReadFailed("gh voice query nodes must be a list")

    samples: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        repo = node.get("repository")
        if not isinstance(repo, dict) or repo.get("isPrivate") is not False:
            continue
        raw_body = str(node.get("bodyText") or "")
        unquoted_lines = [ln for ln in raw_body.splitlines() if not re.match(r"^\s*>", ln)]
        stripped = "\n".join(unquoted_lines).strip()
        if len(stripped) < 40:
            continue
        tok_cleaned = textsafe.strip_tokens(stripped)
        if textsafe.outbound_check(tok_cleaned, profile):
            continue
        cut = textsafe.clean(tok_cleaned, 500)
        quoted = "\n".join(f"> {ln}" for ln in cut.splitlines())
        samples.append(quoted)

    wrapped = textsafe.wrap_untrusted("voice-samples", "local", "\n\n".join(samples))
    doc = (
        "# Voice samples\n\n"
        "These are the operator's own writing, used only as a tone sample.\n\n"
        f"{wrapped}\n"
    )
    home_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(home_dir / "voice-samples.md", doc)
    return 0
