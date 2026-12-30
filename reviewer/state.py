"""The decision core's state, behind one interface.

Everything the gate, the round ladder and the cut accounting remember lives
here. Local mode keeps all of it in memory, which is MemoryStateStore and is
the default; with STATE_DIR set it is state_file.FileStateStore, which writes the
same records to a mounted directory. The hosted control plane supplies a
SQL-backed one through the same interface.

The per-pair records are MutableMappings rather than methods so a store can
present a table the way MemoryStateStore presents a dict, and the decision
core reads and writes either without knowing which it holds.
"""

from abc import ABC, abstractmethod
from typing import Dict, Iterable, MutableMapping, Optional, Set, Tuple

import signals as signals_mod
from common import Pair


class StateStore(ABC):
    """What the decision core remembers between passes and between cycles."""

    # True when a new process gets these records back.
    survives_restart = False

    def checkpoint(self, finished: Iterable[Pair] = ()) -> None:
        """The records are consistent; a store that writes them may do so now.

        `finished` are the pairs whose pass just ended, whose session files are
        therefore complete. Siblings may still be running.
        """

    def note_candidates(self, numbers: Iterable[int]) -> None:
        """This poll's candidate PRs, for a store that has to stay small."""

    @property
    @abstractmethod
    def sessions(self) -> MutableMapping[Pair, str]:
        """The Claude session each pair resumes."""

    @property
    @abstractmethod
    def session_used(self) -> MutableMapping[Pair, float]:
        """When each pair's session last finished a pass, in epoch seconds.

        Absent for a session a limit cut: it may have posted part of a round,
        so it is resumed however long the limit lasts.
        """

    @property
    @abstractmethod
    def passes_done(self) -> MutableMapping[Pair, int]:
        """Completed passes in the pair's current session."""

    @property
    @abstractmethod
    def rounds(self) -> MutableMapping[Pair, int]:
        """Completed passes per pair, whatever session they ran in.

        Drives the round ladder. Not reset by rotation or
        by a failed pass: those are about the session, the round is about the
        PR's history with this persona.
        """

    @property
    @abstractmethod
    def reviewed(self) -> MutableMapping[Pair, "signals_mod.Signal"]:
        """The fingerprint each pair last successfully reviewed at.

        A pair whose PR still fingerprints the same has nothing new to read,
        so it does not run.
        """

    @property
    @abstractmethod
    def reviewed_at(self) -> MutableMapping[Pair, float]:
        """When each pair last finished a review, in epoch seconds.

        Apart from session_used, which a limit and a rotation both clear.
        """

    @property
    @abstractmethod
    def recalled(self) -> MutableMapping[Pair, str]:
        """The commit an earlier process finished a round at, read off GitHub.

        Only tells a pair with nothing in `reviewed` where to start reading.
        """

    @property
    @abstractmethod
    def held(self) -> MutableMapping[int, "signals_mod.Signal"]:
        """PRs held at first sight, and the fingerprint each was held at.

        A PR goes in when claudebox had already covered its head before this
        process saw it, and comes out the first time its fingerprint differs.
        """

    @property
    @abstractmethod
    def seen(self) -> Set[int]:
        """PRs the restart hold has already been asked about."""

    @property
    @abstractmethod
    def failed_lookups(self) -> MutableMapping[int, int]:
        """How many comment lookups in a row have failed for a PR.

        Per PR, whatever its updatedAt did in between, so a PR that keeps
        moving through an outage still runs out of retries.
        """

    @property
    @abstractmethod
    def owed(self) -> Set[Pair]:
        """Pairs the last cycle owed but did not run.

        The personas a limit cut, plus everything in the groups it never
        reached. Normally empty. Without it, a limit that allows only a few
        passes per backoff window would review the leading pairs forever and
        the trailing ones never.
        """

    @owed.setter
    @abstractmethod
    def owed(self, value: Set[Pair]) -> None: ...

    @property
    @abstractmethod
    def cut_group(self) -> Optional[Tuple[int, str]]:
        """The (pr, mode) of the group the last cut stopped in.

        So the next cycle can start at the one after it. Serving the debt
        first instead would let a PR whose persona reports a limit on every
        attempt re-cut the cycle at the head of the list forever, and nothing
        else would ever be reviewed again.
        """

    @cut_group.setter
    @abstractmethod
    def cut_group(self, value: Optional[Tuple[int, str]]) -> None: ...


class MemoryStateStore(StateStore):
    """Plain dicts. Lost on restart unless a subclass writes them out.

    They survive together or not at all. A fingerprint or a round count that
    outlived a restart without its session would tell a fresh session that has
    never read the PR that it already had.
    """

    def __init__(self) -> None:
        self._sessions: Dict[Pair, str] = {}
        self._session_used: Dict[Pair, float] = {}
        self._passes_done: Dict[Pair, int] = {}
        self._rounds: Dict[Pair, int] = {}
        self._reviewed: Dict[Pair, signals_mod.Signal] = {}
        self._reviewed_at: Dict[Pair, float] = {}
        self._recalled: Dict[Pair, str] = {}
        self._held: Dict[int, signals_mod.Signal] = {}
        self._seen: Set[int] = set()
        self._failed_lookups: Dict[int, int] = {}
        self._owed: Set[Pair] = set()
        self._cut_group: Optional[Tuple[int, str]] = None

    @property
    def sessions(self) -> Dict[Pair, str]:
        return self._sessions

    @property
    def session_used(self) -> Dict[Pair, float]:
        return self._session_used

    @property
    def passes_done(self) -> Dict[Pair, int]:
        return self._passes_done

    @property
    def rounds(self) -> Dict[Pair, int]:
        return self._rounds

    @property
    def reviewed(self) -> Dict[Pair, "signals_mod.Signal"]:
        return self._reviewed

    @property
    def reviewed_at(self) -> Dict[Pair, float]:
        return self._reviewed_at

    @property
    def recalled(self) -> Dict[Pair, str]:
        return self._recalled

    @property
    def held(self) -> Dict[int, "signals_mod.Signal"]:
        return self._held

    @property
    def seen(self) -> Set[int]:
        return self._seen

    @property
    def failed_lookups(self) -> Dict[int, int]:
        return self._failed_lookups

    @property
    def owed(self) -> Set[Pair]:
        return self._owed

    @owed.setter
    def owed(self, value: Set[Pair]) -> None:
        self._owed = value

    @property
    def cut_group(self) -> Optional[Tuple[int, str]]:
        return self._cut_group

    @cut_group.setter
    def cut_group(self, value: Optional[Tuple[int, str]]) -> None:
        self._cut_group = value
