"""One practice-local family search. No appointment is held or booked here.

The adapter supplies complete server-side options and accepts only a choice
index from the portal. GroupSchedule.confirm checks availability and authority
again before committing the entire block.
"""

from dataclasses import dataclass
from threading import Lock

from ..group_scheduling import Block, Visit
from .accounts import Grant, PortalAccounts, PortalSession, _references


_STALE = "Choose a patient account and search again."


@dataclass(frozen=True, slots=True, repr=False)
class _Search:
    session: PortalSession
    selection: str
    blocks: tuple[Block, ...]
    grants: tuple[Grant, ...]


def _patients(blocks: tuple[Block, ...], practice: str, actor: str) -> tuple[str, ...]:
    # A MoveBlock is a Block subclass with separate original-booking authority.
    if type(blocks) is not tuple or any(type(b) is not Block for b in blocks):
        raise ValueError("Provide new family appointment options only.")
    if not blocks:
        return ()
    visits = blocks[0].visits
    if type(visits) is not tuple or not visits or any(type(v) is not Visit for v in visits):
        raise ValueError("Provide a full ordered visit list.")
    for block in blocks:
        if block.practice != practice or block.actor != actor:
            raise PermissionError(_STALE)
        if block.visits != visits:
            raise ValueError("Keep the same ordered visits in every option.")
    return tuple(v.patient for v in visits)


class FamilySearch:
    """A single-use choice tied to the original selection and every member grant."""

    def __init__(self, store: PortalAccounts, practice: str):
        _references(practice)
        self._store = store
        self._practice = practice
        self._lock = Lock()
        self._current: _Search | None = None

    def _authorize(self, session, selection, patients) -> tuple[Grant, ...]:
        context = session.require(selection, "schedule")
        if context.kind != "patient" or context.practice != self._practice:
            raise PermissionError(_STALE)
        if not patients:
            return ()
        return session.require_patients(self._practice, patients, "schedule", selection=selection)

    def prepare(self, session: PortalSession, selection: str, blocks: tuple[Block, ...]) -> None:
        with self._lock:
            self._current = None
            if not isinstance(session, PortalSession) or session._store is not self._store:
                raise PermissionError(_STALE)
            patients = _patients(blocks, self._practice, session._actor)
            grants = self._authorize(session, selection, patients)
            self._current = _Search(session, selection, blocks, grants)

    def _checked(self, session, selection) -> tuple[Block, ...]:
        current = self._current
        if current is None or session is not current.session or selection != current.selection:
            raise PermissionError(_STALE)
        patients = tuple(g.subject for g in current.grants)
        if self._authorize(session, selection, patients) != current.grants:
            raise PermissionError(_STALE)
        return current.blocks

    def options(self, session: PortalSession, selection: str) -> tuple[Block, ...]:
        with self._lock:
            return self._checked(session, selection)

    def take(self, session: PortalSession, selection: str, index: int) -> Block:
        with self._lock:
            blocks = self._checked(session, selection)
            if type(index) is not int or not 0 <= index < len(blocks):
                raise ValueError("Choose a listed appointment option.")
            self._current = None
            return blocks[index]

    def cancel(self) -> None:
        with self._lock:
            self._current = None
