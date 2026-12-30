"""The state that survives a container, when an operator asks for it.

STATE_DIR names a directory mounted for the purpose. claudebox.sh mounts one and
sets it when the env file says PERSIST=1.
FileStateStore keeps the decision core's records there, and SessionFiles a copy
of each session's own file. The two only work together: a fingerprint without
the session behind it would tell a session that has never read a PR that it had.

A review pass runs as the same user with its permissions bypassed, so everything
read back is untrusted. Only those two kinds of file are read, a path is never
taken from the state file, no symlink is followed, and anything that doesn't
validate is refused whole. See docs/superpowers/specs/2026-12-30-persisted-state-
design.md for what that leaves.

Standard library only, and only the main thread may call it.
"""

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

import config_load
import personas as personas_mod
import signals as signals_mod
from common import ConfigError, Pair, log
from state import MemoryStateStore

VERSION = 1
# Names nothing else uses. The store deletes what it doesn't know under
# SESSIONS_NAME, and ~/.codex and ~/.dsh both have a folder called "sessions".
STATE_NAME = "claudebox-state.json"
REJECTED_NAME = "claudebox-state.json.rejected"
SESSIONS_NAME = "claudebox-sessions"
_OURS = {STATE_NAME, STATE_NAME + ".tmp", REJECTED_NAME, SESSIONS_NAME}
# What turns up in a directory without anybody meaning it to.
_IGNORED = {".DS_Store", ".gitignore"}

MAX_STATE_BYTES = 16 * 1024 * 1024
MAX_SESSION_BYTES = 100 * 1024 * 1024
# How long a PR may be missing from the candidates before it is forgotten.
FORGET_AFTER_SECONDS = 3 * 24 * 3600

_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
# What a mounted PERSONA_DIR or a branch name may hold: anything printable.
_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,255}")
_BRANCH = re.compile(r"[^\x00-\x1f\x7f]{0,1000}")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{7,64}")
_SHORT_OID = re.compile(r"(?:[0-9a-f]{7,64})?")
_STAMP = re.compile(r"[ -~]{0,200}")
_HASH = re.compile(r"[0-9a-f]{64}")
_FOLDER = re.compile(r"[A-Za-z0-9._-]{1,255}")


class Refused(Exception):
    """The state file can't be used. The message says why, for the log."""


# --- Files, without ever following a link ------------------------------------

def _is_dir(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_file(path: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _read(path: str, cap: int) -> bytes:
    """A regular file's bytes. O_NONBLOCK so a planted fifo can't hang us."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path)
        data = fh.read(cap + 1)
    if len(data) > cap:
        raise OSError(errno.EFBIG, f"larger than {cap} bytes", path)
    return data


def _write(path: str, data: bytes) -> None:
    """Replace path with data, so a kill leaves the old file or the new one."""
    tmp = path + ".tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _make_dirs(base: str, parts: Iterable[str]) -> str:
    if not _is_dir(base):
        raise OSError(errno.ENOTDIR, "not a directory", base)
    path = base
    for part in parts:
        path = os.path.join(path, part)
        if not _is_dir(path):
            os.mkdir(path, 0o700)  # raises on a link or a file in the way
    return path


def _folders(path: str) -> List[str]:
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return []
    return [n for n in names if _FOLDER.fullmatch(n) and _is_dir(os.path.join(path, n))]


class SessionFiles:
    """Copies of the agents' session files, in and out of the state directory.

    The layout under `store` is the agent's own, so a file goes back where it
    came from. What counts as a session file is decided by name here and nowhere
    else.
    """

    def __init__(self, agent: str, root: str, store: str):
        self.agent = agent
        self.root = root
        self.store = store

    @staticmethod
    def root_for(agent: str, env) -> str:
        home = env.get("HOME", "")
        if agent == "dsh":
            return os.path.join(env.get("DSH_HOME") or os.path.join(home, ".dsh"), "sessions")
        if agent == "codex":
            return os.path.join(env.get("CODEX_HOME") or os.path.join(home, ".codex"), "sessions")
        return os.path.join(home, ".claude", "projects")

    def session_of(self, parts: Tuple[str, ...]) -> Optional[str]:
        """The session a path below the root belongs to, or None for any other file."""
        name = parts[-1]
        if self.agent == "dsh":
            # session.lock is the running process's own, and stays behind.
            ok = len(parts) == 3 and re.fullmatch(r"session\.[\w.]+", name) \
                and not name.endswith((".lock", ".tmp"))
            sid = parts[1] if ok else ""
        elif self.agent == "codex":
            m = re.fullmatch(r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-(.+)\.jsonl", name)
            ok = len(parts) == 4 and m and all(p.isdigit() for p in parts[:3])
            sid = m.group(1) if ok and m else ""
        else:
            ok = len(parts) == 2 and name.endswith(".jsonl")
            sid = name[:-len(".jsonl")] if ok else ""
        return sid if _SESSION_ID.fullmatch(sid) else None

    def _find(self, base: str, sid: str) -> List[Tuple[str, ...]]:
        """This session's files under base. Looks only where they can be, since
        ~/.claude/projects may be the operator's own and hold thousands."""
        if not (_SESSION_ID.fullmatch(sid) and _is_dir(base)):
            return []
        found: List[Tuple[str, ...]] = []
        if self.agent == "codex":
            for y in _folders(base):
                for m in _folders(os.path.join(base, y)):
                    for d in _folders(os.path.join(base, y, m)):
                        found += [(y, m, d, n) for n in os.listdir(os.path.join(base, y, m, d))]
        elif self.agent == "dsh":
            for folder in _folders(base):
                here = os.path.join(base, folder, sid)
                if _is_dir(here):
                    found += [(folder, sid, n) for n in os.listdir(here)]
        else:
            found = [(folder, sid + ".jsonl") for folder in _folders(base)]
        return sorted(p for p in found
                      if self.session_of(p) == sid and _is_file(os.path.join(base, *p)))

    def save(self, sid: str) -> bool:
        """Copy a session into the store. False when there is nothing usable."""
        paths = self._find(self.root, sid)
        try:
            contents = [_read(os.path.join(self.root, *p), MAX_SESSION_BYTES) for p in paths]
        except OSError as exc:
            log(f"WARN: session {sid} will not survive a restart: {exc}")
            return False
        for parts, data in zip(paths, contents):
            folder = _make_dirs(self.store, parts[:-1])
            _write(os.path.join(folder, parts[-1]), data)
        return bool(paths)

    def restore(self, sid: str) -> bool:
        """Put a session back where its agent looks. False when there is no
        usable copy. Raises OSError when the agent's side can't be written.

        The agent may have a file for it already: Claude Code's folder is not
        wiped at startup, and --export-sessions or --mount-claude bring the
        operator's. After a kill that file ends in half a turn, so the kept copy
        goes in its place. The other is set aside rather than lost, since on a
        mounted folder it could hold something of the operator's.
        """
        paths = self._find(self.store, sid)
        try:
            contents = [_read(os.path.join(self.store, *p), MAX_SESSION_BYTES) for p in paths]
        except OSError as exc:
            log(f"WARN: could not read the kept copy of session {sid}: {exc}")
            return False
        for parts, data in zip(paths, contents):
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            path = os.path.join(_make_dirs(self.root, parts[:-1]), parts[-1])
            if os.path.lexists(path):
                try:
                    if _read(path, MAX_SESSION_BYTES) == data:
                        continue
                except OSError:
                    pass  # whatever it is, it is not the kept copy
                os.replace(path, path + ".interrupted")
            _write(path, data)
        return bool(paths)

    def prune(self, keep: Set[str]) -> None:
        """Delete everything in the store but the files of the sessions in keep."""
        if not _is_dir(self.store):
            # os.walk would follow a link here, whatever followlinks says.
            raise OSError(errno.ENOTDIR, "not a directory", self.store)
        for here, dirs, names in os.walk(self.store, topdown=False, followlinks=False):
            rel = os.path.relpath(here, self.store)
            above = () if rel == "." else tuple(rel.split(os.sep))
            for name in names + [d for d in dirs if os.path.islink(os.path.join(here, d))]:
                path = os.path.join(here, name)
                if not (_is_file(path) and self.session_of(above + (name,)) in keep):
                    os.unlink(path)
            if above:
                try:
                    os.rmdir(here)
                except OSError:
                    pass  # not empty


# --- Records to JSON and back -------------------------------------------------

_SIGNAL_FIELDS = {
    "head_oid": _OID, "mode": re.compile(r"code|plan"), "newest_human": _STAMP,
    "own_head": _SHORT_OID, "own_head_since": _STAMP, "own_finished": _SHORT_OID,
    "base_ref": _BRANCH,
}


def _signal_out(sig: Optional["signals_mod.Signal"]) -> Optional[Dict[str, str]]:
    return None if sig is None else {k: getattr(sig, k) for k in _SIGNAL_FIELDS}


def _keys(value: Any, keys: Iterable[str], what: str) -> Dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise Refused(f"{what} does not have the expected fields")
    return value


def _text(value: Any, pattern: "re.Pattern[str]", what: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Refused(f"{what} is not valid")
    return value


def _count(value: Any, what: str, least: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not least <= value < 2**53:
        raise Refused(f"{what} is not valid")
    return value


def _time(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or value < 0:
        raise Refused(f"{what} is not valid")
    return float(value)


def _list(value: Any, what: str) -> List[Any]:
    if not isinstance(value, list):
        raise Refused(f"{what} is not a list")
    return value


def _signal_in(value: Any, what: str) -> Optional["signals_mod.Signal"]:
    if value is None:
        return None
    _keys(value, _SIGNAL_FIELDS, what)
    return signals_mod.Signal(**{
        k: _text(value[k], pattern, f"{what}'s {k}") for k, pattern in _SIGNAL_FIELDS.items()})


def _pair_in(pr: Any, mode: Any, persona: Any) -> Pair:
    number = _count(pr, "a PR number", 1)
    if mode not in personas_mod.REVIEW_MODES:
        raise Refused("a review mode is not valid")
    return Pair(number, mode, _text(persona, _NAME, "a persona name"))


_TOP = ("version", "identity", "personas", "started_at", "pairs", "prs", "owed", "cut_group")
_PAIR = ("pr", "mode", "persona", "session", "session_used", "passes", "rounds", "reviewed",
         "reviewed_at", "recalled")
_PR = ("pr", "seen", "held", "last")


class FileStateStore(MemoryStateStore):
    """MemoryStateStore, written to STATE_DIR as it changes.

    `identity` is what has to be the same for the old records to mean anything.
    `prompts` is every persona's text by (mode, persona). `keeps_prompt` says
    the agent resumes a session with the text it began with.
    """

    survives_restart = True

    def __init__(
        self,
        directory: str,
        identity: Dict[str, str],
        prompts: Dict[Tuple[str, str], str],
        files: SessionFiles,
        keeps_prompt: bool,
        clock: Callable[[], float] = time.time,
    ):
        super().__init__()
        self.directory = directory
        self.identity = dict(identity)
        self.files = files
        self.keeps_prompt = keeps_prompt
        self.clock = clock
        self._texts = {
            key: hashlib.sha256(text.encode("utf-8")).hexdigest()
            for key, text in prompts.items()}
        self._last: Dict[int, float] = {}
        self._stored: Set[str] = set()
        self._written: Optional[bytes] = None
        self._pruned: Optional[Set[str]] = None
        self._failing = False
        self._started_at = self._now_stamp()
        self._lock_fd: Optional[int] = None

    def _path(self, name: str) -> str:
        return os.path.join(self.directory, name)

    def _now_stamp(self) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))

    @property
    def started_at(self) -> str:
        return self._started_at

    # --- Startup ---

    def open(self) -> bool:
        """Take the directory and load what is in it. False: it can't be used.

        A directory another container holds is a startup error, because two
        would overwrite each other's records. One that can't be written is not:
        the reviews matter more than the memory of them. One that holds
        somebody else's files is refused too: every pass could read and change
        them.
        """
        try:
            others = set(os.listdir(self.directory)) - _OURS - _IGNORED
            if others:
                raise ConfigError(
                    f"the state directory {self.directory} holds other files "
                    f"({', '.join(sorted(others)[:3])}). A review pass can read and change "
                    "everything in it, so give claudebox a directory of its own.")
            # The directory and not a file in it, which a pass could replace.
            self._lock_fd = os.open(
                self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._unlock()
            raise ConfigError(
                f"another container is using the state directory {self.directory}. Stop it "
                "first, or give this one a directory of its own.")
        except OSError as exc:
            self._unlock()
            log(f"WARN: cannot use the state directory ({exc}); nothing will survive a restart.")
            return False
        try:
            if not _is_dir(self.files.store):
                if os.path.lexists(self.files.store):
                    os.unlink(self.files.store)
                os.mkdir(self.files.store, 0o700)
            try:
                self._load()
            except Refused as exc:
                self._clear()
                log(f"WARN: not using the saved state: {exc}. Starting clean; the old file is "
                    f"kept as {REJECTED_NAME}.")
                os.replace(self._path(STATE_NAME), self._path(REJECTED_NAME))
        except OSError as exc:
            # What is saved stays as it is, for a container that can use it.
            self._clear()
            self._unlock()
            log(f"WARN: cannot use the state directory ({exc}); nothing will survive a restart.")
            return False
        self.checkpoint()
        return True

    def _unlock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def _clear(self) -> None:
        super().__init__()
        self._last, self._stored = {}, set()
        self._started_at = self._now_stamp()

    def _load(self) -> None:
        if not os.path.lexists(self._path(STATE_NAME)):
            log("No saved state yet; it will be kept from now on.")
            return
        try:
            data = config_load.read_json(
                _read(self._path(STATE_NAME), MAX_STATE_BYTES), MAX_STATE_BYTES, STATE_NAME)
        except (ConfigError, OSError) as exc:
            raise Refused(str(exc))
        if data.get("version") != VERSION:
            raise Refused(f"it has version {str(data.get('version'))[:20]!r}, not {VERSION}")
        _keys(data, _TOP, "the file")
        was = _keys(data["identity"], self.identity, "its identity")
        for key, value in self.identity.items():
            if was[key] != value:
                raise Refused(f"its {key.replace('_', ' ')} was {str(was[key])[:100]!r} and is "
                              f"now {value!r}")
        old_texts = {}
        for row in _list(data["personas"], "its persona list"):
            _keys(row, ("mode", "persona", "text"), "a persona")
            pair = _pair_in(1, row["mode"], row["persona"])
            old_texts[(pair.mode, pair.persona)] = _text(row["text"], _HASH, "a persona's text")

        for row in _list(data["pairs"], "its pairs"):
            _keys(row, _PAIR, "a pair")
            pair = _pair_in(row["pr"], row["mode"], row["persona"])
            if row["session"] is not None:
                self.sessions[pair] = _text(row["session"], _SESSION_ID, "a session id")
            if row["session_used"] is not None:
                self.session_used[pair] = _time(row["session_used"], "a session's time")
            passes = _count(row["passes"], "a pass count")
            if passes:
                self.passes_done[pair] = passes
            rounds = _count(row["rounds"], "a round count")
            if rounds:
                self.rounds[pair] = rounds
            reviewed = _signal_in(row["reviewed"], "a fingerprint")
            if reviewed is not None:
                self.reviewed[pair] = reviewed
            if row["reviewed_at"] is not None:
                self.reviewed_at[pair] = _time(row["reviewed_at"], "a review's time")
            if row["recalled"] is not None:
                self.recalled[pair] = _text(row["recalled"], _COMMIT, "a recalled commit")
        for row in _list(data["prs"], "its PRs"):
            _keys(row, _PR, "a PR")
            number = _count(row["pr"], "a PR number", 1)
            if row["seen"] is True:
                self.seen.add(number)
            elif row["seen"] is not False:
                raise Refused("a PR's seen is not valid")
            held = _signal_in(row["held"], "a hold")
            if held is not None:
                self.held[number] = held
            self._last[number] = _time(row["last"], "a PR's time")
        for row in _list(data["owed"], "its debt"):
            if len(_list(row, "a debt")) != 3:
                raise Refused("a debt is not valid")
            self.owed.add(_pair_in(*row))
        cut = data["cut_group"]
        if cut is not None:
            if len(_list(cut, "its cut")) != 2:
                raise Refused("its cut is not valid")
            pair = _pair_in(cut[0], cut[1], "x")
            self.cut_group = (pair.pr, pair.mode)
        started = _text(data["started_at"], re.compile(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"), "its start time")
        self._started_at = min(started, self._started_at)
        self._reconcile(old_texts)

    def _reconcile(self, old_texts: Dict[Tuple[str, str], str]) -> None:
        """Bring the loaded records in line with this container."""
        known = set(self._texts)
        for pair in self._pairs():
            if (pair.mode, pair.persona) not in known:
                self._drop(pair)
        self.owed = {p for p in self.owed if (p.mode, p.persona) in known}
        behind = self._behind(known & set(old_texts))

        lost = 0
        for pair, sid in list(self.sessions.items()):
            key = (pair.mode, pair.persona)
            stale = self.keeps_prompt and old_texts.get(key) != self._texts[key]
            if not stale and self.files.restore(sid):
                self._stored.add(sid)
                continue
            # The records mean nothing without the session. First sight again,
            # so the restart hold and the recall decide, from GitHub.
            lost += 1
            self._drop(pair)
            self._unsee(pair.pr)
            self.owed |= behind.get(pair.pr, set())
        if known - set(old_texts):
            # A persona was added. It has read none of these, and like any
            # restart with one it waits for a PR to move.
            for number in list(self.seen):
                self._unsee(number)
                self.owed |= behind.get(number, set())
        log(f"Saved state loaded: {len(self.sessions)} session(s) over "
            f"{len({p.pr for p in self.sessions})} PR(s)"
            + (f"; {lost} session(s) could not be resumed" if lost else "") + ".")

    def _behind(self, personas: Set[Tuple[str, str]]) -> Dict[int, Set[Pair]]:
        """By PR, the pairs that had not finished what a sibling had.

        A kill or a limit stops a round partway. The hold a PR gets at first
        sight goes by the siblings' comments and would leave these waiting for a
        push, so they are owed instead. The newest fingerprint is that of the
        pair that finished last.
        """
        newest: Dict[Tuple[int, str], Tuple[float, Pair]] = {}
        for pair in self.reviewed:
            at = (self.reviewed_at.get(pair, 0.0), pair)
            key = (pair.pr, pair.mode)
            newest[key] = max(at, newest.get(key, at))
        out: Dict[int, Set[Pair]] = {}
        for (number, mode), (_, last) in newest.items():
            pairs = {Pair(number, m, p) for m, p in personas if m == mode}
            out.setdefault(number, set()).update(
                p for p in pairs if self.reviewed.get(p) != self.reviewed[last])
        return out

    # --- Keeping the records small ---

    def _pairs(self) -> Set[Pair]:
        return (set(self.sessions) | set(self.session_used) | set(self.passes_done)
                | set(self.rounds) | set(self.reviewed) | set(self.reviewed_at)
                | set(self.recalled))

    def _drop(self, pair: Pair) -> None:
        for records in (self.sessions, self.session_used, self.passes_done, self.rounds,
                        self.reviewed, self.reviewed_at, self.recalled):
            records.pop(pair, None)

    def _unsee(self, number: int) -> None:
        self.seen.discard(number)
        self.held.pop(number, None)

    def note_candidates(self, numbers: Iterable[int]) -> None:
        """Forget the PRs that have not been candidates for a while.

        To the hour, so an idle container doesn't rewrite the file every poll.
        An empty list may be a failed lookup and says nothing.
        """
        present = set(numbers)
        if not present:
            return
        now = float(int(self.clock() // 3600) * 3600)
        for number in present:
            self._last[number] = now
        for number in {p.pr for p in self._pairs()} | self.seen | set(self.held) | set(self._last):
            if now - self._last.setdefault(number, now) > FORGET_AFTER_SECONDS:
                del self._last[number]
                self._unsee(number)
                for pair in self._pairs():
                    if pair.pr == number:
                        self._drop(pair)

    # --- Writing ---

    def _payload(self) -> bytes:
        pairs = [
            {"pr": p.pr, "mode": p.mode, "persona": p.persona,
             "session": self._session_out(p), "session_used": self.session_used.get(p),
             "passes": self.passes_done.get(p, 0), "rounds": self.rounds.get(p, 0),
             "reviewed": _signal_out(self.reviewed.get(p)),
             "reviewed_at": self.reviewed_at.get(p), "recalled": self.recalled.get(p)}
            for p in sorted(self._pairs())]
        numbers = self.seen | set(self.held) | set(self._last)
        now = float(int(self.clock() // 3600) * 3600)
        return json.dumps({
            "version": VERSION,
            "identity": self.identity,
            "personas": [{"mode": m, "persona": p, "text": text}
                         for (m, p), text in sorted(self._texts.items())],
            "started_at": self._started_at,
            "pairs": pairs,
            "prs": [{"pr": n, "seen": n in self.seen, "held": _signal_out(self.held.get(n)),
                     "last": self._last.get(n, now)} for n in sorted(numbers)],
            "owed": [[p.pr, p.mode, p.persona] for p in sorted(self.owed)],
            "cut_group": list(self.cut_group) if self.cut_group else None,
        }, indent=1).encode("utf-8")

    def _session_out(self, pair: Pair) -> Optional[str]:
        sid = self.sessions.get(pair)
        # An id we would refuse to read back is one we kept no file for either.
        return sid if sid is None or _SESSION_ID.fullmatch(sid) else "not-kept"

    def checkpoint(self, finished: Iterable[Pair] = ()) -> None:
        """Write what changed. `finished` are the pairs whose pass just ended.

        Only their sessions are copied: a sibling's may be mid-turn. Sessions
        first and the records last, so the records never name a round the
        session doesn't have.
        """
        try:
            for pair in finished:
                sid = self.sessions.get(pair)
                if sid is None:
                    continue
                if self.files.save(sid):
                    self._stored.add(sid)
                else:
                    self._stored.discard(sid)
                    log(f"WARN: found no session file to keep for {pair}; it will start "
                        "over after a restart.")
            data = self._payload()
            if data != self._written:
                _write(self._path(STATE_NAME), data)
                self._written = data
            keep = set(self.sessions.values()) & self._stored
            if keep != self._pruned:
                self.files.prune(keep)
                self._pruned = keep
        except OSError as exc:
            if not self._failing:
                log(f"WARN: could not save the state ({exc}); carrying on in memory.")
            self._failing = True
            return
        if self._failing:
            log("Saving the state works again.")
            self._failing = False
