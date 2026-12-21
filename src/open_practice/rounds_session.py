"""One synthetic site round. Contact, wrap-up and billing holds are independent.

The adapter supplies trusted prescheduled visits and checks the current role,
practice, site and resident for each actor. It must authorize the exact trip
before reading progress. A returned visit is an item in the local closeout.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from threading import Lock

from .group_scheduling import Segment, _references


@dataclass(frozen=True)
class Progress:
    reference: str
    resident: str
    status: str = "waiting"
    ready: bool = True


@dataclass(frozen=True)
class Visit(Progress):
    billing_hold: bool = True
    owner: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Closeout:
    total: int
    seen: int
    wrapped: int
    holds: int
    outstanding: tuple[Visit, ...]
    returned: tuple[Visit, ...]


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class CloseReview:
    """Keep this exact in-memory preview for confirmation by the reviewing actor."""

    report: Closeout


@dataclass(frozen=True, slots=True)
class _Reviewed:
    actor: str
    review: CloseReview
    visits: tuple[Visit, ...]
    owner: str
    missed: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Worklist:
    visits: tuple[Visit, ...]
    busy: bool
    can_end: bool
    can_close: bool
    report: Closeout | None


_ALLOWED_FROM = {
    "skipped": ("waiting",),
    "in_contact": ("waiting", "skipped"),
    "seen": ("in_contact",),
    "wrapped": ("seen",),
}


def _initial(visits: Iterable[Visit]) -> dict[str, Visit]:
    roster = {}
    for visit in visits:
        _references(visit.reference, visit.resident)
        if visit.reference in roster:
            raise ValueError("Each appointment must have a unique reference.")
        if visit.status not in ("waiting", "skipped", "seen", "wrapped") or visit.owner or visit.reason:
            raise ValueError("Start with scheduled visits or completed contact history.")
        if type(visit.ready) is not bool or type(visit.billing_hold) is not bool:
            raise ValueError("Supply explicit readiness and billing hold flags.")
        roster[visit.reference] = visit
    if not roster:
        raise ValueError("A round requires scheduled appointments.")
    return roster


def _reconcile(
    visits: Iterable[Visit], owner: str, missed: dict[str, str],
) -> tuple[dict[str, Visit], Closeout]:
    reasons = missed.copy()
    updated = {}
    for visit in visits:
        if visit.status == "seen":
            _references(owner)
            visit = replace(visit, owner=owner)
        elif visit.status == "skipped":
            reason = reasons.pop(visit.reference, "")
            _references(reason)
            visit = replace(visit, status="queued", reason=reason)
        elif visit.status != "wrapped":
            raise ValueError("Complete contact or explicitly skip each remaining visit.")
        updated[visit.reference] = visit
    if reasons:
        raise ValueError("Only skipped visits can return to the queue.")
    rows = tuple(updated.values())
    returned = tuple(v for v in rows if v.status == "queued")
    report = Closeout(
        total=len(rows), seen=len(rows) - len(returned),
        wrapped=sum(v.status == "wrapped" for v in rows),
        holds=sum(v.billing_hold for v in rows),
        outstanding=tuple(v for v in rows if v.status == "seen"),
        returned=returned,
    )
    return updated, report


class RoundsSession:
    """Callbacks run under the session lock and must not re-enter the session.

    Access checks take (actor, practice, site, role, resident) and must return
    True. An external readiness source owns all updates for its visits.
    """

    def __init__(
        self, practice: str, site: str, visits: Iterable[Visit], *,
        authorize: Callable[[str, str, str, str, str], bool],
        readiness: Callable[[str], bool | None] | None = None,
        segment: Segment | None = None,
    ):
        _references(practice, site)
        if segment is not None and (type(segment) is not Segment or not segment.confirmed):
            raise ValueError("Bind the round to a confirmed segment.")
        self._segment = segment
        self._practice = practice
        self._site = site
        self._authorize = authorize
        self._readiness = readiness
        self._visits = _initial(visits)
        self._lock = Lock()
        self._contact_actor: str | None = None
        self._report: Closeout | None = None
        self._receipt: tuple[str, dict[str, str]] | None = None
        self._reviewed: _Reviewed | None = None

    def _allowed(self, actor: str, role: str, visit: Visit) -> bool:
        return self._authorize(actor, self._practice, self._site, role, visit.resident) is True

    def _refresh(self, visit: Visit) -> Visit:
        if self._readiness is not None and visit.status in ("waiting", "skipped"):
            visit = replace(visit, ready=self._readiness(visit.reference) is True)
        return visit

    def _visible(self, actor: str, role: str) -> tuple[Visit, ...]:
        _references(actor)
        candidates = [self._refresh(v) for v in self._visits.values() if self._allowed(actor, role, v)]
        # Refreshing a later resident can invalidate an earlier grant.
        visible = tuple(v for v in candidates if self._allowed(actor, role, v))
        if not visible:
            raise PermissionError("No authorized round visits.")
        return visible

    def _require_round(self, actor: str) -> tuple[Visit, ...]:
        visible = self._visible(actor, "clinician")
        if len(visible) != len(self._visits):
            raise PermissionError("Closeout requires access to the full round.")
        return visible

    def progress(self, reference: str) -> str:
        """Status only for a trusted adapter that authorizes the current calendar visit."""
        _references(reference)
        with self._lock:
            visit = self._visits.get(reference)
            if visit is None:
                raise PermissionError("Unknown round visit.")
            return visit.status

    def facility_view(self, actor: str) -> tuple[Progress, ...]:
        with self._lock:
            return tuple(
                Progress(v.reference, v.resident, "seen" if v.status == "wrapped" else v.status, v.ready)
                for v in self._visible(actor, "facility")
            )

    def clinician_view(self, actor: str) -> tuple[Visit, ...]:
        with self._lock:
            return self._visible(actor, "clinician")

    def clinician_worklist(self, actor: str) -> Worklist:
        """Offer actions for the current clinician without disclosing hidden visits."""
        with self._lock:
            visible = self._visible(actor, "clinician")
            full = len(visible) == len(self._visits)
            if self._report and not full:
                raise PermissionError("Closeout requires access to the full round.")
            busy = self._contact_actor is not None
            can_end = self._contact_actor == actor and any(v.status == "in_contact" for v in visible)
            ready = full and not busy and not self._report and all(v.status != "waiting" for v in visible)
            return Worklist(visible, busy, can_end, ready, self._report)

    def _require(self, actor: str, ref: str, role: str, allowed: tuple[str, ...]) -> Visit:
        _references(actor, ref)
        visit = self._visits.get(ref)
        if visit is None or not self._allowed(actor, role, visit):
            raise PermissionError("Cannot update this visit.")
        if self._report is not None or visit.status not in allowed:
            raise ValueError("This action is unavailable for the current visit state.")
        return visit

    def set_ready(self, actor: str, ref: str, ready: bool) -> None:
        if type(ready) is not bool:
            raise ValueError("Readiness must be explicit.")
        with self._lock:
            visit = self._require(actor, ref, "facility", ("waiting", "skipped"))
            if self._readiness is not None:
                raise PermissionError("Update readiness through the confirmed visit list.")
            if visit.ready != ready:
                self._reviewed = None
                self._visits[ref] = replace(visit, ready=ready)

    def _advance(self, actor: str, ref: str, status: str) -> None:
        with self._lock:
            visit = self._require(actor, ref, "clinician", _ALLOWED_FROM[status])
            if status == "in_contact":
                visit = self._refresh(visit)
                if self._readiness is not None and not self._allowed(actor, "clinician", visit):
                    raise PermissionError("Cannot update this visit.")
                if not visit.ready or self._contact_actor is not None:
                    raise ValueError("Contact requires a ready resident and a free clinician.")
                self._contact_actor = actor
            elif status == "seen":
                if actor != self._contact_actor:
                    raise PermissionError("Only the attending clinician can end contact.")
                self._contact_actor = None
            self._visits[ref] = replace(visit, status=status)
            self._reviewed = None

    def skip(self, actor: str, ref: str) -> None:
        self._advance(actor, ref, "skipped")

    def start(self, actor: str, ref: str) -> None:
        self._advance(actor, ref, "in_contact")

    def end(self, actor: str, ref: str) -> None:
        self._advance(actor, ref, "seen")

    def wrap(self, actor: str, ref: str) -> None:
        self._advance(actor, ref, "wrapped")

    def review_close(self, actor: str, *, owner: str, missed: Mapping[str, str]) -> CloseReview:
        """Preview the full closeout without assigning work or returning any visit."""
        reasons = dict(missed)
        with self._lock:
            visible = self._require_round(actor)
            if self._report is not None:
                raise ValueError("This round is already closed.")
            self._reviewed = None
            _, report = _reconcile(visible, owner, reasons)
            review = CloseReview(report)
            self._reviewed = _Reviewed(actor, review, visible, owner, tuple(reasons.items()))
            return review

    def confirm_close(self, actor: str, review: CloseReview) -> Closeout:
        """Revalidate the entire snapshot, including externally managed readiness."""
        with self._lock:
            saved = self._reviewed
            if saved is None or saved.actor != actor or saved.review is not review:
                raise PermissionError("Review the current round before confirming.")
            if self._report is not None:
                self._require_round(actor)
                if self._report != review.report:
                    raise PermissionError("Review the current round before confirming.")
                return self._report
            # A failed recheck retires this preview even if the state later changes back.
            self._reviewed = None
            visible = self._require_round(actor)
            if visible != saved.visits:
                raise PermissionError("The round changed. Review the current visits.")
            return self._commit_close(visible, saved.owner, dict(saved.missed), saved)

    def _commit_close(
        self, visible: tuple[Visit, ...], owner: str, reasons: dict[str, str], reviewed: _Reviewed | None,
    ) -> Closeout:
        updated, report = _reconcile(visible, owner, reasons)
        if reviewed is not None and report != reviewed.review.report:
            raise PermissionError("The closeout differs from the reviewed report.")
        self._visits = updated
        self._receipt = (owner, reasons)
        self._reviewed = reviewed
        self._report = report
        return report

    def close(self, actor: str, *, owner: str, missed: Mapping[str, str]) -> Closeout:
        """Require an owner for unwrapped visits and a reason for every skipped visit."""
        reasons = dict(missed)
        with self._lock:
            visible = self._require_round(actor)
            if self._report is not None:
                if self._receipt != (owner, reasons):
                    raise ValueError("The round already closed with different instructions.")
                return self._report
            return self._commit_close(visible, owner, reasons, None)

    def closed_visits(self, actor, practice, site, segment):
        """Only the bound, fully visible closeout can supply actual visit dispositions."""
        with self._lock:
            if self._segment is None or (practice, site, segment) != (self._practice, self._site, self._segment):
                raise PermissionError("Select the original round assignment.")
            visits = self._require_round(actor)
            if self._report is None:
                raise ValueError("Complete closeout before reconciling times.")
            return visits

    def report(self, actor: str) -> Closeout | None:
        with self._lock:
            self._require_round(actor)
            return self._report
