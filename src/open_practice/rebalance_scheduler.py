"""Frappe timer for the opt-in, advisory weekly rounds review.

The installed site adapter owns the current board and the durable review inbox.
It must upsert by practice, week and both revisions in one owner transaction.
No messages, calendar writes, or assignment changes happen in this job.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import import_module
from typing import Callable

from .rebalance import Proposal, _reference
from .round_events import WeeklyRebalance


@dataclass(frozen=True)
class ReviewKey:
    practice: str
    monday: str
    calendar_revision: int
    timing_revision: int


@dataclass(frozen=True)
class ReviewTarget:
    actor: str
    job: WeeklyRebalance
    enqueue: Callable[[ReviewKey, Proposal], None]

    def __post_init__(self):
        _reference(self.actor)
        if type(self.job) is not WeeklyRebalance or not callable(self.enqueue):
            raise ValueError("Provide a weekly review board and a practice inbox.")

    def run(self, now):
        proposal = self.job.tick(self.actor, now)
        if proposal is None or proposal.status != "pending":
            return
        board = self.job.board
        key = ReviewKey(board.practice, proposal.week.isoformat(), proposal.revision, proposal.timing_revision)
        # Manual proposals use the same inbox identity. The owner compares the
        # current review state under its lock before accepting a retry.
        self.enqueue(key, proposal)


def scheduled_review():
    """Daily Frappe callback. Only the UTC Monday invocation reads practice data."""
    import frappe

    enabled = frappe.conf.get("open_practice_weekly_rebalance")
    if type(enabled) is not int or enabled != 1:
        return
    now = datetime.now(timezone.utc)
    if now.weekday() != 0:
        return
    app = frappe.conf.get("open_practice_rebalance_host_app")
    if (not isinstance(app, str) or not app.isascii() or not app.isidentifier()
            or app not in frappe.get_installed_apps(_ensure_on_bench=True)):
        raise RuntimeError("Configure an installed rounds review host for this site.")
    host = import_module(f"{app}.rebalance_site")
    targets = tuple(host.weekly_targets())
    practices = set()
    for target in targets:
        if type(target) is not ReviewTarget or target.job.board.practice in practices:
            raise ValueError("Use one review target per practice.")
        practices.add(target.job.board.practice)
    # This is a dedicated scheduler transaction. A later failure must not
    # roll back another site's inbox or prevent independent practices running.
    failure = None
    for target in targets:
        try:
            target.run(now)
            frappe.db.commit()
        except Exception as error:
            frappe.db.rollback()
            if failure is None:
                failure = error
    if failure is not None:
        raise failure
