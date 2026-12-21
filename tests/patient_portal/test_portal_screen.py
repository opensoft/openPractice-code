"""Frappe portal screen contract, independent of the isolated registry adapter."""

from contextlib import contextmanager, nullcontext
from importlib import import_module
import os
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice.patient_portal.views import Context
from open_practice.patient_portal.workflows import Held


class PortalScreenTests(TestCase):
    def setUp(self):
        self.origin = "https://practice.test"
        self.request = SimpleNamespace(
            host="practice.test", method="GET", is_secure=True, query_string=b"", cookies={},
        )
        self.site = Mock(request=self.request, conf={"open_practice_portal_screen": 1}, session=Mock(user="Guest"))
        self.site.DoesNotExistError = LookupError
        self.site.get_installed_apps.return_value = ["frappe", "open_practice"]
        self.site.whitelist.side_effect = lambda **kwargs: lambda fn: fn
        self.host = Mock()
        self.owner = Mock()
        self.modules = {
            "frappe": self.site, "open_practice.portal_site": self.host,
            "werkzeug.wrappers": SimpleNamespace(Response=lambda body, **args: Mock(body=body, **args)),
            "cryptography.fernet": SimpleNamespace(InvalidToken=type("InvalidToken", (Exception,), {})),
        }

    def load(self, *, enabled=True):
        state = patch.dict("sys.modules", self.modules)
        state.start()
        self.addCleanup(state.stop)
        with patch.dict(os.environ, {"OPEN_PRACTICE_PORTAL_SCREEN": "1" if enabled else "0"}):
            return import_module("open_practice.patient_portal.web")

    def binding(self, web, role="guest"):
        self.command = Mock(return_value=nullcontext(self.owner))
        self.context = Context(role)
        self.save = Mock()
        self.host.screen_controller.return_value = web.PortalScreen(
            self.origin, self.command, Mock(return_value=self.context), Mock(return_value=("view", "guard")),
            self.save, Mock(return_value="Facility roster"),
        )

    def test_screen_is_absent_by_default(self):
        web = self.load(enabled=False)
        self.assertFalse(hasattr(web, "screen"))
        self.site.whitelist.assert_not_called()

    def test_guest_entry_and_forms_work_without_a_sign_in_client(self):
        web = self.load()
        self.binding(web)
        result = web.screen()
        self.assertEqual(result.status, 200)
        self.assertIn("No account is needed", result.body)
        self.assertEqual(result.body.count('action="/api/method/open_practice.patient_portal.web.screen"'), 2)
        self.assertNotIn("csrf_token", result.body)
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(result.headers["X-Frame-Options"], "DENY")
        self.host.controller.assert_not_called()
        self.owner.record_response.assert_called_once_with(result.body)
        self.save.assert_called_once_with(self.context, "view", "guard")
        result.set_cookie.assert_called_once_with(web.COOKIE, "view", max_age=900, secure=True, httponly=True,
                                                  samesite="Strict", path="/")

    def test_delayed_denial_only_retires_its_own_guest_task(self):
        web = self.load()
        for newer in (False, True):
            with self.subTest(newer=newer):
                self.binding(web)
                self.context.guest, self.context.kind, self.context.generation = "initial", "visit", "first"
                controller = self.host.screen_controller.return_value

                def restore(context, token):
                    if context is not self.context:
                        context.kind = "payment" if newer else "visit"
                        context.generation = "second" if newer else "first"
                        context.guest = "next" if newer else "initial"
                    return "view", "guard"

                controller.restore.side_effect = restore
                self.request.cookies = {web.COOKIE: "view"}
                self.request.method = "POST"
                data = {"op": "refresh", "guard": "guard", "generation": "first"}
                with patch.object(web, "form_fields", return_value=data), patch.object(
                    web.FormScreen, "handle", side_effect=Held()
                ):
                    reply = web.screen()
                self.assertEqual(reply.status, 403)
                reply.delete_cookie.assert_not_called()
                reply.set_cookie.assert_not_called()
                self.assertEqual(controller.restore.call_count, 2)
                if newer:
                    self.save.assert_not_called()
                else:
                    self.save.assert_called_once_with(Context("guest"), "view", "guard")

    def test_each_request_requires_the_same_enabled_site_and_https_origin(self):
        web = self.load()
        self.binding(web)
        self.site.conf.clear()
        with self.assertRaises(LookupError):
            web.screen()
        self.site.conf["open_practice_portal_screen"] = 1
        self.request.is_secure = False
        with self.assertRaises(LookupError):
            web.screen()
        self.host.screen_controller.assert_not_called()
        self.request.is_secure = True
        self.request.host = "second.test"
        with self.assertRaises(LookupError):
            web.screen()
        self.command.assert_not_called()

    def test_facility_view_is_separate_from_the_patient_view(self):
        web = self.load()
        self.site.session.user = "representative"
        self.binding(web, "facility")
        result = web.screen()
        self.assertEqual(result.body, "Facility roster")
        self.save.assert_not_called()
        result.set_cookie.assert_not_called()
        self.host.screen_controller.return_value.scope.side_effect = Held()
        self.assertEqual(web.screen().status, 403)

    def test_interrupted_commit_does_not_publish_a_cookie_or_result(self):
        web = self.load()
        self.binding(web)
        self.save.side_effect = InterruptedError()
        result = web.screen()
        self.assertEqual(result.status, 503)
        self.assertNotIn("No account is needed", result.body)
        self.assertIn('href="' + web.PATH + '"', result.body)
        result.set_cookie.assert_not_called()

    def household(self):
        from open_practice.patient_portal.accounts import Member
        from open_practice.patient_portal.family_intake import family_forms
        from open_practice.patient_portal.family_panel import FamilyPanel, HouseholdDraft
        from open_practice.patient_portal.registry_family_access import FamilyAccess
        from synthetic_site import ALICE, Site

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.registry = Site(folder.name)
        self.access = FamilyAccess("A", "west")
        with self.registry.connection() as db:
            self.access.install(db)
        children = [Member("child-" + str(i), "dependent") for i in range(3)]
        forms = family_forms([Member("self-ref", "self"), *children])
        draft = HouseholdDraft("opaque-key", tuple(zip(("<Parent>", "A", "B", "C"), forms)))
        self.load_draft = Mock(return_value=draft)
        web = self.load()
        self.site.session.user = "patient"
        self.site.sessions.get_csrf_token.return_value = "form-proof"
        self.context = Context("patient", identity=ALICE, signed_in=True)

        @contextmanager
        def command():
            with self.registry.command() as api:
                api.verification = None
                api.record_response = Mock()
                yield api

        self.host.screen_controller.return_value = web.PortalScreen(
            self.origin, command, Mock(return_value=self.context), Mock(return_value=("view", "guard")),
            Mock(), Mock(), family=FamilyPanel(self.access, self.load_draft))
        return web

    def family_post(self, web, op, **values):
        self.request.method = "POST"
        self.request.headers = {"Origin": self.origin}
        self.request.mimetype = "application/x-www-form-urlencoded"
        self.request.content_length = 180
        data = dict(op=op, guard="guard", csrf_token="form-proof")
        data.update(values)
        self.request.form = Mock()
        self.request.form.lists.return_value = [(k, [v]) for k, v in data.items()]
        self.request.form.to_dict.return_value = data
        return web.screen()

    def editor(self):
        from dataclasses import replace
        from open_practice.patient_portal.household_editor import install

        web = self.household()
        with self.registry.connection() as db:
            install(db)
        host = self.host.screen_controller
        host.return_value = replace(host.return_value, family=replace(host.return_value.family, load_draft=None))
        return web

    def revision(self, result):
        self.assertEqual(result.status, 200)
        return re.search(r'name="revision" value="([A-Za-z0-9_-]+)"', result.body)[1]

    def test_build_household_without_invitation_and_resume_after_restart(self):
        from open_practice.patient_portal.household_editor import review_labels
        from synthetic_site import STAFF, Site

        web = self.editor()
        page = self.family_post(web, "family_review")
        for i, label in enumerate(["<Parent>", "A", "B", "C"]):
            page = self.family_post(web, "family_add", label=label, relationship="dependent" if i else "self",
                                    revision=self.revision(page))
        self.assertIn("&lt;Parent&gt;", page.body)
        self.assertNotIn('value="self"', page.body)
        token = self.revision(page)
        self.registry = Site(self.registry.path.parent, reopen=True)
        self.assertEqual(self.revision(self.family_post(web, "family_review")), token)
        for _ in range(2):
            self.assertIn("Registration submitted", self.family_post(web, "family_register", revision=token).body)
        for table in ("family_access", "invites", "access", "household_drafts"):
            self.assertEqual(self.registry.count(table), 0)
        self.assertEqual(self.registry.count("family_intake"), 4)
        self.registry.change("INSERT INTO grants VALUES(?, 'A','west','review_intake')", STAFF)
        with self.registry.command() as api:
            with self.assertRaises(Held):
                review_labels(self.access, api, "lead")
            labels = review_labels(self.access, api, STAFF)
            pending = self.access.pending(api, STAFF)
            self.assertEqual([labels[ref] for ref, _ in pending], ["<Parent>", "A", "B", "C"])
            self.assertEqual([member.relationship for _, member in pending], ["self"] + ["dependent"] * 3)

    def pending_family(self):
        from synthetic_site import STAFF

        web = self.editor()
        for op in ("review_intake", "review_representation"):
            self.registry.change("INSERT INTO grants VALUES(?, 'A','west',?)", STAFF, op)
        page = self.family_post(web, "family_review")
        for label in ("<First>", "Second"):
            page = self.family_post(web, "family_add", label=label, relationship="dependent",
                                    revision=self.revision(page))
        submission = self.revision(page)
        page = self.family_post(web, "family_register", revision=submission)
        tokens = re.findall(r'name="revision" value="([0-9a-f]+)"', page.body)
        self.assertEqual(len(tokens), 2)
        self.assertIn("&lt;First&gt;", page.body)
        self.assertNotIn("<First>", page.body)
        with self.registry.command() as api:
            receipts = [ref for ref, _ in self.access.pending(api, STAFF)]
        for receipt in receipts:
            self.assertNotIn(receipt, page.body)
        return web, submission, tokens, receipts

    def test_withdraw_individual_pending_registration_after_restart(self):
        from open_practice.patient_portal.household_editor import review_labels
        from synthetic_site import ALICE, BOB, STAFF, Site

        web, submission, tokens, receipts = self.pending_family()
        self.registry = Site(self.registry.path.parent, reopen=True)
        self.context.identity = BOB
        self.assertNotIn("Pending registrations", self.family_post(web, "home").body)
        self.assertEqual(self.family_post(web, "family_withdraw", revision=tokens[0]).status, 403)
        self.context.identity = ALICE
        for fields in ({"csrf_token": ""}, {"guard": "other"}, {"patient": "a"}):
            self.assertEqual(self.family_post(web, "family_withdraw", revision=tokens[0], **fields).status, 403)
        for _ in range(2):
            page = self.family_post(web, "family_withdraw", revision=tokens[0])
            self.assertIn("Registration withdrawn.", page.body)
            self.assertNotIn("&lt;First&gt;", page.body)
            self.assertIn("Second", page.body)
        replay = self.family_post(web, "family_register", revision=submission)
        self.assertIn("No new request was created.", replay.body)
        self.assertNotIn("&lt;First&gt;", replay.body)
        self.assertIn("Second", replay.body)
        with self.registry.command() as api:
            self.assertEqual(review_labels(self.access, api, STAFF), {receipts[1]: "Second"})
            self.assertEqual([ref for ref, _ in self.access.pending(api, STAFF)], receipts[1:])
            self.assertEqual(api.sql("SELECT count(*) FROM audit WHERE outcome='withdrawn'").fetchone()[0], 1)
            with self.assertRaises(Held):
                self.access.match(api, STAFF, receipts[0], "a", evidence="old")
        self.family_post(web, "family_withdraw", revision=tokens[1])
        replay = self.family_post(web, "family_register", revision=submission)
        self.assertIn("No new request was created.", replay.body)
        self.assertNotIn("Pending registrations", replay.body)
        self.assertEqual(self.registry.count("family_intake"), 2)

    def test_pending_status_is_neutral_and_withdrawal_excludes_approval(self):
        from synthetic_site import STAFF, START

        web, _, tokens, receipts = self.pending_family()
        before = self.family_post(web, "home").body
        with self.registry.command() as api:
            self.access.match(api, STAFF, receipts[0], "a", evidence="match")
        self.assertEqual(self.family_post(web, "home").body, before)
        self.assertNotIn("Alice Test", before)
        self.assertEqual(self.family_post(web, "family_withdraw", revision=tokens[0]).status, 200)
        with self.registry.command() as api, self.assertRaises(Held):
            self.access.approve(api, STAFF, receipts[0], evidence="late", expires=START + 60, scheduling=True)
        self.assertEqual(self.registry.count("family_access"), 0)

    def test_stale_withdrawal_cannot_revoke_an_approved_registration(self):
        from synthetic_site import STAFF, START

        web, _, tokens, receipts = self.pending_family()
        with self.registry.command() as api:
            self.access.match(api, STAFF, receipts[0], "a", evidence="match")
            self.access.approve(api, STAFF, receipts[0], evidence="grant", expires=START + 60, scheduling=True)
        self.assertEqual(self.family_post(web, "family_withdraw", revision=tokens[0]).status, 403)
        page = self.family_post(web, "home")
        self.assertIn("Alice Test", page.body)
        self.assertNotIn("&lt;First&gt;", page.body)
        self.assertIn("Second", page.body)

    def test_editor_guards_cross_account_and_stale_edits(self):
        from synthetic_site import ALICE, BOB

        web = self.editor()
        token = self.revision(self.family_post(web, "family_review"))
        fields = dict(label="Test", revision=token, relationship="self")
        self.context.identity = BOB
        self.assertEqual(self.family_post(web, "family_add", **fields).status, 403)
        self.context.identity = ALICE
        added = self.family_post(web, "family_add", **fields)
        self.assertEqual(self.family_post(web, "family_add", **fields).status, 403)
        fields["revision"] = self.revision(added)
        self.assertEqual(self.family_post(web, "family_add", **fields).status, 403)
        removed = self.family_post(web, "family_undo", revision=fields["revision"])
        self.assertNotIn("Submit registration", removed.body)
        self.assertNotEqual(self.revision(removed), token)
        self.assertEqual(self.family_post(web, "family_register", revision=fields["revision"]).status, 403)
        self.assertEqual(self.registry.count("family_intake"), 0)

    def test_household_review_before_submission_and_independent_access(self):
        from synthetic_site import STAFF, START

        web = self.household()
        page = web.screen()
        self.assertIn("My Accounts", page.body)
        self.assertIn("Add Login", page.body)
        self.assertIn("Present invitation", page.body)
        self.load_draft.assert_not_called()
        review = self.family_post(web, "family_review").body
        self.assertIn("&lt;Parent&gt;", review)
        self.assertEqual(review.count("dependent</li>"), 3)
        for value in ("opaque-key", "child-0", "self-ref"):
            self.assertNotIn(value, review)
        revision = re.search(r'name="revision" value="([0-9a-f]+)"', review)[1]
        self.assertEqual(self.registry.count("family_intake"), 0)
        for _ in range(2):
            result = self.family_post(web, "family_register", revision=revision)
            self.assertIn("Registration submitted", result.body)
            self.assertNotIn("Alice Test", result.body)
        self.assertEqual(self.registry.count("family_intake"), 4)
        self.assertEqual(self.registry.count("access"), 0)
        for op in ("review_intake", "review_representation"):
            self.registry.change("INSERT INTO grants VALUES(?, 'A','west',?)", STAFF, op)
        with self.registry.command() as api:
            receipt, _ = self.access.pending(api, STAFF)[0]
            self.access.match(api, STAFF, receipt, "a", evidence="match")
            grant = self.access.approve(api, STAFF, receipt, evidence="decision", expires=START + 60, scheduling=True)
        result = self.family_post(web, "home")
        self.assertIn("Alice Test", result.body)
        self.assertIn("Scheduling available", result.body)
        self.assertNotIn(grant, result.body)
        with self.registry.connection() as db:
            count = db.execute("SELECT count(*) FROM audit WHERE action='my_accounts'").fetchone()[0]
            self.assertEqual(count, 1)
        self.registry.now += 60
        self.assertNotIn("Alice Test", self.family_post(web, "home").body)

    def test_household_rejects_changed_identity_draft_and_extra_fields(self):
        from dataclasses import replace
        from synthetic_site import ALICE, BOB

        web = self.household()
        for values in [{"csrf_token": "other"}, {"guard": "other"}, {"patient": "a"}]:
            self.assertEqual(self.family_post(web, "family_review", **values).status, 403)
        self.load_draft.assert_not_called()
        body = self.family_post(web, "family_review").body
        revision = re.search(r'name="revision" value="([0-9a-f]+)"', body)[1]
        self.context.identity = BOB
        self.assertEqual(self.family_post(web, "family_register", revision=revision).status, 403)
        self.context.identity = ALICE
        original = self.load_draft.return_value
        self.load_draft.return_value = replace(original, entries=original.entries[:-1])
        self.assertEqual(self.family_post(web, "family_register", revision=revision).status, 403)
        self.assertEqual(self.registry.count("family_intake"), 0)

    def test_authenticated_form_keeps_csrf_and_posts_back_to_the_application_screen(self):
        web = self.load()
        form = web.FormScreen(self.owner, Context("staff"), "guard")
        form.csrf = "form-proof"
        body = form.form("Confirm", "confirm")
        self.assertIn('name="csrf_token" value="form-proof"', body)
        self.assertIn('action="' + web.PATH + '"', body)

    def test_patient_sign_out_is_available_before_and_after_opening_record(self):
        web = self.load()
        for role, signed, show in (("guest", False, False), ("staff", False, False),
                                   ("verifier", False, False), ("patient", False, True),
                                   ("patient", True, True)):
            with self.subTest(role=role, signed=signed):
                view = web.FormScreen(None, Context(role, signed_in=signed), "guard")
                view.csrf = "form-proof"
                body = view.page("<p>Welcome</p>")
                self.assertEqual(body.count(">Sign out</button>"), int(show))
                if show:
                    self.assertLess(body.index(">Sign out</button>"), body.index("</header>"))
                    self.assertIn('name="csrf_token" value="form-proof"', body)
                    self.assertIn('name="op" value="sign_out"', body)
                    self.assertIn('name="guard" value="guard"', body)

    def post_sign_out(self):
        self.request.method = "POST"
        self.request.headers = {"Origin": self.origin}
        self.request.mimetype = "application/x-www-form-urlencoded"
        self.request.content_length = 64
        self.request.form = Mock()
        self.request.form.lists.return_value = [("op", ["sign_out"]), ("guard", ["guard"])]
        self.request.form.to_dict.return_value = {"op": "sign_out", "guard": "guard", "csrf_token": "form-proof"}
        self.site.sessions.get_csrf_token.return_value = "form-proof"
        self.site.session.user = "patient"
        self.modules["frappe.handler"] = Mock()
        self.modules["open_practice.patient_portal.sign_in"] = Mock()
        return self.modules["frappe.handler"].logout, self.modules["open_practice.patient_portal.sign_in"]._controller

    def test_sign_out_ends_local_access_and_offers_the_configured_keycloak_exit(self):
        logout, controller = self.post_sign_out()
        web = self.load()
        self.binding(web, "patient")
        controller.return_value.logout_link = (
            '<a href="https://id.example.test/logout">Finish signing out of Keycloak</a>')
        result = web.screen()
        logout.assert_called_once_with()
        self.assertEqual(result.status, 200)
        self.assertIn("Signed out of openPractice", result.body)
        notice = result.body.split('id="notice"', 1)[1].split("</div>", 1)[0]
        self.assertIn("Keycloak may still be signed in", notice)
        self.assertIn("Sign out of Keycloak before sharing this browser", notice)
        self.assertEqual(result.body.count("Keycloak may still be signed in"), 1)
        self.assertIn(controller.return_value.logout_link, result.body)
        self.assertNotIn("Open my record", result.body)
        self.assertNotIn("form-proof", result.body)
        result.delete_cookie.assert_called_once_with(
            web.COOKIE, path="/", secure=True, httponly=True, samesite="Strict")
        self.save.assert_not_called()
        self.owner.record_response.assert_not_called()

    def test_local_exit_still_works_when_portal_sign_in_is_disabled(self):
        logout, controller = self.post_sign_out()
        web = self.load()
        self.binding(web, "patient")
        controller.side_effect = self.site.DoesNotExistError
        result = web.screen()
        self.assertEqual(result.status, 200)
        logout.assert_called_once_with()
        self.assertIn("Signed out of openPractice", result.body)
        notice = result.body.split('id="notice"', 1)[1].split("</div>", 1)[0]
        self.assertIn("Keycloak may still be signed in", notice)
        self.assertIn("Sign out of Keycloak before sharing this browser", notice)
        self.assertEqual(result.body.count("Keycloak may still be signed in"), 1)
        self.assertIn("Keycloak may still be signed in", result.body)
        self.assertNotIn("Finish signing out", result.body)

    def test_companion_requires_a_separate_cookie_host(self):
        web = self.load()
        self.site.session.user = "patient"
        self.site.conf.update(open_practice_scheduling_phone="720.555.0130",
                              open_practice_billing_phone="720.555.0131")
        for portal, companion, visible in (
            ("practice.test", "practice.test", False),
            ("practice.test:8443", "PRACTICE.test:9443", False),
            ("practice.test", "practice.test.", False),
            ("127.0.0.1:8443", "127.1:9443", False),
            ("[::1]", "[0:0:0:0:0:0:0:1]:9443", False),
            ("practice.test", "[", False),
            ("practice.test", "healthlinc.example.test:9443", True),
        ):
            with self.subTest(portal=portal, companion=companion):
                self.origin = "https://" + portal
                self.request.host = portal
                self.site.conf["open_practice_healthlinc_url"] = f"https://{companion}/app"
                self.binding(web, "patient")
                self.context.signed_in = True
                response = web.screen()
                self.assertEqual(response.status, 200)
                self.assertEqual("Open HealthLinc" in response.body, visible)
                self.assertIn("Call scheduling", response.body)
                self.assertIn("Call billing", response.body)
                self.assertIn("Open my record", response.body)

    def test_practice_help_after_sign_out_and_on_guest_reopen(self):
        destination = "https://healthlinc.example.test/app"
        self.site.conf.update(open_practice_healthlinc_url=destination,
                              open_practice_scheduling_phone="+1 (720) 555-0130",
                              open_practice_billing_phone="720.555.0131")
        reopen = SimpleNamespace(**vars(self.request))
        logout, controller = self.post_sign_out()
        controller.return_value.logout_link = ""
        web = self.load()
        self.binding(web, "patient")
        self.context.signed_in = True
        view = web.FormScreen(self.owner, self.context, "guard", healthlinc_url=destination,
                              **web.practice_phones())
        view.csrf = "form-proof"
        self.assertIn("Open HealthLinc", view.page("<p>Visit</p>"))

        signed_out = web.screen()
        logout.assert_called_once_with()
        self.assertIn("Signed out of openPractice", signed_out.body)
        self.site.request = reopen
        self.site.session.user = "Guest"
        self.binding(web)
        guest = web.screen()
        self.assertIn("No account is needed", guest.body)

        for stage, response in (("sign-out", signed_out), ("reopen", guest)):
            with self.subTest(stage=stage):
                self.assertEqual(response.status, 200)
                self.assertIn('href="tel:+17205550130">Call scheduling</a>', response.body)
                self.assertIn('href="tel:7205550131">Call billing</a>', response.body)
                self.assertNotIn(destination, response.body)
                self.assertNotIn("Open HealthLinc", response.body)
                self.assertNotIn("Next appointment", response.body)
                self.assertNotIn("My balance", response.body)
