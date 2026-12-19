"""PP-03. The next-visit summary and the status spoken after a slot race."""
from html.parser import HTMLParser
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.views import Context, Screen
from open_practice.patient_portal.workflows import Held
from synthetic_site import ALICE, STAFF, Site


class Summary(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.next = []
        self.result = []
        self.target = None
        self.markup = markup
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        if tag == "section" and not self.next:
            self.target = self.next
        if dict(attrs).get("role") == "status":
            self.target = self.result

    def handle_endtag(self, tag):
        if tag in ("section", "div"):
            self.target = None

    def handle_data(self, data):
        if self.target is not None:
            self.target.append(data.strip())


class AppointmentFeedback(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.site = Site(directory.name)
        self.site.change("UPDATE slots SET zone='America/New_York' WHERE id='second'")
        self.user = Context("patient", identity=ALICE, signed_in=True, epoch=self.site.enroll())
        _, self.thread = self.site.call("book", self.user.epoch, "book", "first")

    def view(self, op="home", **args):
        with self.site.command() as api:
            markup = Screen(api, self.user, "synthetic").handle(dict(guard="synthetic", op=op, **args))
        return Summary(markup)

    def test_summary_keeps_pending_visit_then_shows_next_confirmed(self):
        self.site.call("book", self.user.epoch, "later", "second")
        first = " ".join(self.view().next)
        for text in ("Next appointment", "Dr Aspen", "West clinic", "America/Denver", "Confirmed"):
            self.assertIn(text, first)
        self.view("cancel", nonce="cancel", thread=self.thread, version="1")
        pending = " ".join(self.view().next)
        self.assertIn("West clinic", pending)
        self.assertIn("Cancellation pending staff review", pending)
        self.site.call("resolve_cancel", STAFF, "a", self.thread, version=1, approve=True)
        following = " ".join(self.view().next)
        self.assertIn("Remote consultation", following)
        self.assertIn("America/New_York", following)
        self.assertIn("Confirmed", following)
        self.assertNotIn("West clinic", following)
        self.assertEqual(self.site.count("cancellations"), 1)

    def test_competing_move_preserves_original_then_allows_another_time(self):
        self.site.call("staff_book", STAFF, "b", "competing", "second")
        request = dict(nonce="move", slot="second", thread=self.thread, version="1")
        failed = self.view("book", **request)
        self.assertIn("still booked", " ".join(failed.result))
        self.assertIn("Choose another time.", " ".join(failed.result))
        self.assertNotIn("call scheduling", " ".join(failed.result))
        self.assertIn("West clinic", " ".join(failed.next))
        self.assertEqual(self.site.count("history"), 2)
        next_offer = dict(request, slot="extra", nonce="alternative")
        for _ in range(2):
            moved = self.view("book", **next_offer)
            self.assertIn("North clinic", " ".join(moved.next))
            self.assertEqual(self.site.count("history"), 3)
        current = self.site.call("visits", self.user.epoch)[1]
        self.assertEqual((current["thread"], current["version"]), (self.thread, 2))

    def test_competing_first_booking_makes_no_new_visit(self):
        self.site.call("staff_book", STAFF, "b", "competing", "second")
        result = self.view("book", nonce="new", slot="second", thread="", version="0")
        self.assertIn("no longer available", " ".join(result.result))
        self.assertNotIn("still booked", " ".join(result.result))
        self.assertEqual(self.site.count("visits"), 3)

    def test_stale_move_does_not_report_preserved_booking(self):
        self.site.call("cancel", self.user.epoch, "cancel", self.thread, 1)
        self.site.call("resolve_cancel", STAFF, "a", self.thread, version=1, approve=True)
        self.site.call("staff_book", STAFF, "b", "competing", "second")
        with self.assertRaises(Held):
            self.view("book", nonce="move", slot="second", thread=self.thread, version="1")
        self.assertIn("No confirmed upcoming visit", " ".join(self.view().next))

    def test_earlier_approval_cannot_cancel_the_replacement(self):
        self.check_superseded_decision("approve", move=True)

    def test_earlier_decline_cannot_resolve_a_repeat_request(self):
        self.check_superseded_decision("decline", move=False)

    def check_superseded_decision(self, action, *, move):
        def staff(op, **fields):
            with self.site.command() as api:
                screen = Screen(api, Context("staff", actor=STAFF), "synthetic")
                return screen.handle(dict(op=op, patient="a", thread=self.thread, guard="synthetic", **fields))

        self.view("cancel", nonce="earlier", thread=self.thread, version="1")
        staff("decline", version="1")
        if move:
            self.site.change("UPDATE slots SET review=1 WHERE id='second'")
            self.view("book", nonce="move", slot="second", thread=self.thread, version="2")
        version = "3" if move else "2"
        self.view("cancel", nonce="later", thread=self.thread, version=version)
        before = self.site.count("audit")
        reply = staff(action, version="1")
        self.assertIn("Cancellation pending staff review", " ".join(self.view().next))
        self.assertIn("This cancellation request has changed", reply)
        self.assertEqual(self.site.count("cancellations"), 0)
        self.assertEqual(self.site.count("audit"), before)
        earlier = self.view("cancel", nonce="earlier", thread=self.thread, version="1")
        self.assertIn("Cancellation declined", " ".join(earlier.result))
        self.assertNotIn("remains confirmed", " ".join(earlier.result))
        staff("approve", version=version)
        replay = self.view("cancel", nonce="later", thread=self.thread, version=version)
        self.assertIn("Appointment cancelled", " ".join(replay.result))
        self.assertEqual(self.site.count("cancellations"), 1)
        self.assertEqual(self.site.count("audit"), before + 1)

    def test_signed_in_visit_task_persists_and_is_specific_to_one_booking(self):
        self.site.call("book", self.user.epoch, "later", "second")
        self.view("task", thread=self.thread, version="1/1")
        screen = self.view().markup
        self.assertIn('href="#visit-tasks-1"', screen)
        self.assertIn('href="#visit-tasks-2"', screen)
        first, second = screen.split('id="visit-tasks-2"')
        self.assertIn('id="visit-tasks-1"', first)
        self.assertIn("Arrival instructions acknowledged", first)
        self.assertNotIn("Acknowledge arrival instructions", first)
        self.assertIn("Acknowledge arrival instructions", second)
        self.assertNotIn("Arrival instructions acknowledged", second)

    def test_guest_acknowledgment_survives_signed_in_retry_and_move_reopens_task(self):
        self.site.call("issue", STAFF, "a", "visit", self.thread)
        self.site.call("guest_ack", self.site.sent[-1][2])
        self.assertIn("Arrival instructions acknowledged", self.view().markup)
        self.view("task", thread=self.thread, version="1/1")
        with self.site.connection() as db:
            self.assertEqual([row["actor"] for row in db.execute("SELECT actor FROM acknowledgments")],
                             ["guest"])
        moved = self.view("book", nonce="move", slot="second", thread=self.thread, version="1")
        self.assertIn("Acknowledge arrival instructions", moved.markup)
        self.assertNotIn("Arrival instructions acknowledged", moved.markup)

    def test_assisted_completion_applies_only_to_current_instructions(self):
        self.site.call("assist", STAFF, "a", self.thread, "1/1")
        self.assertIn("Arrival instructions acknowledged", self.view().markup)
        self.site.change("UPDATE slots SET revision=2, instructions='Use entrance B' WHERE id='first'")
        changed = self.view().markup
        self.assertIn("Use entrance B", changed)
        self.assertIn("Acknowledge arrival instructions", changed)
        self.assertNotIn("Arrival instructions acknowledged", changed)
        self.view("task", thread=self.thread, version="1/2")
        self.assertIn("Arrival instructions acknowledged", self.view().markup)
        self.assertEqual(self.site.count("acknowledgments"), 2)

    def test_no_task_target_for_empty_instructions_or_pending_cancellation(self):
        self.assertIn('href="#visit-tasks-1"', self.view().markup)
        self.site.change("UPDATE slots SET instructions='' WHERE id='first'")
        self.assertNotIn("visit-tasks-", self.view().markup)
        self.site.change("UPDATE slots SET instructions='Use entrance B' WHERE id='first'")
        self.view("cancel", nonce="cancel", thread=self.thread, version="1")
        pending = self.view().markup
        self.assertNotIn("visit-tasks-", pending)
        self.assertNotIn("Use entrance B", pending)
