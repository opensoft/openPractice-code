"""Fast checks of the adapter that resolves staff grants from Frappe."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice.registry.context import RegistryAccessDenied

# The pinned bench acceptance verifies the same adapter with live Frappe.
with patch.dict("sys.modules", {"frappe": Mock()}):
    from open_practice.registry import frappe_context


class SyntheticPermissionError(Exception):
    pass


class FrappeContextTests(TestCase):
    def setUp(self):
        self.user = "synthetic-registry-user"
        self.practice = "synthetic-practice-a"
        self.office = "synthetic-office-a"
        self.capability = "patient.read"
        self.frappe = Mock()
        self.frappe.PermissionError = SyntheticPermissionError
        self.frappe.session = SimpleNamespace(
            user=self.user,
            sid="synthetic-session",
            data=SimpleNamespace(csrf_token="synthetic-csrf"),
        )
        self.frappe.local.request = SimpleNamespace(
            method="POST",
            cookies={"sid": "synthetic-session"},
            headers={"X-Frappe-CSRF-Token": "synthetic-csrf"},
        )
        self.frappe.db.get_value.side_effect = [1, self.office]
        self.binding = dict(name="synthetic-roster", party_id="synthetic-party", actor_kind="human")
        self.grant = dict(role="registrar", office=self.office)
        self.frappe.get_all.side_effect = [[self.binding], [self.grant]]
        patcher = patch.object(frappe_context, "frappe", self.frappe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def resolve(self):
        return frappe_context.resolve_staff_actor(
            self.user, practice_id=self.practice, capability=self.capability, office_id=self.office
        )

    def authorize(self):
        return frappe_context.authorize_request(
            practice_id=self.practice, capability=self.capability, office_id=self.office
        )

    def test_live_cookie_session_resolves_current_auditable_actor(self):
        actor = self.authorize()
        self.assertEqual((actor.roster_id, actor.role, actor.office_id),
                         ("synthetic-roster", "registrar", self.office))

    def test_nonhuman_binding_is_denied_before_staff_grant_lookup(self):
        for kind in ("agent", "integration"):
            for locked in (False, True):
                with self.subTest(kind=kind, locked=locked):
                    self.frappe.db.get_value.side_effect = [1, self.office]
                    lookup = self.frappe.db.get_values if locked else self.frappe.get_all
                    lookup.reset_mock()
                    lookup.side_effect = [[dict(self.binding, actor_kind=kind, party_id=None)], [self.grant]]
                    with self.assertRaises(RegistryAccessDenied):
                        frappe_context.resolve_staff_actor(
                            self.user, practice_id=self.practice, capability=self.capability,
                            office_id=self.office, for_update=locked,
                        )
                    self.assertEqual(lookup.call_count, 1)

    def test_inactive_practice_stops_before_roster_lookup(self):
        self.frappe.db.get_value.side_effect = [0]
        with self.assertRaises(RegistryAccessDenied):
            self.resolve()
        self.frappe.get_all.assert_not_called()

    def test_office_must_be_active_in_the_requested_practice(self):
        self.frappe.db.get_value.side_effect = [1, None]
        with self.assertRaises(RegistryAccessDenied):
            self.resolve()
        self.frappe.get_all.assert_not_called()

    def test_ambiguous_binding_fails_closed(self):
        self.frappe.get_all.side_effect = [[self.binding, self.binding]]
        with self.assertRaises(RegistryAccessDenied):
            self.resolve()

    def test_no_matching_policy_grant_fails_closed(self):
        self.frappe.get_all.side_effect = [[self.binding], [dict(role="registrar", office="synthetic-office-b")]]
        with self.assertRaises(RegistryAccessDenied):
            self.resolve()

    def test_header_auth_cannot_substitute_for_staff_cookie(self):
        self.frappe.local.request.headers["Authorization"] = "synthetic-token"
        with self.assertRaises(SyntheticPermissionError):
            self.authorize()
        self.frappe.get_all.assert_not_called()

    def test_missing_or_mismatched_cookie_is_denied(self):
        for cookies in ({}, {"sid": "synthetic-other-session"}):
            with self.subTest(cookies=cookies):
                self.frappe.local.request.cookies = cookies
                with self.assertRaises(SyntheticPermissionError):
                    self.authorize()
        self.frappe.get_all.assert_not_called()

    def test_get_cannot_enter_the_staff_command_adapter(self):
        self.frappe.local.request.method = "GET"
        with self.assertRaises(SyntheticPermissionError):
            self.authorize()
        self.frappe.get_all.assert_not_called()

    def test_csrf_header_must_match_an_initialized_session(self):
        for headers in ({}, {"X-Frappe-CSRF-Token": "synthetic-wrong"}):
            with self.subTest(headers=headers):
                self.frappe.local.request.headers = headers
                with self.assertRaises(SyntheticPermissionError):
                    self.authorize()
        self.frappe.get_all.assert_not_called()
