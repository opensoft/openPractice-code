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

    def test_calendar_form_expires_after_a_move_or_publication_change(self):
        import re

        def current_form():
            form, = [row for row in self.view().markup.split("</form>")
                     if 'value="calendar"' in row]
            return dict(re.findall(r'<input type=hidden name="([^"]+)" value="([^"]*)">', form))

        def download(fields):
            with self.site.command() as api:
                return Screen(api, self.user, "synthetic").handle(fields)[2]

        original = current_form()
        first = download(original)
        with self.assertRaises(Held):
            download({key: original[key] for key in ("op", "guard", "thread")})
        self.view("book", nonce="move", slot="second", target_revision="2",
                  thread=self.thread, version="1")
        with self.assertRaises(Held):
            download(original)
        updated = current_form()
        second = download(updated)
        self.assertNotEqual(first, second)
        uids = [next(line for line in value.splitlines() if line.startswith(b"UID:"))
                for value in (first, second)]
        self.assertEqual(uids[0], uids[1])
        self.site.change("UPDATE slots SET location='New room' WHERE id='second'")
        with self.assertRaises(Held):
            download(updated)
        self.assertIn(b"New room", download(current_form()))

    def test_stale_staff_link_forms_and_lost_replies(self):
        staff = Context("staff", actor=STAFF)

        def submit(**values):
            with self.site.command() as api:
                return Screen(api, staff, "synthetic").handle(dict(guard="synthetic", **values))

        def issue(purpose, target, version, nonce):
            return dict(op="issue", patient="a", purpose=purpose, target=target,
                        version=version, nonce=nonce)

        page = submit(op="detail", patient="a")
        self.assertIn('name="version" value="1/1"', page)
        before = len(self.site.sent)
        self.site.call("book", self.user.epoch, "move", "second", thread=self.thread, version=1)
        self.site.change("UPDATE money SET explanation='Revised' WHERE id='a1'")
        for old in (issue("visit", self.thread, "1/1", "visit"), issue("payment", "a1", "1", "pay")):
            with self.assertRaises(Held):
                submit(**old)
        self.assertEqual(len(self.site.sent), before)
        for form in (issue("visit", self.thread, "2/2", "send"), issue("payment", "a1", "2", "text")):
            self.assertIn("Link issued", submit(**form))
            self.assertIn("Link issued", submit(**form))
            self.site.call("guest", self.site.sent[-1][2], form["purpose"])
        self.assertEqual(len(self.site.sent), before+2)
        self.assertEqual(self.site.count("links"), 2)

    def test_repeated_actions_describe_the_displayed_visit_and_balance(self):
        import re

        self.site.change("UPDATE slots SET instructions='Bring a list' WHERE id='second'")
        _, second = self.site.call("book", self.user.epoch, "second", "second")
        self.site.change("INSERT INTO money VALUES('other','a',1175,'Other share',1,1,1,1)")
        page = self.view().markup
        for action in ("Download calendar entry", "Request cancellation", "Acknowledge arrival instructions",
                       "Pay now"):
            refs = re.findall(r'<button aria-describedby="([^"]+)">'+action+r'[^<]*</button>', page)
            self.assertEqual(len(refs), 2)
            self.assertEqual(len(set(refs)), 2)
            for i, ref in enumerate(refs):
                for target in ref.split():
                    self.assertEqual(page.count(f'id="{target}"'), 1)
                if action == "Acknowledge arrival instructions":
                    title, instructions = ref.split()
                    self.assertEqual(title, f"visit-tasks-{i+1}")
                    expected = ("Arrive ten minutes early. Bring your ID.", "Bring a list")[i]
                    self.assertIn(f'<p id="{instructions}">{expected}</p>', page)
        self.assertIn("Balance 2 · USD 11.75 · Other share", page)
        self.view("task", thread=second, version="1/3")
        self.view("pay", bill="other", version="1")
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT visit FROM acknowledgments").fetchone()[0], second)
            self.assertEqual(db.execute("SELECT bill FROM checkout").fetchone()[0], "other")

    def test_schedule_only_roster_can_resolve_without_invitation_details(self):
        self.view("cancel", nonce="request", thread=self.thread, version="1")
        with self.site.command() as api:
            screen = Screen(api, Context("staff", actor="lead"), "synthetic")
            home = screen.handle({})
            self.assertEqual(home.count("Alice Test"), 1)
            self.assertNotIn("Dawn Example", home)
            self.assertNotIn("Carol Test", home)
            detail = screen.handle(dict(guard="synthetic", op="detail", patient="a"))
            for text in ("Invitation", "Invite to portal", "Revoke access", "Activate access"):
                self.assertNotIn(text, detail)
            self.assertIn("Approve cancellation", detail)
            screen.handle(dict(guard="synthetic", op="approve", patient="a", thread=self.thread, version="1"))
        self.assertEqual(self.site.count("cancellations"), 1)

    def test_move_offers_exclude_only_the_original_visit(self):
        page = self.view().markup
        self.assertRegex(page, r">Move to [^<]+Video visit<")
        self.assertNotRegex(page, r">Book [^<]+Video visit<")
        self.assertIn('name="target_revision" value="2"', page)
        self.assertNotRegex(page, r">Move to [^<]+West clinic<")

    def test_changed_offer_cannot_book_or_replace_a_visit(self):
        self.site.change("UPDATE slots SET location='Other clinic' WHERE id='second'")
        for thread, version in (("", "0"), (self.thread, "1")):
            summary = self.view("book", thread=thread, nonce="stale", slot="second",
                                version=version, target_revision="2")
            self.assertIn("no longer available", " ".join(summary.result))
            self.assertIn("West clinic", " ".join(summary.next))
        self.assertEqual(self.site.count("history"), 1)
        self.view("book", thread=self.thread, nonce="fresh", slot="second", version="1", target_revision="3")
        self.assertEqual(self.site.count("history"), 2)

    def test_booking_replay_after_move_then_cancellation_shows_no_false_confirmation(self):
        first = dict(nonce="new", slot="second", thread="", version="0", target_revision="2")
        self.view("book", **first)
        with self.site.connection() as db:
            thread = db.execute("SELECT id FROM visits WHERE slot='second'").fetchone()[0]
        move = dict(nonce="move", slot="extra", thread=thread, version="1", target_revision="1")
        self.view("book", **move)
        self.assertIn("already processed", " ".join(self.view("book", **first).result))
        self.view("cancel", thread=thread, nonce="stop", version="2")
        self.assertIn("already processed", " ".join(self.view("book", **move).result))
        self.assertEqual(self.site.count("history"), 3)
        self.assertEqual(self.site.count("cancellations"), 1)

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

    def test_withdrawn_move_target_keeps_the_visit_and_offers_alternatives(self):
        self.assertRegex(self.view().markup, r">Move to [^<]+Remote consultation<")
        for enabled, cutoff in ((0, self.site.now + 3600), (1, self.site.now)):
            with self.subTest(enabled=enabled, cutoff=cutoff):
                self.site.change("UPDATE slots SET enabled=?,cutoff=? WHERE id='second'", enabled, cutoff)
                page = self.view("book", nonce="move", slot="second", target_revision="2",
                                 thread=self.thread, version="1")
                self.assertIn("still booked", " ".join(page.result))
                self.assertIn("West clinic", " ".join(page.next))
                self.assertNotRegex(page.markup, r">Move to [^<]+Remote consultation<")
                self.assertRegex(page.markup, r">Move to [^<]+North clinic<")
                self.assertEqual(self.site.count("history"), 1)
                self.assertEqual(self.site.count("commands"), 1)

    def test_competing_move_preserves_original_then_allows_another_time(self):
        self.site.call("staff_book", STAFF, "b", "competing", "second")
        request = dict(nonce="move", slot="second", target_revision="2", thread=self.thread, version="1")
        failed = self.view("book", **request)
        self.assertIn("still booked", " ".join(failed.result))
        self.assertIn("Choose another time.", " ".join(failed.result))
        self.assertNotIn("call scheduling", " ".join(failed.result))
        self.assertIn("West clinic", " ".join(failed.next))
        self.assertEqual(self.site.count("history"), 2)
        next_offer = dict(request, slot="extra", target_revision="1", nonce="alternative")
        for _ in range(2):
            moved = self.view("book", **next_offer)
            self.assertIn("North clinic", " ".join(moved.next))
            self.assertEqual(self.site.count("history"), 3)
        current = self.site.call("visits", self.user.epoch)[1]
        self.assertEqual((current["thread"], current["version"]), (self.thread, 2))

    def test_competing_first_booking_makes_no_new_visit(self):
        self.site.call("staff_book", STAFF, "b", "competing", "second")
        result = self.view("book", nonce="new", slot="second", target_revision="2", thread="", version="0")
        self.assertIn("no longer available", " ".join(result.result))
        self.assertNotIn("still booked", " ".join(result.result))
        self.assertEqual(self.site.count("visits"), 3)

    def test_stale_move_does_not_report_preserved_booking(self):
        self.site.call("cancel", self.user.epoch, "cancel", self.thread, 1)
        self.site.call("resolve_cancel", STAFF, "a", self.thread, version=1, approve=True)
        self.site.call("staff_book", STAFF, "b", "competing", "second")
        with self.assertRaises(Held):
            self.view("book", nonce="move", slot="second", target_revision="2", thread=self.thread, version="1")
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
            self.view("book", nonce="move", slot="second", target_revision="2", thread=self.thread, version="2")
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
        moved = self.view("book", nonce="move", slot="second", target_revision="2", thread=self.thread, version="1")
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

    def test_staff_distinguishes_active_links_and_sees_current_instructions(self):
        def detail():
            with self.site.command() as api:
                return Screen(api, Context("staff", actor=STAFF), "synthetic").handle(
                    dict(guard="synthetic", op="detail", patient="a"))
        self.site.change("INSERT INTO money VALUES('other','a',1175,'Other share',1,1,1,1)")
        one, two = [self.site.call("issue", STAFF, "a", "payment", k) for k in ("a1", "other")]
        self.site.change("UPDATE slots SET instructions='Use new entrance' WHERE id='first'")
        page = detail()
        self.assertIn("Use new entrance", page)
        first, second = page.split("Balance 2")
        self.assertIn("Your visit share", first)
        self.assertIn(one, first)
        self.assertNotIn(two, first)
        self.assertIn("Other share", second)
        self.assertIn(two, second)
        self.site.call("revoke_link", STAFF, "a", one)
        self.assertNotIn(one, detail())
        self.assertIn(two, detail())
        self.site.change("UPDATE slots SET instructions='' WHERE id='first'")
        self.assertNotIn("Send arrival link", detail())
        self.assertNotIn("Record assisted acknowledgment", detail())
        self.site.now += 86400
        self.assertNotIn("Revoke payment link", detail())

    def test_offering_labels_escape_once(self):
        self.site.change("UPDATE slots SET location='A & B' WHERE id='extra'")
        page = self.view().markup
        self.assertIn("A &amp; B", page)
        self.assertNotIn("A &amp;amp; B", page)
