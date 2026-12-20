from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from feature_delivery import clock, model

_EVENT_ID_RE = re.compile(r"^E-([0-9]+)$")


class Corrupt(Exception):
    pass


class Busy(Exception):
    pass


def atomic_write_text(path: Path, content: str) -> None:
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


class Store:
    def __init__(self, feature_dir: str | Path) -> None:
        self.feature_dir = Path(os.path.abspath(os.fspath(feature_dir)))
        self.state_path = self.feature_dir / "state.json"
        self.lock_path = self.feature_dir / "state.json.lock"
        self.events_path = self.feature_dir / "events.jsonl"

    def read(self) -> dict[str, Any]:
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise Corrupt(f"{self.state_path}: cannot read state file: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise Corrupt(f"{self.state_path}: invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise Corrupt(f"{self.state_path}: state must be a JSON object")
        return data

    def read_validated(self) -> dict[str, Any]:
        state = self.read()
        errors = model.validate(state)
        if errors:
            raise model.Invalid("\n".join(errors))
        return state

    @contextmanager
    def lock(self) -> Iterator[None]:
        timeout_raw = os.environ.get("FEATCTL_LOCK_TIMEOUT", "10")
        try:
            timeout = max(0.0, float(timeout_raw))
        except ValueError:
            timeout = 10.0

        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + timeout
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise Busy(f"{self.lock_path}: lock busy") from None
                    time.sleep(min(0.1, remaining))
            yield
        finally:
            if acquired:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _cleanup_stale_temps(self) -> None:
        for entry in self.feature_dir.glob("state.json.tmp.*"):
            with contextlib.suppress(OSError):
                entry.unlink()

    def _atomic_write_state(self, state: dict[str, Any]) -> None:
        atomic_write_text(self.state_path, json.dumps(state, indent=2) + "\n")

    def create(self, state: dict[str, Any]) -> None:
        with self.lock():
            if self.state_path.exists():
                raise model.Invalid(f"{self.state_path} already exists")
            errors = model.validate(state)
            if errors:
                raise model.Invalid("\n".join(errors))
            self._atomic_write_state(state)

    def mutate(self, fn: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
        def _always_commit(state: dict[str, Any]) -> bool:
            fn(state)
            return True

        return self.mutate_if(_always_commit)

    def mutate_if(self, fn: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        with self.lock():
            self._cleanup_stale_temps()
            state = self.read_validated()
            should_commit = fn(state)
            if not should_commit:
                return state
            post_errors = model.validate(state)
            if post_errors:
                raise model.Invalid("\n".join(post_errors))
            state["rev"] += 1
            state["meta"]["updated_at"] = clock.now()
            self._atomic_write_state(state)
            return state

    def _last_event_num(self) -> int:
        if not self.events_path.exists():
            return 0
        with open(self.events_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size == 0:
                return 0
            chunk_size = 4096
            pos = size
            buf = b""
            while pos > 0:
                read_size = min(chunk_size, pos)
                pos -= read_size
                fh.seek(pos, os.SEEK_SET)
                buf = fh.read(read_size) + buf
                lines = buf.splitlines()
                start_idx = 1 if pos > 0 else 0
                for raw_line in reversed(lines[start_idx:]):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise Corrupt(f"{self.events_path}: invalid JSON line: {exc}") from exc
                    if not isinstance(obj, dict):
                        raise Corrupt(f"{self.events_path}: event line must be a JSON object")
                    m = _EVENT_ID_RE.fullmatch(str(obj.get("id", "")))
                    return int(m.group(1)) if m else 0
                buf = lines[0] if pos > 0 and lines else b""
        return 0

    def append_events(self, events: list[dict[str, Any]]) -> list[str]:
        if not events:
            return []
        last_num = self._last_event_num()

        ids: list[str] = []
        lines: list[str] = []
        for ev in events:
            last_num += 1
            ev_id = f"E-{last_num}"
            record = dict(ev)
            record["id"] = ev_id
            ids.append(ev_id)
            lines.append(json.dumps(record) + "\n")

        payload = "".join(lines).encode("utf-8")
        fd = os.open(self.events_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        prior_size = os.fstat(fd).st_size
        try:
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to events.jsonl")
                written += n
            os.fsync(fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.ftruncate(fd, prior_size)
            raise
        finally:
            os.close(fd)
        return ids
