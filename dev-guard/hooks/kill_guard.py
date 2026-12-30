"""Kill command review for tool-selection-guard.py.

`find_kills` reads a shell command, without running any of it, and lists every
kill/pkill/killall in it with the targets it can be sure of. `review` turns that into
decisions: nothing to say when all targets belong to this session, "ask" when a known
target doesn't, "block" when the command doesn't show what it would kill.

Imported only for commands that contain a kill word.
"""

import bisect
import ctypes
import functools
import itertools
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from shell_wrappers import (
    ALSO_WITH_G as _ALSO_WITH_G,
)
from shell_wrappers import (
    KEYWORDS as _KEYWORDS,
)
from shell_wrappers import (
    PARALLEL_VALUE_OPTIONS as _PARALLEL_VALUE_OPTIONS,
)
from shell_wrappers import (
    WATCH_VALUE_OPTIONS as _WATCH_VALUE_OPTIONS,
)
from shell_wrappers import (
    WRAPPERS as _WRAPPERS,
)
from shell_wrappers import (
    XARGS_VALUE_OPTIONS as _XARGS_VALUE_OPTIONS,
)

ASK_RULE = "kill-non-claude-process"
BLOCK_RULE = "kill-target-unclear"

SESSION_MARKER = b"CLAUDE_CODE_SESSION_ID="
# The second lookbehind is for a written-out newline, as in printf 'x\nkill 5'.
KILL_WORD_RE = re.compile(r"(?:(?<!\w)|(?<=\\n))(?:g?p|g)?kill(?:all)?(?!\w)")
_STRIP_QUOTES = str.maketrans("", "", "\"'\\")
_ESCAPED_WS = {"n": "\n", "r": "\r", "t": "\t"}


def _kill_probe(text: str) -> str:
    return (
        text.replace("\\\n", "")
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
        .replace("$'", "'")
        .replace('$"', '"')
        .translate(_STRIP_QUOTES)
    )


def has_kill_word(text: str) -> bool:
    """True if `text` contains a kill word, including quoted or backslash-escaped forms."""
    if "kill" in text and KILL_WORD_RE.search(text):
        return True
    if '"' not in text and "'" not in text and "\\" not in text:
        return False
    probe = _kill_probe(text)
    return "kill" in probe and KILL_WORD_RE.search(probe) is not None


def _kill_word_positions(text: str) -> list[int]:
    """Start offsets of kill words in `text`, including quoted or backslash-escaped forms."""
    positions = [m.start() for m in KILL_WORD_RE.finditer(text)] if "kill" in text else []
    if '"' not in text and "'" not in text and "\\" not in text:
        return positions
    if "kill" not in _kill_probe(text):
        return positions
    chars: list[str] = []
    offsets: list[int] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt in _ESCAPED_WS:
                chars.append(_ESCAPED_WS[nxt])
                offsets.append(i)
                i += 2
                continue
        if c == "$":
            j = i + 1
            while j + 1 < n and text[j] == "\\" and text[j + 1] == "\n":
                j += 2
            if j < n and text[j] in ("'", '"'):
                i = j
                continue
        if c not in ("'", '"', "\\"):
            chars.append(c)
            offsets.append(i)
        i += 1
    probe = "".join(chars)
    seen = set(positions)
    for m in KILL_WORD_RE.finditer(probe):
        pos = offsets[m.start()]
        if pos not in seen:
            seen.add(pos)
            positions.append(pos)
    return positions


_MAX_TARGETS = 50
_MAX_SEARCHES = 20
_PROCESS_TIMEOUT_SEC = 5

# Stand-ins inside word values. None of them can occur in a real command line.
_UNKNOWN = "\x00"  # text the command doesn't show
_OWN = "\x01"  # PID of this command's own shell or jobs: $$, $!, $(jobs -p)
_SPLIT = "\x02"  # word boundary from an unquoted expansion

# Limits on work per command; anything beyond them counts as unknown.
_MAX_VALUES = 1000
_MAX_VALUE_LEN = 4_000
_MAX_BUDGET = 200_000
_ROUNDS_TO_SETTLE = 12  # a variable that still changes after them counts as unknown
_MAX_ROUNDS = 25
_MAX_LISTS = 50
_MAX_DEPTH = 40


# ── Reading the command ──


@dataclass
class KillCall:
    """One kill/pkill/killall and what is known about its targets."""

    text: str
    pids: list[int] = field(default_factory=list)
    groups: list[int] = field(default_factory=list)
    searches: list[tuple[str, ...]] = field(default_factory=list)  # pgrep arguments
    filtered: bool = False  # selects by user, group, session, terminal or age alone
    everyone: bool = False  # kill -1
    unclear: bool = False
    advice: str = ""  # added to the message when unclear
    detached: bool = False  # may outlive the Bash call, in a background job


class _Part(NamedTuple):
    # "text", "var", "array" (all elements), "joined" (all as one word), "element" (any one),
    # "choice" (one of several texts), "default" (the variable or `tail`), "background",
    # "own" or "unknown"
    kind: str
    value: str = ""
    quoted: bool = False
    tail: str = ""  # `[1]` or `:t` after `$NAME`, which zsh reads as part of it, or a default


_EMPTY_QUOTES = _Part("text", "", quoted=True)


class _Word(NamedTuple):
    parts: tuple[_Part, ...]
    raw: str


@dataclass
class _Heredoc:
    delimiter: str = ""
    strip_tabs: bool = False
    literal: bool = False
    body: str | None = None


@dataclass
class _Command:
    start: int = -1
    words: list[_Word] = field(default_factory=list)
    assigns: list[_Word] = field(default_factory=list)
    heredocs: list[_Heredoc] = field(default_factory=list)
    text: str = ""
    upstream_kill: bool = False  # an earlier stage of its pipeline mentions a kill
    upstream_docs: list[_Heredoc] = field(default_factory=list)
    fed_own_jobs: bool = False  # `jobs -p | …`

    def is_fed_a_kill(self) -> bool:
        return self.upstream_kill or any(has_kill_word(d.body or "") for d in self.upstream_docs)


_KILL_TOOLS = frozenset({"kill", "pkill", "killall"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_AWKS = frozenset({"awk", "gawk", "mawk", "nawk"})
_DECLARES = frozenset({"export", "declare", "typeset", "local", "readonly", "integer"})
_SETS_VARIABLES = frozenset(
    {"read", "mapfile", "readarray", "getopts", "printf", "let", "vared", "wait"}
)
_INTERESTING = (
    _KILL_TOOLS
    | _SHELLS
    | _AWKS
    | _SETS_VARIABLES
    | _WRAPPERS.keys()
    | {"eval", "trap", "set", "xargs", "find", "parallel", "fd", "su", "watch", "source", "."}
)

_NAME_RE = re.compile(r"[A-Za-z_]\w*")
# What can stand between a wrapper such as `timeout` and the command that it runs.
_WRAPPER_WORD_RE = re.compile(rf"{_UNKNOWN}|-.*|\d[\d.]*[smhd]?|[A-Za-z_]\w*=.*", re.DOTALL)
_FISH_SET_OPTION_RE = re.compile(
    r"-[lgxUfau]+|--(?:local|global|export|universal|function|append|prepend|unexport)"
)
_KEY = r"\[(?:[^\[\]]|\[[^\]]*\])*\]"
_ASSIGN_RE = re.compile(rf"([A-Za-z_]\w*)(?:{_KEY})?(\+?)=")
_ELEMENT_RE = re.compile(rf"{_KEY}\+?=")  # in NAME=([key]=value)
_KEY_END_RE = re.compile(r"\]\+?=")
_TAIL_RE = re.compile(r"\[[^\[\]\s\"'`()\\]*\]|:[a-zA-Z](?!\w)")
_PLAIN_RE = re.compile(r"[^\s;&|()<>\\'\"$`]+")
_DQ_PLAIN_RE = re.compile(r"[^\\\"$`]+")
_BRACE_VAR_RE = re.compile(
    r"\$\{(?:([A-Za-z_]\w*)(?:\[((?:[^\]$`{}]|\$(?=\w)|\$\{\w+\})*)\])?|([!$]))\}"
)
# ${P:-} and ${P:?message} stand for P where that has a value, also with [@].
_BRACE_GUARD_RE = re.compile(r"\$\{([A-Za-z_]\w*)(?:\[([@*])\])?(?::?-|:?\?[^}$`'\"\\]*)\}")
# ${NAME:-word} and ${NAME:+word}
_BRACE_DEFAULT_RE = re.compile(r"\$\{([A-Za-z_]\w*):?([-+])([\w./+-][\w./ +-]*)\}")
# $(command -v name), also with a second choice after `||`
_LOOKUP_RE = re.compile(
    r"\s*(?:(?:command\s+-v|which|type\s+-[pP])\s+([\w.+-]+)(?:\s+2>\s*/dev/null)?"
    r"|echo\s+([\w./+-]+)|true|:)\s*"
)
_LIST_GUARD_RE = re.compile(r"\$\{([A-Za-z_]\w*)\[@\]:?\+\"?\$\{\1\[@\]\}\"?\}")
_BRACE_SETS_RE = re.compile(r"\$\{([A-Za-z_]\w*):?=")
_ARITH_SETS_RE = re.compile(
    r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*(?:(?:[-+*/%&|^]|<<|>>)?=(?!=)|\+\+|--)"
    r"|(?:\+\+|--)\s*([A-Za-z_]\w*)"
)
_ALWAYS_RE = re.compile(r"\s*always\s*(?=\{)")  # zsh: { … } always { … }
_GLOB_RE = re.compile(r"[*?\[]")
_COPROC_NAME_RE = re.compile(r"\s*[A-Za-z_]\w*\s+(?=[{(])")
_SUDO_VARIABLE_RE = re.compile(
    r"\"?\$\{?\w*(?:sudo|doas)\w*(?:\[[@*]\])?(?::?-)?\}?\"?", re.IGNORECASE
)
_OPERATOR_RE = re.compile(r";;&|;[;&|]|&&|\|\||\|&|[;&|]")
_EMPTY_PARENS_RE = re.compile(r"\([ \t]*\)")
_HEREDOC_ESCAPE_RE = re.compile(r"\\(?:([\\$`])|\n)")
_EXPANSION_RE = re.compile(r"[\\$`]")
_ANSI_QUOTED_RE = re.compile(r"(?:[^'\\]|\\.)*", re.DOTALL)
_BACKTICK_RE = re.compile(r"(?:[^`\\]|\\.)*", re.DOTALL)
_REDIRECT_RE = re.compile(r"&>>?|<<<|<<-?|<>|<&|>>|>&|>\||<|>")
_OWN_JOBS_RE = re.compile(
    r"\s*jobs(?:\s+-[rs]+)*\s+-[rs]*p[rs]*(?:\s+-[rs]+)*(?:\s+2>\s*/dev/null)?\s*"
)
# An open string goes to the end, so that no part of the code is searched twice.
_AWK_STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)(?:"|\\?\Z)', re.DOTALL)
_AWK_COMPARED_RE = re.compile(
    r'(?:[=!]=|~)\s*(?:"(?:[^"\\]|\\.)*(?:"|\\?\Z)|[A-Za-z_]\w*)', re.DOTALL
)
_AWK_VALUE_RE = re.compile(r"(?:-v|--assign=)?([A-Za-z_]\w*)=(.*)", re.DOTALL)
_AWK_RUNS_TEXT_RE = re.compile(
    # a pipe, but not `||` or the `|` of a pattern such as /vite|next/
    r"\bsystem\s*\(|(?<!\|)\|&?(?:\s*(?:\"|getline\b)|\s+[A-Za-z_(])"
)
_KILL_OPTION_RE = re.compile(r"-(?:[A-Za-z]|\d\d?(?!\d))")
_VARIABLE_USE_RE = re.compile(r"\$\{?([A-Za-z_]\w*)")
# Text that starts with something unknown and doesn't end in a known name (`$DIR/bin/node`).
_UNKNOWN_PROGRAM_RE = re.compile(
    rf"{_UNKNOWN}(?![^\s;&|({{]*/[^\s;&|({{/{_UNKNOWN}]+(?:[\s;&|]|\Z))"
)
_UNKNOWN_COMMAND_RE = re.compile(rf"(?:^|[;&|\n({{])[^\S\n]*{_UNKNOWN_PROGRAM_RE.pattern}")


@dataclass
class _Facts:
    """What a reading of the command learned about its variables."""

    values: dict[str, set[str]] = field(default_factory=dict)
    lists: dict[str, list[list[str]]] = field(default_factory=dict)  # NAME=(…)
    not_only_lists: set[str] = field(default_factory=set)
    kill_text: set[str] = field(default_factory=set)  # variables that are given a kill word
    runs_background: bool = False

    def changed_names(self, other: "_Facts") -> set[str]:
        names = self.values.keys() | other.values.keys() | self.lists.keys() | other.lists.keys()
        return {
            n
            for n in names
            if self.values.get(n) != other.values.get(n) or self.lists.get(n) != other.lists.get(n)
        }


class _TooComplexError(Exception):
    """The command needs more work to read than any sensible command does."""


class _Scan:
    """What one reading of the whole command found; shared by all nested readers.

    Variables are followed without regard to order: a variable may hold any value the
    command assigns to it anywhere, so loops, branches, traps and functions need no
    special treatment. `known` is the result of the reading before this one.
    """

    def __init__(self, known: _Facts, unstable: set[str], settled: bool) -> None:
        self.known = known
        self.unstable = unstable
        self.settled = settled
        self.runs_other_code = False
        self.found = _Facts()
        self.calls: dict[tuple[int, int], KillCall] = {}
        self.readers = 0
        self.budget = _MAX_BUDGET

    def assign(self, name: str, values: Iterable[str]) -> None:
        self.found.not_only_lists.add(name)
        self._add_values(name, values)

    def assign_list(self, name: str, elements: list[str], *, append: bool) -> None:
        self._add_values(name, elements)
        lists = self.found.lists.setdefault(name, [])
        if append and lists:
            for held in lists:
                held.extend(elements)
        else:
            lists.append(list(elements))
        if len(lists) > _MAX_LISTS or len(lists[0]) > _MAX_VALUES:
            self.found.lists[name] = [[_UNKNOWN]]

    def _add_values(self, name: str, values: Iterable[str]) -> None:
        held = self.found.values.setdefault(name, set())
        held.update(v if len(v) <= _MAX_VALUE_LEN else _UNKNOWN for v in values)
        if len(held) > _MAX_VALUES:
            self.found.values[name] = {_UNKNOWN}

    def lookup(self, name: str, separator: str | None = None) -> list[str]:
        """Every value `$NAME` can have; with a separator also whole lists, joined by it."""
        if name in self.unstable:
            return [_UNKNOWN]
        lists = self.known.lists.get(name, [])
        values: list[str] = []
        if not lists or separator is None or name in self.known.not_only_lists:
            values += sorted(self.known.values.get(name, ()))
        if separator is not None:
            values += [separator.join(held) for held in lists]
        return values or [self.preset(name) or _UNKNOWN]

    def preset(self, name: str) -> str | None:
        """Value of a variable that the shell itself sets."""
        if name == "HOME":
            return os.environ.get("HOME")
        if name == "fish_pid" or (
            name in ("last_pid", "COPROC_PID") and self.known.runs_background
        ):
            return _OWN
        return None

    def has_list(self, name: str) -> bool:
        return name in self.known.lists and name not in self.unstable

    def lose_track(self) -> None:
        """Other code ran in this shell: what was assigned so far may have changed.

        Counts only once all values are known, because `eval "$COMMAND"` looks like other
        code as long as COMMAND isn't.
        """
        self.runs_other_code = True
        if not self.settled:
            return
        self.spend(len(self.found.values))
        for name in list(self.found.values):
            self.assign(name, (_UNKNOWN,))

    def mentions_kill(self, text: str) -> bool:
        """True for a kill word, or a variable that was given one."""
        return has_kill_word(text) or self.uses_kill_text(text)

    def uses_kill_text(self, text: str) -> bool:
        return any(m[1] in self.known.kill_text for m in _VARIABLE_USE_RE.finditer(text))

    def spend(self, amount: int) -> None:
        self.budget -= amount
        if self.budget < 0:
            raise _TooComplexError


class _Reader:
    """Reads one piece of shell text: the command itself, or the text of an eval, trap,
    `sh -c`, backtick or here-document inside it."""

    def __init__(self, text: str, scan: _Scan, depth: int = 0) -> None:
        self.s = text
        self.n = len(text)
        self.i = 0
        self.scan = scan
        self.depth = depth
        self.pending: list[_Heredoc] = []
        self.deferred: list[_Command] = []
        self.kill_words = sorted(
            _kill_word_positions(text)
            + [m.start() for m in _VARIABLE_USE_RE.finditer(text) if m[1] in scan.known.kill_text]
        )
        self.id = scan.readers
        scan.readers += 1

    # Commands

    def read_all(self) -> None:
        self.commands("")

    def commands(self, closer: str) -> None:
        """Read commands up to and including `closer` (")" or nothing).

        `cmd` is the simple command being read, `pipeline_start` the start of its pipeline,
        and `blocks` holds the pipelines around it: in `x | { a; b; }`, the one of `x`.
        """
        s, n = self.s, self.n
        self.depth += 1
        if self.depth > _MAX_DEPTH:
            raise _TooComplexError
        cmd = _Command()
        pipeline_start = self.i
        pipeline_docs: list[_Heredoc] = []
        blocks: list[tuple[int, list[_Heredoc]]] = []  # pipeline starts outside { …, do … etc.
        after_pipe = False
        previous_stage = ""
        case_depth = 0
        in_pattern = False

        def finish(end: int, *, piped: bool = False) -> None:
            nonlocal cmd, pipeline_start, after_pipe, previous_stage
            if cmd.start >= 0 or cmd.assigns:
                if cmd.start >= 0:
                    cmd.text = s[cmd.start : end].strip()
                k = bisect.bisect_left(self.kill_words, pipeline_start)
                cmd.upstream_kill = k < len(self.kill_words) and self.kill_words[k] < cmd.start
                cmd.upstream_docs = list(pipeline_docs)
                cmd.fed_own_jobs = _OWN_JOBS_RE.fullmatch(previous_stage) is not None
                pipeline_docs.extend(cmd.heredocs)
                if self.pending:
                    self.deferred.append(cmd)
                else:
                    self.run(cmd)
            previous_stage = cmd.text if piped else ""
            cmd = _Command()
            after_pipe = piped
            if not piped:
                pipeline_start = self.i
                pipeline_docs.clear()

        def open_block() -> None:
            blocks.append((pipeline_start, list(pipeline_docs)))

        def close_block() -> None:
            nonlocal pipeline_start
            if blocks:
                pipeline_start, pipeline_docs[:] = blocks.pop()

        while self.i < n:
            c = s[self.i]
            if c in " \t\r":
                self.i += 1
                continue
            if c == "\\" and s.startswith("\\\n", self.i):
                self.i += 2
                continue
            if c == "#" and not (cmd.words and s[self.i - 1] == "("):  # zsh patterns: (#i)
                end = s.find("\n", self.i)
                self.i = n if end < 0 else end
                continue
            if in_pattern:
                if c == "\n" and self.pending:
                    self.i += 1
                    self.read_heredoc_bodies(closer)
                    continue
                depth_before = case_depth
                in_pattern, case_depth = self.case_pattern(case_depth)
                pipeline_start = self.i
                if case_depth < depth_before:
                    close_block()
                continue
            if cmd.words and cmd.words[0].raw == "[[":
                if c in "\n;&|()<>":
                    self.i += 1
                    continue
            elif c == "\n":
                end = self.i
                self.i += 1
                if self.pending:
                    self.read_heredoc_bodies(closer)
                if not (after_pipe and cmd.start < 0 and not cmd.assigns):
                    finish(end)
                continue
            elif c in ";&|" and not s.startswith("&>", self.i):
                end = self.i
                op = _OPERATOR_RE.match(s, end)
                assert op is not None
                self.i = op.end()
                if op[0] == "&":
                    self.scan.found.runs_background = True
                finish(end, piped=op[0] in ("|", "|&"))
                in_pattern = len(op[0]) > 1 and op[0][0] == ";" and case_depth > 0
                continue
            elif c == "(":
                empty = _EMPTY_PARENS_RE.match(s, self.i)
                if empty and cmd.words:
                    self.i = empty.end()  # `name ()` starts a function
                    cmd = _Command()
                else:
                    self.open_paren(cmd)
                    if cmd.words:  # fish: kill (pgrep x)
                        cmd.words.append(_Word((_Part("unknown"),), "()"))
                continue
            elif c == ")":
                end = self.i
                self.i += 1
                finish(end)
                if closer:
                    self.depth -= 1
                    return
                continue
            elif c in "<>&" and s[self.i : self.i + 2] not in ("<(", ">("):
                self.redirect(cmd)
                continue

            start = self.i
            word = self.word()
            if re.fullmatch(r"\d", word.raw) and self.i < n and s[self.i] in "<>":
                # `2>file`. In zsh a longer number stays an argument: `kill 12345>/dev/null`.
                self.redirect(cmd)
                continue
            assign = _ASSIGN_RE.match(word.raw)
            if assign and assign.end() == len(word.raw) and s.startswith("(", self.i):
                self.array(assign[1], append=bool(assign[2]))
                continue
            if cmd.words:
                cmd.words.append(word)
                if word.raw == "]]" and cmd.words[0].raw == "[[":
                    cmd = _Command()  # zsh allows `[[ … ]] then` and `[[ … ]] { … }`
                continue
            if assign:
                cmd.assigns.append(word)
                continue
            if word.raw in _KEYWORDS:
                if word.raw in ("{", "if", "while", "until"):
                    open_block()
                elif word.raw in ("}", "fi", "done"):
                    close_block()
                    always = _ALWAYS_RE.match(s, self.i) if word.raw == "}" else None
                    self.i = always.end() if always else self.i
                continue
            if word.raw == "time":
                self.skip_blanks()
                if re.match(r"-p\s", s[self.i : self.i + 3]):
                    self.i += 2
                    continue
                if not s.startswith("-", self.i):
                    continue
            if word.raw == "coproc":
                self.scan.found.runs_background = True
                name = _COPROC_NAME_RE.match(s, self.i)
                self.i = name.end() if name else self.i
                continue
            if word.raw == "repeat":  # zsh: repeat COUNT command
                self.skip_blanks()
                self.optional_word()
                continue
            if word.raw == "esac":
                case_depth = max(0, case_depth - 1)
                close_block()
                continue
            if word.raw == "case":
                self.skip_blanks(newlines=True)
                self.optional_word()
                self.skip_blanks(newlines=True)
                self.optional_word()  # in
                case_depth += 1
                open_block()
                in_pattern = True
                continue
            if word.raw in ("for", "foreach", "select"):
                open_block()
                self.for_header()
                continue
            if word.raw == "function":
                self.skip_blanks()
                self.optional_word()
                continue
            cmd.start = start
            cmd.words.append(word)

        if self.pending:
            self.read_heredoc_bodies(closer)
        finish(n)
        self.depth -= 1

    def open_paren(self, cmd: _Command) -> None:
        """Read `( … )`, or `(( … ))` where a command starts."""
        if not cmd.words and self.arithmetic_at(self.i):
            return
        self.i += 1
        self.commands(")")

    def case_pattern(self, case_depth: int) -> tuple[bool, int]:
        """Skip one piece of a case pattern. Returns (still in a pattern, case depth)."""
        c = self.s[self.i]
        if c == ")":
            self.i += 1
            return False, case_depth
        if c in "\n(|;&<>":
            self.i += 1
            return True, case_depth
        if self.word().raw == "esac":
            return False, case_depth - 1
        return True, case_depth

    def for_header(self) -> None:
        """Read `NAME in words` or `NAME (words)` after for/select."""
        self.skip_blanks()
        names: list[str] = []
        while self.i < self.n and _NAME_RE.match(self.s, self.i):
            start = self.i
            raw = self.word().raw
            self.skip_blanks(newlines=True)
            if raw == "in" and names:
                values = [v for w in self.words_until(";\n&|)") for v in self.fields(w)]
                break
            if raw == "do":
                self.i = start
                values = [_UNKNOWN]
                break
            names.append(raw)
        else:
            if names and self.s.startswith("(", self.i):
                self.i += 1
                values = [v for w in self.words_until(")") for v in self.fields(w)]
                self.i += 1
            else:
                values = [_UNKNOWN]
        for name in names:
            self.scan.assign(name, values)

    def words_until(self, stops: str) -> list[_Word]:
        words: list[_Word] = []
        while self.i < self.n and self.s[self.i] not in stops:
            c = self.s[self.i]
            if c == "#":
                end = self.s.find("\n", self.i)
                self.i = self.n if end < 0 else end
            elif c in " \t\r\n" or self.s.startswith("\\\n", self.i):
                self.i += 2 if c == "\\" else 1
            elif c in ";&|()<>" and self.s[self.i : self.i + 2] not in ("<(", ">("):
                self.i += 1
            else:
                words.append(self.word())
        return words

    def array(self, name: str, *, append: bool) -> None:
        self.i += 1
        elements: list[str] = []
        for word in self.words_until(")"):
            if _ELEMENT_RE.match(word.raw):
                word = _Word(tuple(_after_key(word.parts)), word.raw)
            if [(p.kind, p.value) for p in word.parts if p != _EMPTY_QUOTES] == [("array", name)]:
                append = True  # NAME=("${NAME[@]}" more)
                continue
            for value in self.expand(word, split=True):
                elements += [f for f in value.split(_SPLIT) if f]
            self.note_kill_text(name, word)
        self.i += 1
        self.scan.assign_list(name, elements, append=append)

    def note_kill_text(self, name: str, word: _Word) -> None:
        if self.scan.mentions_kill(word.raw):
            self.scan.found.kill_text.add(name)

    def skip_blanks(self, *, newlines: bool = False) -> None:
        blanks = " \t\r\n" if newlines else " \t\r"
        while self.i < self.n and (self.s[self.i] in blanks or self.s.startswith("\\\n", self.i)):
            self.i += 2 if self.s[self.i] == "\\" else 1

    def optional_word(self) -> _Word | None:
        if self.i < self.n and (
            self.s[self.i] not in "\n;&|()<>" or self.s[self.i : self.i + 2] in ("<(", ">(")
        ):
            return self.word()
        return None

    # Redirections and here-documents

    def redirect(self, cmd: _Command) -> None:
        op = _REDIRECT_RE.match(self.s, self.i)
        assert op is not None
        self.i = op.end()
        self.skip_blanks()
        word = self.optional_word()
        if word is None:
            return
        if op[0] in ("<<", "<<-"):
            doc = _Heredoc(
                delimiter=re.sub(r"\\(.)|['\"]", r"\1", word.raw),
                strip_tabs=op[0] == "<<-",
                literal=bool(re.search(r"['\"\\]", word.raw)),
            )
            self.pending.append(doc)
            cmd.heredocs.append(doc)
        elif op[0] == "<" and word.raw.startswith("<("):
            cmd.heredocs.append(_Heredoc(body=_UNKNOWN))  # sh < <(… kill …)
        elif op[0] == "<<<":
            body = "\n".join(self.joined(word))
            cmd.heredocs.append(_Heredoc(body=body))

    def read_heredoc_bodies(self, closer: str) -> None:
        """Read the bodies that start here, then run the commands that waited for them."""
        docs, self.pending = self.pending, []
        for doc in docs:
            lines: list[str] = []
            while self.i < self.n:
                end = self.s.find("\n", self.i)
                end = self.n if end < 0 else end
                line = self.s[self.i : end].rstrip("\r")
                if doc.strip_tabs:
                    line = line.lstrip("\t")
                if line == doc.delimiter:
                    self.i = min(end + 1, self.n)
                    break
                if closer and re.match(re.escape(doc.delimiter) + r"[ \t]*\)", line):
                    self.i = self.s.index(")", self.i)
                    break
                lines.append(line)
                self.i = min(end + 1, self.n)
            doc.body = "\n".join(lines)
            if not doc.literal:
                self.nested_reader(doc.body).expansions_only()
                # A shell that reads this body gets `$X` where the command says `\$X`.
                doc.body = _HEREDOC_ESCAPE_RE.sub(r"\1", doc.body)
        waiting, self.deferred = self.deferred, []
        for cmd in waiting:
            self.run(cmd)

    def expansions_only(self) -> None:
        """Read text in which only `$…` and backticks mean something."""
        while self.i < self.n:
            special = _EXPANSION_RE.search(self.s, self.i)
            if special is None:
                return
            self.i = special.start()
            c = self.s[self.i]
            if c == "\\":
                self.i += 2
            elif c == "$":
                self.dollar(quoted=True)
            else:
                self.backtick()

    # Words

    def word(self) -> _Word:
        """Read one word; the caller made sure that one starts here."""
        s, start = self.s, self.i
        parts: list[_Part] = []
        while self.i < self.n:
            c = s[self.i]
            if c in "<>" and s.startswith("(", self.i + 1):
                self.i += 2
                self.commands(")")
                parts.append(_Part("unknown"))
                continue
            if c in " \t\r\n;&|()<>":
                break
            plain = _PLAIN_RE.match(s, self.i)
            if plain:
                parts.append(_Part("text", plain[0]))
                self.i = plain.end()
            elif c == "\\":
                if s.startswith("\\\n", self.i):
                    self.i += 2
                    continue
                parts.append(_Part("text", s[self.i + 1 : self.i + 2], quoted=True))
                self.i += 2
            elif c == "'":
                end = s.find("'", self.i + 1)
                end = self.n if end < 0 else end
                parts.append(_Part("text", s[self.i + 1 : end], quoted=True))
                self.i = end + 1
            elif c == '"':
                parts.extend(self.double_quoted())
            elif c == "$":
                parts.extend(self.dollar(quoted=False))
            else:
                parts.append(self.backtick())
        self.i = min(self.i, self.n)
        raw = s[start : self.i]
        if not _ASSIGN_RE.match(raw):
            parts = _expand_tilde(_expand_braces(parts))
        return _Word(tuple(parts), raw)

    def double_quoted(self) -> list[_Part]:
        s = self.s
        self.i += 1
        parts = [_EMPTY_QUOTES]
        while self.i < self.n:
            c = s[self.i]
            plain = _DQ_PLAIN_RE.match(s, self.i)
            if plain:
                parts.append(_Part("text", plain[0], quoted=True))
                self.i = plain.end()
            elif c == '"':
                self.i += 1
                break
            elif c == "\\":
                escaped = s[self.i + 1 : self.i + 2]
                text = "" if escaped == "\n" else escaped
                if escaped not in ("$", "`", '"', "\\", "\n"):
                    text = "\\" + escaped
                parts.append(_Part("text", text, quoted=True))
                self.i += 2
            elif c == "$":
                parts.extend(self.dollar(quoted=True))
            else:
                parts.append(self.backtick())
        return parts

    def dollar(self, *, quoted: bool) -> list[_Part]:
        s, i = self.s, self.i
        follow = s[i + 1 : i + 2]
        if follow == "(":
            if self.arithmetic_at(i + 1):
                return [_Part("unknown")]
            self.i = i + 2
            self.commands(")")
            return [_substitution(s[i + 2 : self.i - 1])]
        if follow == "{":
            simple = _BRACE_VAR_RE.match(s, i)
            if simple:
                self.i = simple.end()
                if simple[3]:
                    return [_Part("background" if simple[3] == "!" else "own")]
                if simple[2] in ("@", "*"):
                    return [_whole_list(simple[1], simple[2], quoted)]
                if simple[2]:
                    return [_Part("element", simple[1], quoted)]
                return [_Part("var", simple[1], quoted)]
            guard = _BRACE_GUARD_RE.match(s, i)
            if guard:
                self.i = guard.end()
                if guard[2]:
                    return [_whole_list(guard[1], guard[2], quoted)]
                return [_Part("var", guard[1], quoted)]
            guard = _LIST_GUARD_RE.match(s, i)
            if guard:
                self.i = guard.end()
                return [_Part("array", guard[1], quoted)]
            default = _BRACE_DEFAULT_RE.match(s, i)
            if default:
                self.i = default.end()
                name = default[1] if default[2] == "-" else ""
                return [_Part("default", name, quoted, default[3])]
            sets = _BRACE_SETS_RE.match(s, i)
            if sets:
                self.scan.assign(sets[1], (_UNKNOWN,))
            self.i = i + 2
            self.braces(quoted=quoted)
            return [_Part("unknown")]
        name = _NAME_RE.match(s, i + 1)
        if name:
            tail = _TAIL_RE.match(s, name.end())
            self.i = tail.end() if tail else name.end()
            return [_Part("var", name[0], quoted, tail[0] if tail else "")]
        if follow == "!":
            self.i = i + 2
            return [_Part("background")]
        if follow == "$":
            self.i = i + 2
            return [_Part("own")]
        if follow and follow in "0123456789@*#?-":
            self.i = i + 2
            return [_Part("unknown")]
        if not quoted:
            j = i + 1
            while s[j : j + 2] == "\\\n":
                j += 2
            quote = s[j : j + 1]
            if quote == "'":
                end = _ANSI_QUOTED_RE.match(s, j + 1)
                assert end is not None
                self.i = end.end() + 1
                kind = "unknown" if "\\" in end[0] else "text"
                return [_Part(kind, end[0], quoted=True)]
            if quote == '"':
                self.i = j
                return self.double_quoted()
        self.i = i + 1
        return [_Part("text", "$", quoted=True)]

    def braces(self, *, quoted: bool) -> None:
        """Skip the rest of `${…}`, reading the substitutions inside."""
        self.depth += 1
        if self.depth > _MAX_DEPTH:
            raise _TooComplexError
        start = self.i
        # Single quotes always quote outside double quotes. Inside, they quote in a pattern
        # ("${x//'"'/}") and are plain text in a default value ("${x:-it's}").
        single_quotes = None if quoted else True
        while self.i < self.n:
            c = self.s[self.i]
            if single_quotes is None and self.i > start:
                if c in "/%#^,":
                    single_quotes = True
                elif c in ":-=+?":
                    single_quotes = False
            if c == "}":
                self.i += 1
                break
            if c == "\\":
                self.i += 2
            elif c == "$":
                self.dollar(quoted=quoted)
            elif c == "`":
                self.backtick()
            elif c == '"':
                self.double_quoted()
            elif c == "'" and single_quotes:
                end = self.s.find("'", self.i + 1)
                # In "${x%'}" zsh takes the quote literally, where bash would look for
                # another one. Nobody quotes `}"`, so that tells the two apart.
                literal = end < 0 or (quoted and '}"' in self.s[self.i : end])
                self.i = self.i + 1 if literal else end + 1
            else:
                self.i += 1
        self.depth -= 1

    def backtick(self) -> _Part:
        body = _BACKTICK_RE.match(self.s, self.i + 1)
        assert body is not None
        self.i = min(body.end() + 1, self.n)
        text = re.sub(r"\\([\\`$])", r"\1", body[0])
        self.nested(text)
        return _substitution(text)

    def arithmetic_end(self, start: int) -> int:
        """Index of the `))` that closes arithmetic opened just before `start`, or -1."""
        level = 0
        for i in range(start, min(self.n - 1, start + 500)):
            c = self.s[i]
            if c == "(":
                level += 1
            elif c == ")":
                if level == 0:
                    return i if self.s[i + 1] == ")" else -1
                level -= 1
        return -1

    def arithmetic_at(self, start: int) -> bool:
        """Read `((…))` if it is at `start`."""
        end = self.arithmetic_end(start + 2) if self.s.startswith("((", start) else -1
        if end < 0:
            return False
        text = self.s[start + 2 : end]
        for m in _ARITH_SETS_RE.finditer(text):
            self.scan.assign(m[1] or m[2], (_UNKNOWN,))
        self.nested_reader(text).expansions_only()
        self.i = end + 2
        return True

    # Values

    def expand(self, word: _Word, *, split: bool) -> list[str]:
        """Every text the word can stand for."""
        if all(p.kind == "text" and p.quoted for p in word.parts):  # as in sh -c '…'
            text = "".join(p.value for p in word.parts)
            self.scan.spend(1 + len(text) // 50)
            return [text]
        values = [""]
        for part in word.parts:
            if part.kind in ("text", "choice"):
                options = part.value.split(",") if part.kind == "choice" else [part.value]
                if split and not part.quoted:
                    options = [_cut_at_glob(o) for o in options]
            elif part.kind in ("array", "joined"):
                separator = _SPLIT if split and part.kind == "array" else " "
                options = self.scan.lookup(part.value, separator)
            elif part.kind == "element":
                options = self.scan.lookup(part.value)
            elif part.kind == "var":
                # zsh gives a list for `$NAME`, bash only its first element.
                options = self.scan.lookup(part.value)
                if part.tail:
                    options = [o for v in options for o in _with_tail(v, part.tail)]
                elif self.scan.has_list(part.value):
                    options += self.scan.lookup(part.value, " ")
                if split and not part.quoted:
                    options = [re.sub(r"\s+", _SPLIT, v) for v in options]
            elif part.kind == "default":
                options = [_UNKNOWN, *self.scan.lookup(part.value)] if part.value else [""]
                options.append(part.tail)
                if split and not part.quoted:
                    options = [re.sub(r"\s+", _SPLIT, v) for v in options]
            elif part.kind == "own" or (
                part.kind == "background" and self.scan.known.runs_background
            ):
                options = [_OWN]
            else:
                options = [_UNKNOWN]
            size = len(values) * len(options)
            if size > _MAX_VALUES:
                return [_UNKNOWN]
            values = [a + b for a in values for b in options]
            self.scan.spend(size + sum(map(len, values)) // 50)
            if max(map(len, values)) > _MAX_VALUE_LEN:
                return [_UNKNOWN]
        return values

    def joined(self, word: _Word) -> list[str]:
        return self.expand(word, split=False)

    def fields(self, word: _Word) -> list[str]:
        """Like `expand`, as the separate words the shell would make of it."""
        found = {f for v in self.expand(word, split=True) for f in v.split(_SPLIT) if f}
        return sorted(found)

    def assign_word(self, word: _Word) -> None:
        """Record `NAME=value` or `NAME+=value`."""
        m = _ASSIGN_RE.match(word.raw)
        assert m is not None
        name, append = m[1], bool(m[2])
        self.note_kill_text(name, word)
        if word.raw[len(name)] == "[":
            parts = _after_key(word.parts)
        else:
            first = word.parts[0]
            parts = [first._replace(value=first.value[m.end() :]), *word.parts[1:]]
        parts = _expand_tilde([p for p in parts if p.kind != "text" or p.value])
        # `P="$P 5"` and `P+=" 5"` add a word to a list. The other words are recorded by
        # their own assignments, so only the new one counts here.
        # `P+="$! "` does so too if every value of P ends in a space.
        # Where the words before it matter, because they are a kill or its options, they count
        # as unknown.
        known = self.scan.known.values.get(name, ())
        self.scan.spend(sum(map(len, known)) // 500)
        if any(has_kill_word(v) for v in known):
            before_it = _Part("text", f"kill {_UNKNOWN}")
        elif any(_KILL_OPTION_RE.match(v) for v in known):
            before_it = _Part("unknown")
        else:
            before_it = _Part("text", "")
        last = parts[-1] if parts else None
        spaced = (
            last is not None
            and last.kind == "text"
            and last.value[-1:].isspace()
            and all(not v or v[-1].isspace() for v in known)
        )
        for k, part in enumerate(parts):
            if part.kind != "var" or part.value != name:
                continue
            before = k == 0 or (parts[k - 1].kind == "text" and parts[k - 1].value[-1:].isspace())
            after = k + 1 == len(parts) or (
                parts[k + 1].kind == "text" and parts[k + 1].value[:1].isspace()
            )
            is_list = before and (after or (k == 0 and spaced)) and not part.tail
            parts[k] = before_it if is_list else _Part("unknown")
        starts_a_word = not parts or (parts[0].kind == "text" and parts[0].value[:1].isspace())
        if append:
            parts = [before_it, *parts] if starts_a_word or spaced else [_Part("unknown")]
        self.scan.assign(name, self.joined(_Word(tuple(parts), word.raw)))

    # Simple commands

    def nested_reader(self, text: str) -> "_Reader":
        self.scan.spend(1)
        if self.depth >= _MAX_DEPTH:
            raise _TooComplexError
        return _Reader(text, self.scan, self.depth + 1)

    def nested(self, text: str) -> None:
        self.nested_reader(text).read_all()

    def script(self, text: str, cmd: _Command) -> None:
        """Read text that a shell will run: from eval, trap, `sh -c`, here-documents, …"""
        if _UNKNOWN_PROGRAM_RE.match(text.lstrip()) and (
            self.scan.mentions_kill(cmd.text) or cmd.is_fed_a_kill()
        ):
            self.unclear(cmd)  # eval "$(… kill …)", or … kill … | xargs -I{} sh -c {}
        elif _UNKNOWN_COMMAND_RE.search(text) and self.scan.uses_kill_text(cmd.text):
            self.unclear(cmd)  # sh -c "cd x; $COMMANDS"
        self.nested(text)

    def nested_docs(self, cmd: _Command) -> None:
        """Read here-documents and here-strings that a shell takes as commands."""
        for doc in cmd.heredocs:
            self.script(doc.body or "", cmd)
        if cmd.is_fed_a_kill():
            self.unclear(cmd)

    def run(self, cmd: _Command) -> None:
        if not cmd.words:
            for word in cmd.assigns:
                self.assign_word(word)
            return
        first = cmd.words[0]
        if first.raw in _DECLARES or (
            first.raw in ("command", "builtin")
            and len(cmd.words) > 1
            and cmd.words[1].raw in _DECLARES
        ):
            for word in cmd.words[1:]:
                if _ASSIGN_RE.match(word.raw):
                    self.assign_word(word)
                    continue
                for value in self.joined(word):
                    m = _ASSIGN_RE.match(value)
                    if m:
                        self.scan.assign(m[1], (value[m.end() :],))  # export "NAME=value"
                    elif value.startswith(_UNKNOWN):
                        self.scan.lose_track()  # export $(cat .env)
            return
        words = cmd.words
        if (
            len(first.raw) < 100
            and _SUDO_VARIABLE_RE.fullmatch(first.raw)
            and _UNKNOWN in self.joined(first)
        ):
            words = [_Word((_Part("text", "sudo"),), "sudo"), *words[1:]]
        if cmd.assigns and any(_tool(w.raw) in _SHELLS for w in words):
            for word in cmd.assigns:  # P=5 sh -c 'kill $P'
                self.assign_word(word)
        if any(map(_UNKNOWN_PROGRAM_RE.match, self.joined(first))) and (
            (re.search(r"[(`]", first.raw) and has_kill_word(first.raw))
            or self.scan.uses_kill_text(first.raw)
        ):
            self.unclear(cmd)  # `$(which kill) 5`, or `K=$(which kill); $K 5`
        heads: set[str] = set()
        for word in words:
            heads |= {_tool(f) for f in self.fields(word)}
            if "" not in self.expand(word, split=True):
                break  # otherwise the next word can become the command
        if not heads & _INTERESTING:
            return
        for argv in self.argument_lists(words):
            self.invoke(argv, cmd)

    def argument_lists(self, words: list[_Word]) -> list[list[str]]:
        """Every argument list the words can stand for."""
        options = [self.expand(w, split=True) for w in words]
        total = 1
        for values in options:
            total *= len(values)
            if total > _MAX_VALUES:
                break
        if total > _MAX_VALUES:
            options = [v if len(v) == 1 else [_UNKNOWN] for v in options]
        else:
            self.scan.spend(total + total * len(words) // 10)
        lists = []
        for combination in itertools.product(*options):
            argv: list[str] = []
            for word, value in zip(words, combination, strict=True):
                if value or any(p.quoted for p in word.parts):
                    argv += [f for f in value.split(_SPLIT) if f] if _SPLIT in value else [value]
            lists.append(argv)
        return lists

    def invoke(self, argv: list[str], cmd: _Command) -> None:
        """Follow one argument list to the kill it runs, if any."""
        while argv:
            self.scan.spend(len(argv))
            name, args = _tool(argv[0]), argv[1:]
            if name in _KILL_TOOLS:
                _PARSERS[name](args, self.call_for(cmd))
                return
            if name in _WRAPPERS:
                if name == "env" and (split_text := _env_split_string(args)) is not None:
                    self.script(
                        f"env {split_text}" if split_text.startswith("-") else split_text, cmd
                    )
                    return
                if name == "flock":
                    flock_cmds, argv = _unwrap_flock(args)
                    if flock_cmds is not None:
                        for text in flock_cmds:
                            self.script(text, cmd)
                        return
                else:
                    if name in ("env", "sudo", "doas") and any(_tool(a) in _SHELLS for a in args):
                        for m in filter(None, map(_ASSIGN_RE.match, args)):
                            self.scan.assign(m[1], (m.string[m.end() :],))
                    argv = _unwrap(name, args)
                if not argv and name in ("sudo", "doas"):
                    self.nested_docs(cmd)  # sudo -s <<EOF
                after_options = _drop_options(args, _WRAPPERS[name])
                if after_options[:1] == [_UNKNOWN] and not (
                    argv and _tool(argv[0]) in _INTERESTING
                ):
                    argv = _after_unknown_words(name, after_options)
                continue
            if name == "xargs":
                argv = _unwrap_xargs(args, _OWN if cmd.fed_own_jobs else _UNKNOWN)
                # xargs $OPTIONS kill
                argv = list(itertools.dropwhile(lambda a: a == _UNKNOWN, argv))
                continue
            if name == "eval":
                text = " ".join(args)
                if _UNKNOWN_PROGRAM_RE.match(text):
                    self.scan.lose_track()
                self.script(text, cmd)
            elif name == "trap":
                args = args[1:] if args[:1] == ["--"] else args
                if len(args) > 1 and args[0] not in ("-l", "-p", "-", ""):
                    self.script(args[0], cmd)
            elif name in _SHELLS:
                self.shell(args, cmd)
            elif name in ("source", "."):
                self.source(args, cmd)
            elif name == "find":
                self.find(args, cmd)
            elif name == "fd":
                command = itertools.dropwhile(
                    lambda a: a not in ("-x", "-X", "--exec", "--exec-batch"), args
                )
                self.invoke([a.replace("{}", _UNKNOWN) for a in command][1:] + [_UNKNOWN], cmd)
            elif name == "parallel":
                self.parallel(args, cmd)
            elif name == "su":
                texts = _su_commands(args)
                for text in texts:
                    self.script(text, cmd)
                if not texts:
                    self.nested_docs(cmd)
            elif name == "watch":
                self.script(" ".join(_drop_options(args, _WATCH_VALUE_OPTIONS)), cmd)
            elif name in _AWKS:
                if _awk_runs_kill(args):
                    self.unclear(cmd)
            elif name == "set":  # fish: set -l NAME value …
                options = itertools.takewhile(_FISH_SET_OPTION_RE.fullmatch, args)
                variable, *values = args[len(list(options)) :] or [""]
                if values and _NAME_RE.fullmatch(variable):
                    self.scan.assign(variable, values)
            elif name in _SETS_VARIABLES:
                self.sets_variables(name, args)
            return

    def call_for(self, cmd: _Command) -> KillCall:
        key = (self.id, cmd.start)
        if key not in self.scan.calls:
            self.scan.calls[key] = KillCall(_shown(cmd.text))
        return self.scan.calls[key]

    def unclear(self, cmd: _Command) -> None:
        self.call_for(cmd).unclear = True

    def shell(self, args: list[str], cmd: _Command) -> None:
        """`sh -c TEXT`, or a shell that reads its commands from stdin."""
        inline = from_stdin = False
        while args and args[0][:1] in ("-", "+") and len(args[0]) > 1:
            option, args = args[0], args[1:]
            if option == "--":
                break
            if option in ("-noprofile", "-norc"):
                continue
            if option in ("--rcfile", "--init-file"):
                args = args[1:]
            elif option.startswith("--command"):  # fish
                inline = True
                args = [option.split("=", 1)[1], *args] if "=" in option else args
            elif not option.startswith("--"):
                if option[0] == "-" and "n" in option:
                    return  # only checks the syntax
                inline = inline or "c" in option
                from_stdin = from_stdin or "s" in option
                if option[-1] in "oO":
                    args = args[1:]
        if inline:
            if args:
                self.script(args[0], cmd)
        elif not args or from_stdin or args[0] in ("-", "/dev/stdin"):
            self.nested_docs(cmd)
        elif "<(" in cmd.text and has_kill_word(cmd.text):
            self.unclear(cmd)  # bash <(… kill …)

    def source(self, args: list[str], cmd: _Command) -> None:
        self.scan.lose_track()
        if args[:1] == ["/dev/stdin"]:
            self.nested_docs(cmd)
        elif "<(" in cmd.text and has_kill_word(cmd.text):
            self.unclear(cmd)

    def parallel(self, args: list[str], cmd: _Command) -> None:
        args = _drop_options(args, _PARALLEL_VALUE_OPTIONS)
        if not args and cmd.is_fed_a_kill():
            self.unclear(cmd)
        end = next((k for k, a in enumerate(args) if a.startswith(":::")), len(args))
        if end:
            command = " ".join(a.replace("{}", _UNKNOWN) for a in args[:end])
            self.script(f"{command} {_UNKNOWN}", cmd)
        else:
            for text in args[1:]:
                self.script(text, cmd)

    def find(self, args: list[str], cmd: _Command) -> None:
        for k, arg in enumerate(args):
            if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                rest = args[k + 1 :]
                self.scan.spend(len(rest))
                stop = next((j for j, a in enumerate(rest) if a in (";", "+")), len(rest))
                self.invoke([a.replace("{}", _UNKNOWN) for a in rest[:stop]], cmd)

    def sets_variables(self, name: str, args: list[str]) -> None:
        if name in ("printf", "wait"):
            flag = "-v" if name == "printf" else "-p"
            has_kill = any(map(has_kill_word, args))
            args = [b for a, b in itertools.pairwise(args) if a == flag]
            if has_kill:
                self.scan.found.kill_text.update(args)
        for arg in args:
            m = _NAME_RE.match(arg)
            if m:
                self.scan.assign(m[0], (_UNKNOWN,))


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _tool(path: str) -> str:
    """Name of the program at `path`, without the "g" of Homebrew's GNU tools."""
    name = _basename(path)
    return name[1:] if name[:1] == "g" and name[1:] in _ALSO_WITH_G else name


def _shown(text: str) -> str:
    return re.sub(r"[\x00-\x02]", "…", text)


def _awk_runs_kill(args: list[str]) -> bool:
    """True if awk code hands text to a shell and has a kill in a string or variable.

    What the code only compares with something doesn't count.
    """
    if not any(map(_AWK_RUNS_TEXT_RE.search, args)):
        return False
    code = _AWK_COMPARED_RE.sub(" ", "\n".join(args))
    if any(has_kill_word(m[1]) for m in _AWK_STRING_RE.finditer(code)):
        return True
    values = filter(None, map(_AWK_VALUE_RE.fullmatch, args))
    names = {m[1] for m in values if has_kill_word(m[2])}
    # Once is where it gets its value.
    return any(len(re.findall(rf"(?:\b|(?<=-v)){name}\b", code)) > 1 for name in names)


def _substitution(text: str) -> _Part:
    """What `$(text)` stands for, as far as that is known without running it."""
    if _OWN_JOBS_RE.fullmatch(text):
        return _Part("own")
    found = [_LOOKUP_RE.fullmatch(t) for t in text.split("||")]
    if not all(found) or not any(m[1] for m in found if m):
        return _Part("unknown")
    # The folder isn't known, but the name of the program is.
    names = [f"{_UNKNOWN}/{m[1]}" if m[1] else m[2] or "" for m in found if m]
    return _Part("choice", ",".join(names), quoted=True)


def _whole_list(name: str, index: str, quoted: bool) -> _Part:
    return _Part("joined" if index == "*" and quoted else "array", name, quoted)


def _cut_at_glob(text: str) -> str:
    """Unquoted text as an argument: a glob stands for file names that the command doesn't show."""
    glob = _GLOB_RE.search(text)
    return text[: glob.start()] + _UNKNOWN if glob else text


def _after_key(parts: Iterable[_Part]) -> list[_Part]:
    """What follows the `[key]=` of an element."""
    rest = list(parts)
    for k, part in enumerate(rest):
        end = _KEY_END_RE.search(part.value) if part.kind == "text" and not part.quoted else None
        if end:
            return [part._replace(value=part.value[end.end() :]), *rest[k + 1 :]]
    return [_Part("unknown")]


def _with_tail(value: str, tail: str) -> list[str]:
    """What `$NAME[1]` or `$NAME:t` can stand for, in zsh and in bash."""
    in_zsh = _UNKNOWN
    if tail[0] == "[":
        in_zsh = value
    elif tail == ":t":
        in_zsh = _basename(value)
    if value == _OWN or value.isdigit():
        return [in_zsh]  # with the tail as text, as in bash, it is no PID anyway
    return [in_zsh, value + (_UNKNOWN if "$" in tail else tail)]


def _expand_braces(parts: list[_Part]) -> list[_Part]:
    """Expand an unquoted `{a,b}`; anything more complicated counts as unknown."""
    flat = "".join(p.value if p.kind == "text" and not p.quoted else "x" for p in parts)
    start, end = flat.find("{"), flat.rfind("}")
    inside = flat[start:end]
    if start < 0 or not ("," in inside or ".." in inside):
        return parts
    before, _, rest = flat.partition("{")
    options, _, after = rest.partition("}")
    if len(parts) > 1 or "," not in options or any(b in options + after for b in "{}"):
        return [_Part("unknown")]
    return [_Part("text", before), _Part("choice", options), _Part("text", after)]


def _expand_tilde(parts: list[_Part]) -> list[_Part]:
    if not parts or parts[0].kind != "text" or parts[0].quoted or parts[0].value[:1] != "~":
        return parts
    user, slash, rest = parts[0].value.partition("/")
    home = _Part("var", "HOME", quoted=True) if user == "~" else _Part("unknown")
    return [home, _Part("text", slash + rest), *parts[1:]]


def _value_option(option: str, value_options: frozenset[str]) -> tuple[str, str | None] | None:
    """The option in `option` that takes a value, with the value if it is attached.

    Knows bundles: `-nu root` gives ("-u", None), `-n1` gives ("-n", "1"), and unambiguous
    abbreviated GNU `getopt_long` prefixes (`--un` for `--unset`).
    """
    if not option.startswith("-") or len(option) < 2:
        return None
    if option in value_options:
        return option, None
    if option.startswith("--"):
        if (
            "=" not in option
            and len(option) >= 4
            and any(vo.startswith(option) for vo in value_options if vo.startswith("--"))
        ):
            return option, None
        return None
    for k, letter in enumerate(option[1:], start=2):
        if "-" + letter in value_options:
            return "-" + letter, option[k:] or None
    return None


def _drop_options(args: list[str], value_options: frozenset[str]) -> list[str]:
    i = 0
    while i < len(args) and args[i].startswith("-") and len(args[i]) > 1:
        i += 1
        if args[i - 1] == "--":
            break
        found = _value_option(args[i - 1], value_options)
        if found is not None and found[1] is None:
            i += 1
    return args[i:]


_ENV_SPLIT_OPTIONS = _WRAPPERS["env"] | {"-S"}
_ONLY_C = frozenset({"-c"})
_SU_VALUE_AND_CMD = frozenset({"-c", "-s", "-g", "-G", "--shell", "--group", "--supp-group"})
_FLOCK_VALUE_AND_CMD = _WRAPPERS["flock"] | _ONLY_C
# (canonical_flag, min_unambiguous_prefix_len) for GNU/util-linux getopt_long
_ENV_SPLIT_LONG = (("--split-string", 3),)
_ENV_VALUE_LONG = (("--unset", 3), ("--chdir", 3), ("--argv0", 3))
_SU_COMMAND_LONG = (("--command", 3), ("--session-command", 4))
_FLOCK_COMMAND_LONG = (("--command", 5),)
_FLOCK_VALUE_LONG = (("--timeout", 3), ("--wait", 3), ("--conflict-exit-code", 5))


def _extract_long_flag(
    arg: str, rest: list[str], long_flags: tuple[tuple[str, int], ...]
) -> tuple[str | None, int] | None:
    """Match a full or unambiguous GNU `getopt_long` prefix in `long_flags`."""
    if not arg.startswith("--") or len(arg) < 3:
        return None
    opt, sep, val = arg.partition("=")
    for canonical, min_len in long_flags:
        if len(opt) >= min_len and canonical.startswith(opt):
            if sep:
                return val, 0
            return (rest[0], 1) if rest else (None, 0)
    return None


def _env_split_string(args: list[str]) -> str | None:
    """If `env` uses `-S` / `--split-string` after any leading env flags, return its text."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--" or not arg.startswith("-"):
            return None
        if arg == "-":
            i += 1
            continue
        parsed = _extract_long_flag(arg, args[i + 1 :], _ENV_SPLIT_LONG)
        if parsed is not None:
            val, consumed = parsed
            return " ".join([val or "", *args[i + 1 + consumed :]]).strip()
        long_val = _extract_long_flag(arg, args[i + 1 :], _ENV_VALUE_LONG)
        if long_val is not None:
            i += 1 + long_val[1]
            continue
        found = _value_option(arg, _ENV_SPLIT_OPTIONS)
        if found is not None:
            if found[0] == "-S":
                return " ".join([found[1] or "", *args[i + 1 :]]).strip()
            if found[1] is None:
                i += 1
        i += 1
    return None


def _su_commands(args: list[str]) -> list[str]:
    """Return all `-c` / `--command` / `--session-command` script texts passed to `su`."""
    texts: list[str] = []
    after_double_dash = False
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--" and not after_double_dash:
            after_double_dash = True
            continue
        if not arg.startswith("-") or len(arg) < 2:
            continue
        if not after_double_dash:
            parsed = _extract_long_flag(arg, args[i:], _SU_COMMAND_LONG)
            if parsed is not None:
                text, consumed = parsed
                if text is not None:
                    texts.append(text)
                i += consumed
                continue
        opt_table = _ONLY_C if after_double_dash else _SU_VALUE_AND_CMD
        found = _value_option(arg, opt_table)
        if found is not None:
            if found[0] == "-c":
                if found[1] is not None:
                    texts.append(found[1])
                elif i < len(args):
                    texts.append(args[i])
                    i += 1
            elif found[1] is None:
                i += 1
    return texts


def _unwrap_flock(args: list[str]) -> tuple[list[str] | None, list[str]]:
    """Unwrap `flock` options and lockfile into `(cmd_scripts, [])` or `(None, argv)`."""
    i = 0
    dropped_lockfile = False
    cmd_texts: list[str] = []
    saw_cmd_flag = False
    while i < len(args):
        arg = args[i]
        if not arg.startswith("-") or len(arg) == 1:
            if not dropped_lockfile:
                dropped_lockfile = True
                i += 1
                continue
            if saw_cmd_flag:
                i += 1
                continue
            break
        i += 1
        if arg == "--":
            if not dropped_lockfile:
                i += 1  # drop lockfile after `--`
            break
        parsed = _extract_long_flag(arg, args[i:], _FLOCK_COMMAND_LONG)
        if parsed is not None:
            saw_cmd_flag = True
            text, consumed = parsed
            if text is not None:
                cmd_texts.append(text)
            i += consumed
            continue
        long_val = _extract_long_flag(arg, args[i:], _FLOCK_VALUE_LONG)
        if long_val is not None:
            i += long_val[1]
            continue
        found = _value_option(arg, _FLOCK_VALUE_AND_CMD)
        if found is not None:
            if found[0] == "-c":
                saw_cmd_flag = True
                if found[1] is not None:
                    cmd_texts.append(found[1])
                elif i < len(args):
                    cmd_texts.append(args[i])
                    i += 1
            elif found[1] is None:
                i += 1
    if saw_cmd_flag:
        return cmd_texts, []
    return None, args[i:]


def _unwrap(name: str, args: list[str]) -> list[str]:
    """Drop a wrapper's own options and arguments."""
    if name == "command" and args and re.fullmatch(r"-p?[vV]", args[0]):
        return []  # only looks the name up
    args = _drop_options(args, _WRAPPERS[name])
    if name == "env" and args[:1] == ["-"]:
        args = args[1:]
    if name in ("env", "sudo", "doas"):
        while args and _ASSIGN_RE.match(args[0]):
            args = args[1:]
    if name == "timeout" or (name == "rtk" and args[:1] == ["proxy"]):
        args = args[1:]
    return args


def _after_unknown_words(wrapper: str, args: list[str]) -> list[str]:
    """The command in `timeout $OPTIONS 5 kill 1`, where the words before it aren't known."""
    argv = list(itertools.dropwhile(_WRAPPER_WORD_RE.fullmatch, args))
    # After other wrappers the unknown word is rather a program: `sudo "$DOCKER" kill web`.
    if (
        wrapper not in ("env", "flock", "nice", "timeout")
        and argv[:1] == ["kill"]
        and not any(map(str.isdigit, argv))
    ):
        return []
    return argv


def _unwrap_xargs(args: list[str], given: str) -> list[str]:
    """The command xargs runs, with `given` where it puts its input."""
    replace = None
    while args and args[0].startswith("-") and len(args[0]) > 1:
        option, args = args[0], args[1:]
        if option == "--":
            break
        found = _value_option(option, _XARGS_VALUE_OPTIONS)
        if option.startswith(("-i", "--replace")):
            replace = option.removeprefix("-i").removeprefix("--replace").removeprefix("=") or "{}"
        elif found is not None:
            flag, value = found
            if value is None:
                value, args = "".join(args[:1]), args[1:]
            if flag in ("-I", "-J"):
                replace = value
    if replace:
        return [a.replace(replace, given) for a in args]
    return [*args, given] if args else []


# ── Reading the arguments of kill, pkill and killall ──

_SIGNAL_NAMES = frozenset(s.name.removeprefix("SIG") for s in signal.Signals)


def _is_signal(text: str) -> bool:
    name = text.upper().removeprefix("SIG")
    return (
        text.isdigit()
        or name in _SIGNAL_NAMES
        or re.fullmatch(r"RTM(?:IN|AX)(?:[-+]\d+)?", name) is not None
    )


def _parse_kill(args: list[str], call: KillCall) -> None:
    if args and re.fullmatch(r"-(?:l.*|[LV])|--(?:list|table|version|help)\b.*", args[0]):
        return
    signals: list[str] = []
    targets: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            targets += args[i + 1 :]
            break
        if arg in ("-s", "-n", "--signal"):
            signals += args[i + 1 : i + 2]
            i += 2
            continue
        if not arg.startswith("-") or len(arg) == 1:
            targets += args[i:]
            break
        # The first `-N` is a signal, any later one a process group. After signal 0 a
        # small number may still be meant as a signal, so that isn't a mere check.
        is_group = bool(signals) and (arg[1:2] in (_UNKNOWN, _OWN) or arg[1:].isdigit())
        if signals == ["0"] and arg[1:].isdigit() and int(arg[1:]) <= 64:
            is_group = False
        if is_group:
            targets.append(arg)
        else:
            signals.append(arg.removeprefix("--signal=").removeprefix("-"))
        i += 1

    if signals == ["0"]:
        return  # signal 0 only checks that the process exists
    if len(args) == 1:
        # A lone `-N` is a process group to some kill programs, and `-1` is every process.
        number = args[0][1:]
        if number.startswith(_UNKNOWN) or (number.isdigit() and not 2 <= int(number) <= 64):
            targets = args
    for target in targets:
        # `P=""` before `P=$!` gives an empty target or a bare `-`, and zsh allows `{ kill 5 }`.
        if target in (_OWN, "-" + _OWN, "", "-", "}") or target.startswith("%"):
            continue
        if re.fullmatch(r"-0*1", target, re.ASCII):
            call.everyone = True
        elif re.fullmatch(r"-\d{1,18}", target, re.ASCII) and int(target):
            call.groups.append(-int(target))
        elif re.fullmatch(r"-?\d{1,18}", target, re.ASCII):
            call.pids.append(abs(int(target)))
        else:
            call.unclear = True


_LONG_FILTERS = ("--euid", "--uid", "--pgroup", "--group", "--session", "--terminal")
_PKILL_ORDER_ADVICE = (
    "The pkill of macOS takes everything after the first pattern as more patterns, also "
    "`-9` and other options. Put the options first, as in `pkill -9 -f <pattern>`."
)
_PGREP_LONG = frozenset({"--full", "--exact", "--inverse", "--ignore-case"})
# Options that narrow the match down or change nothing about it. Without them the list can
# only get longer, which is the safe side. For -n and -o that is needed: which process is the
# newest can change before the command runs.
_PKILL_IGNORED = frozenset("IaceqlLnoHA")
_PKILL_IGNORED_LONG = frozenset(
    {"--newest", "--oldest", "--echo", "--count", "--ignore-ancestors", "--require-handler"}
)
_PKILL_IGNORED_WITH_VALUE = frozenset({"--older", "--runstates", "--queue", "--cgroup", "--env"})


def _parse_pkill(args: list[str], call: KillCall) -> None:
    """Turn pkill arguments into the pgrep arguments that list the same processes."""
    search: list[str] = []
    signals: list[str] = []
    selects = False
    any_newest = False  # -n or -o, which need no pattern
    own_parent = False
    other_parent = False
    inverse = False
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            search += ["--", *args[i:]]
            selects = selects or i < len(args)
            break
        if not arg.startswith("-") or len(arg) == 1:
            selects = True
            if sys.platform != "darwin":
                search.append(arg)
                continue
            if any(re.match("-.", a) for a in args[i:]):
                # The macOS pkill would take `-9` in `pkill -f foo -9` as one more pattern
                # and hit everything that has "-9" in its arguments.
                call.unclear = True
                call.advice = _PKILL_ORDER_ADVICE
                return
            search += args[i - 1 :]
            break
        elif arg.startswith("--"):
            if arg == "--signal":
                signals += args[i : i + 1]
                i += 1
            elif arg.startswith("--signal="):
                signals.append(arg.split("=", 1)[1])
            elif arg.split("=", 1)[0] in _LONG_FILTERS:
                call.filtered = True
                return
            elif arg in ("--help", "--version"):
                return
            elif arg in _PGREP_LONG:
                inverse = inverse or arg == "--inverse"
                search.append(arg)
            elif arg in _PKILL_IGNORED_LONG:
                any_newest = any_newest or arg in ("--newest", "--oldest")
            elif arg.split("=", 1)[0] in _PKILL_IGNORED_WITH_VALUE:
                selects = True
                i += "=" not in arg
            else:
                call.unclear = True
                return
        elif _is_signal(arg[1:]) or arg[1:] == _UNKNOWN:
            signals.append(arg[1:])
        else:
            for k, letter in enumerate(arg[1:], start=2):
                any_newest = any_newest or letter in "no"
                if letter in "uUgGst":
                    call.filtered = True
                    return
                if letter == "P":
                    parent = arg[k:] or "".join(args[i : i + 1])
                    i += 0 if arg[k:] else 1
                    if parent in (_OWN, ""):
                        own_parent = True
                    else:
                        other_parent = True
                        search += ["-P", parent]
                        selects = True
                    break
                if letter in "Or" or (letter == "q" and sys.platform != "darwin"):
                    selects = True
                    i += 0 if arg[k:] else 1
                    break
                if letter in "fivx" or (letter == "a" and sys.platform == "darwin"):
                    inverse = inverse or letter == "v"
                    search.append("-" + letter)
                elif letter not in _PKILL_IGNORED:
                    call.unclear = True
                    return
    if signals == ["0"]:
        return
    if own_parent:
        if inverse:
            call.unclear = True
            return
        if not other_parent:
            return  # children of a job of this command, or a usage error
    if not selects:
        call.filtered = any_newest
        return
    if any(_UNKNOWN in a or _OWN in a for a in search):
        call.unclear = True
    else:
        call.searches.append(tuple(search))


def _parse_killall(args: list[str], call: KillCall) -> None:
    names: list[str] = []
    signals: list[str] = []
    is_regex = False
    options: list[str] = []
    if sys.platform == "darwin":
        options.append("-a")  # killall can hit its own ancestors; pgrep skips them otherwise
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            names += args[i:]
            break
        if not arg.startswith("-") or len(arg) == 1:
            names.append(arg)
            if sys.platform == "darwin":
                names += args[i:]  # its killall takes no options after a name
                break
        elif re.fullmatch(r"-l|-V|-h|-help|--(?:list|version|help)", arg):
            return
        elif arg in ("-s", "--signal"):
            # `-s NAME` is a signal on Linux; on macOS a bare -s only shows what would happen.
            if i < len(args) and _is_signal(args[i]):
                signals.append(args[i])
                i += 1
        elif arg.startswith("--signal="):
            signals.append(arg.split("=", 1)[1])
        elif _is_signal(arg[1:]):
            signals.append(arg[1:])
        elif arg == "-c":
            names += args[i : i + 1]
            i += 1
        elif arg in ("--regexp", "--exact", "--ignore-case", "--quiet", "--verbose", "--wait"):
            is_regex = is_regex or arg == "--regexp"
            if arg == "--ignore-case":
                options.append("-i")
        elif arg in ("-o", "-y", "--older-than", "--younger-than"):
            i += 1  # only narrows the match down
        elif re.fullmatch(r"-[demvqzIirw]+", arg):
            is_regex = is_regex or "m" in arg or "r" in arg
            # Ignores case on Linux. On macOS it only asks before each kill, and there a wider
            # search is the safe side.
            if "I" in arg:
                options.append("-i")
        elif re.match(r"-[utgnZ]|--(?:user|process-group|ns|context)\b", arg):
            call.filtered = True
            return
        else:
            call.unclear = True
            return
    if signals == ["0"]:
        return
    for name in names:
        if _UNKNOWN in name or _OWN in name:
            call.unclear = True
            continue
        # Process lists cut names off at 15 characters.
        pattern = (
            name if is_regex else re.sub(r"([][.^$*+?(){}|\\])", r"\\\1", _basename(name)[:15])
        )
        exact = () if is_regex or len(_basename(name)) >= 15 else ("-x",)
        call.searches.append((*options, *exact, "--", pattern))


_PARSERS: dict[str, Callable[[list[str], KillCall], None]] = {
    "kill": _parse_kill,
    "pkill": _parse_pkill,
    "killall": _parse_killall,
}


def find_kills(command: str) -> list[KillCall]:
    """List every kill/pkill/killall the command runs, as far as its text shows."""
    text = re.sub(r"[\x00-\x02]", "?", command)
    known = _Facts()
    unstable: set[str] = set()
    settled = False
    try:
        for attempt in range(_MAX_ROUNDS):
            scan = _Scan(known, unstable, settled)
            _Reader(text, scan).read_all()
            if scan.found == known and scan.runs_other_code and not settled:
                settled = True
                continue
            if scan.found == known:
                calls = list(scan.calls.values())
                for call in calls:
                    call.detached = known.runs_background
                return calls
            if attempt >= _ROUNDS_TO_SETTLE:
                unstable |= scan.found.changed_names(known)
            known = scan.found
    except (_TooComplexError, RecursionError):
        pass
    return [KillCall(text[:200], unclear=True)]


# ── Whose process is it ──


class Process(NamedTuple):
    ppid: int
    pgid: int
    name: str


class StartInfo(NamedTuple):
    """What a process was started with."""

    exe: str
    argv: tuple[str, ...]
    session_ids: tuple[str, ...]  # values of CLAUDE_CODE_SESSION_ID


def _start_info(exe: bytes, argv: Iterable[bytes], env: Iterable[bytes]) -> StartInfo:
    ids = [e.removeprefix(SESSION_MARKER) for e in env if e.startswith(SESSION_MARKER)]
    return StartInfo(
        exe.decode(errors="replace"),
        tuple(a.decode(errors="replace") for a in argv),
        tuple(i.decode(errors="replace") for i in ids),
    )


def _read_darwin(pid: int) -> StartInfo | None:
    libc = ctypes.CDLL(None)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    buffer = ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX"))
    size = ctypes.c_size_t(len(buffer))
    if libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        return None
    return _parse_procargs(buffer.raw[: size.value])


def _parse_procargs(data: bytes) -> StartInfo:
    """Read what KERN_PROCARGS2 returns.

    That is int argc, program path, NUL padding, argc arguments, then the environment up to
    an empty string. The environment is missing for Apple's own programs. A program that
    sets its own title (npm, Next.js) leaves NULs between that title and the environment.
    """
    argc = int.from_bytes(data[:4], sys.byteorder)
    exe, _, rest = data[4:].partition(b"\0")
    strings = rest.lstrip(b"\0").split(b"\0")
    after_padding = itertools.dropwhile(lambda string: not string, strings[argc:])
    return _start_info(exe, strings[:argc], itertools.takewhile(bool, after_padding))


def _read_linux(pid: int) -> StartInfo | None:
    def strings(name: str) -> list[bytes]:
        with open(f"/proc/{pid}/{name}", "rb") as f:
            return f.read().split(b"\0")[:-1]

    argv = strings("cmdline")
    try:
        return _start_info(os.readlink(f"/proc/{pid}/exe").encode(), argv, strings("environ"))
    except OSError:
        return _start_info(b"", argv, ())


def read_start_info(pid: int) -> StartInfo | None:
    """Program, arguments and session marker of a process, or None if unreadable."""
    try:
        return _read_darwin(pid) if sys.platform == "darwin" else _read_linux(pid)
    except (OSError, ValueError):
        return None


def list_processes() -> dict[int, Process]:
    """The running processes by PID; empty if `ps` fails."""
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pgid=,comm="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_PROCESS_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {}
    if result.returncode != 0:
        return {}
    processes = {}
    for line in result.stdout.splitlines():
        columns = line.split(None, 3)
        if len(columns) == 4:
            try:
                pid, ppid, pgid = (int(c) for c in columns[:3])
            except ValueError:
                continue
            processes[pid] = Process(ppid, pgid, columns[3])
    return processes


# Started once and then used by every session, whichever one happened to start them.
_SHARED_HELPERS_RE = re.compile(
    r"(?:gpg-agent|dirmngr|keyboxd|scdaemon|ssh-agent|tmux|screen|zellij|adb|dockerd|containerd"
    r"|com\.docker|docker desktop|docker-docklet|colima|limactl|watchman|gradle"
    r"|podman|gvproxy|vfkit|bazel|buck2d|pm2|sccache|ollama|orbstack|itermserver|ssh:)(?![a-z])",
    re.IGNORECASE,
)
_CLAUDE_OR_T3_RE = re.compile(r"(?:claude|t3)(?![a-z0-9])|t3code", re.IGNORECASE)
_CLAUDE_T3_OR_SHARED_PATH_RE = re.compile(
    r"/claude/versions/|/\.t3/runtime/|(?:^|/)Applications/.*\.app/Contents/MacOS/|@anthropic-ai/claude"
    r"|/nx/src/daemon/"
)
# An MCP server with a port: a word whose last path part has a part "mcp", and an option
# or configuration file for a port.
_MCP_RE = re.compile(r"(?<![a-z0-9])mcp(?![a-z0-9])", re.IGNORECASE)
_LISTENS_RE = re.compile(r"\s--(?:port|transport|http)\b|\.mcp\.json(?!\S)")
_INTERPRETERS = frozenset({"node", "bun", "deno", "java"})
_SHARED_JVM_RE = re.compile(r"GradleDaemon|KotlinCompileDaemon|org\.mvndaemon")


_CLAUDE_SCRIPT_RE = re.compile(
    r"(?:^|/)(?:claude(?:\.[cm]?js)?|@anthropic-ai/claude[^/]*/.+|claude(?:-code)?/cli\.[cm]?js|claude/versions/[^/]+)$",
    re.IGNORECASE,
)
_INTERPRETER_VALUE_FLAGS = frozenset(
    {
        "-r",
        "--require",
        "--import",
        "--loader",
        "--experimental-loader",
        "-C",
        "--conditions",
        "--max-old-space-size",
        "--env-file",
        "--preload",
        "--cwd",
        "--config",
    }
)


def _interpreter_script(argv: tuple[str, ...]) -> str:
    """Return the script path argument of a node/bun invocation, skipping runtime flags."""
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            return argv[i + 1] if i + 1 < len(argv) else ""
        if arg in ("-e", "--eval", "-p", "--print"):
            return ""
        if arg in _INTERPRETER_VALUE_FLAGS:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg
    return ""


class Session:
    """Tells which processes belong to one Claude Code session."""

    def __init__(
        self,
        session_id: str | None,
        processes: Mapping[int, Process],
        *,
        own_pid: int,
        read_info: Callable[[int], StartInfo | None] = read_start_info,
    ) -> None:
        self.session_id = session_id
        self.processes = processes
        self.read_info = read_info
        self.claude_pid = next((p for p in self.lineage(own_pid) if self._runs_claude(p)), None)

    def lineage(self, pid: int) -> list[int]:
        """The process and its ancestors, nearest first, without PID 1.

        Empty when the process or one of its ancestors isn't in the list, or when the
        ancestors go round in a circle.
        """
        chain: list[int] = []
        for _ in range(len(self.processes) + 1):
            if pid <= 1:
                return chain
            if pid not in self.processes:
                return []
            chain.append(pid)
            pid = self.processes[pid].ppid
        return []

    def _runs_claude(self, pid: int) -> bool:
        name = _basename(self.processes[pid].name)
        if name == "claude" or "/claude/versions/" in self.processes[pid].name:
            return True
        info = self.read_info(pid) if name in ("node", "bun") else None
        if info is None:
            return False
        script = _interpreter_script(info.argv)
        return bool(script and _CLAUDE_SCRIPT_RE.search(script))

    def _is_shared(self, pid: int) -> bool:
        """True for Claude Code, T3 and helpers that serve more than one session."""
        info = self.read_info(pid)
        paths = [self.processes[pid].name]
        if info is not None:
            if "daemon" in info.argv[1:]:  # `op daemon`, `sbx daemon start`, `turbo daemon`
                return True
            text = " ".join(info.argv)
            if _LISTENS_RE.search(text) and any(
                _MCP_RE.search(_basename(word)) for word in text.split()
            ):
                return True
            paths += [info.exe, *info.argv[:1]]
        # The whole text too: a title such as "PM2 v5: daemon (/home/u/.pm2)" is no path.
        names = {n.lstrip("-") for p in paths for n in (p, _basename(p))}
        if names & _INTERPRETERS and info is not None:
            if _SHARED_JVM_RE.search(" ".join(info.argv)):
                return True
            script = next((a for a in info.argv[1:] if not a.startswith("-")), "")
            paths.append(script)
            names.add(_basename(script))
        return any(_CLAUDE_T3_OR_SHARED_PATH_RE.search(p) for p in paths) or any(
            _CLAUDE_OR_T3_RE.match(n) or _SHARED_HELPERS_RE.match(n) for n in names
        )

    def owns(self, pid: int) -> bool:
        """True only if this session certainly started the process.

        That is a descendant of the session's `claude`, or a process whose start
        environment names exactly this session, unless it is a shared program or runs below one.
        """
        chain = self.lineage(pid)
        if not chain or pid == self.claude_pid:
            return False
        if self.claude_pid in chain:
            return True
        info = self.read_info(pid)
        if not self.session_id or info is None or set(info.session_ids) != {self.session_id}:
            return False
        return not any(self._is_shared(p) for p in chain)

    def group_members(self, pgid: int) -> list[int]:
        return [pid for pid, p in self.processes.items() if p.pgid == pgid]

    def owns_group(self, pgid: int) -> bool:
        members = self.group_members(pgid)
        return bool(members) and all(self.owns(pid) for pid in members)

    def describe(self, pid: int) -> str:
        if pid == 0:
            return "PID 0 (every process in the calling shell's group)"
        if pid not in self.processes:
            return f"PID {pid} (not running)"
        info = self.read_info(pid)
        # A program can write a title over its arguments that is so long that parts of its
        # environment follow it here.
        argv = [re.sub(r"(?s)^([A-Za-z_]\w*=).*", r"\1...", a) for a in info.argv] if info else []
        text = " ".join(argv) or self.processes[pid].name
        text = "".join(c if c.isprintable() else " " for c in text)
        return f"PID {pid} ({text[:100] + '...' if len(text) > 100 else text})"

    def describe_all(self, pids: list[int]) -> str:
        shown = ", ".join(map(self.describe, pids[:5]))
        return f"{shown}, and {len(pids) - 5} more" if len(pids) > 5 else shown


def _pgrep(args: tuple[str, ...]) -> list[int] | None:
    """PIDs that match, or None if that can't be found out."""
    try:
        result = subprocess.run(
            ["pgrep", *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_PROCESS_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    if result.returncode not in (0, 1):  # negative if a signal ended it
        return None
    return [int(line) for line in result.stdout.split() if line.isdigit()]


# ── Decisions ──

_CANT_LIST = "Can't list the processes that this would kill."


class Decision(NamedTuple):
    action: str  # "ask" or "block"
    rule: str
    message: str
    text: str


def _unclear_message(call: KillCall) -> str:
    glob_advice = ""
    if _GLOB_RE.search(call.text) and re.search(r"pkill|killall", call.text):
        glob_advice = " Put a name pattern with `*`, `?` or `[` in quotes."
    return (
        f"Can't tell from the command which process this kills: `{call.text[:120]}`. "
        f"{call.advice}{' ' if call.advice else ''}"
        "Look up the PID first (for example `ps -axo pid,args | grep '[n]ame'` or "
        "`lsof -ti :<port>`), check that it is the process you mean, then run `kill <number>` "
        "with the number written out. To stop something that the same command starts, use "
        "`kill $!` (`$last_pid` in fish). Shell variables don't carry over from earlier "
        "commands, and a sourced file or `eval` can change them."
        f"{glob_advice}"
    )


def _ask_reason(
    call: KillCall, session: Session, search: Callable[[tuple[str, ...]], list[int] | None]
) -> str | None:
    """Why the user has to decide about this call, or None if all targets are ours."""
    if call.everyone:
        return "kill -1 signals every process of this user, including Claude Code itself."
    if call.filtered:
        return "This selects processes by something other than a name or PID, such as their user."
    pids = list(call.pids)
    for arguments in call.searches:
        # pgrep and pkill on macOS leave out their own ancestors. A background job can lose
        # its ancestors before its pkill runs, and then T3 and `claude` can be hit.
        if call.detached and sys.platform == "darwin" and "-a" not in arguments:
            arguments = ("-a", *arguments)
        found = search(arguments)
        if found is None:
            return _CANT_LIST
        pids += found
    pids = list(dict.fromkeys(pids))
    groups = list(dict.fromkeys(call.groups))
    if len(pids) + len(groups) > _MAX_TARGETS:
        return f"This targets {len(pids) + len(groups)} processes, too many to check one by one."

    ours = [p for p in pids if session.owns(p)]
    others = [p for p in pids if p not in ours]
    foreign_groups = [g for g in groups if not session.owns_group(g)]
    if not others and not foreign_groups:
        return None
    lines = ["This targets processes that aren't known to belong to this Claude session."]
    if ours:
        lines.append("  This session's: " + session.describe_all(ours))
    if others:
        lines.append("  Not this session's: " + session.describe_all(others))
    for group in foreign_groups[:5]:
        shown = session.describe_all(session.group_members(group)) or "no running process"
        lines.append(f"  Process group {group}: {shown}")
    if call.searches:
        lines.append("  Approving signals ALL matching processes.")
    return "\n".join(lines)


def review(
    command: str, session_id: str | None, *, skip: Callable[[str], bool] = lambda _: False
) -> list[Decision]:
    """Decide about every kill in the command. An empty list means there is no objection.

    `skip` gets the text of one kill command and says whether another rule covers it.
    """
    calls = [c for c in find_kills(command) if not skip(c.text)]
    for call in calls:
        if call.unclear:
            return [Decision("block", BLOCK_RULE, _unclear_message(call), call.text)]
    calls = [c for c in calls if c.everyone or c.filtered or c.pids or c.groups or c.searches]
    problem = None  # why nothing can be looked up
    processes: dict[int, Process] = {}
    if len({search for call in calls for search in call.searches}) > _MAX_SEARCHES:
        problem = "This has too many different pkill or killall searches to check one by one."
    elif any(call.pids or call.groups or call.searches for call in calls):
        processes = list_processes()
        problem = None if processes else _CANT_LIST
    session = Session(session_id, processes, own_pid=os.getpid())
    failed = False

    @functools.cache
    def search(arguments: tuple[str, ...]) -> list[int] | None:
        nonlocal failed
        found = None if failed else _pgrep(arguments)  # don't wait for a stuck pgrep twice
        failed = found is None
        return found

    decisions: dict[tuple[str, str], Decision] = {}
    for call in calls:
        broad = call.everyone or call.filtered
        reason = problem if problem and not broad else _ask_reason(call, session, search)
        if reason is not None:
            decisions.setdefault((call.text, reason), Decision("ask", ASK_RULE, reason, call.text))
    return list(decisions.values())
