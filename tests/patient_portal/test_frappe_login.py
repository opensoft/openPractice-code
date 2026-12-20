"""Portal sign-in is a Frappe identity, separate from every practice decision."""

from dataclasses import replace
from hashlib import sha256
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import open_practice
from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.workflows import Held


with patch.dict(vars(open_practice), frappe_keycloak=Mock()), patch.dict("sys.modules", {"frappe": Mock()}):
    login = import_module("open_practice.patient_portal.frappe_login")


class FrappePortalLogin(TestCase):
    def setUp(self):
        self.provider = Keycloak("https://id.example.test/realms/practice", "portal")
        self.host = login.PortalLogin(self.provider, "https://practice.example.test", "/api/method/example.callback")
        self.person = self.provider._verified_subject("person")
        self.user = "member@example.test"
        api = self.site = Mock(STANDARD_USERS={"Guest", "Administrator"})
        api.request = SimpleNamespace(host="practice.example.test", is_secure=True, cookies={})
        api.session = SimpleNamespace(user="Guest", data={})
        api.local.login_manager.login_as.side_effect = self.enter
        api.db.get_value.side_effect = self.lookup
        self.enabled = True
        self.link = SimpleNamespace(local_user=self.user, issuer=self.provider.issuer, subject="person")
        self.enterContext(patch.object(login, "frappe", api))
        self.pending = {}
        self.oidc = Mock(IDENTITY="OpenPractice Identity", FLOW_SECONDS=600)
        self.oidc._valid_key.side_effect = lambda x: isinstance(x, str) and len(x) == 64
        self.oidc._digest.side_effect = lambda x: sha256(x.encode()).hexdigest()
        self.oidc._identity_name.side_effect = lambda issuer, sub: self.provider._verified_subject(sub).actor
        self.oidc._store.side_effect = lambda kind, key, row: self.pending.update({(kind, key): row})
        self.oidc._read.side_effect = self.read
        self.enterContext(patch.object(login, "oidc", self.oidc))
        self.exchange = self.enterContext(patch.object(Keycloak, "exchange", return_value=self.person))
        self.secret = Mock(return_value="fixture")

    def enter(self, user):
        self.site.session = SimpleNamespace(user=user, data={})

    def lookup(self, table, key, field, **kwargs):
        if table == "User":
            self.assertEqual((key, field), (self.user, "enabled"))
            return self.enabled
        self.assertEqual((table, key), (self.oidc.IDENTITY, self.person.actor))
        if field == "local_user":
            return self.link.local_user if self.link else None
        return self.link

    def read(self, kind, key, *, consume=False):
        return (self.pending.pop if consume else self.pending.get)((kind, key), None)

    def start(self):
        destination = urlsplit(self.host.begin())
        params = parse_qs(destination.query)
        self.assertEqual(params["redirect_uri"], [self.host.origin + self.host.callback])
        self.assertEqual(params["client_id"], [self.provider.client])
        self.assertEqual(params["scope"], ["openid"])
        cookie, value = self.site.local.cookie_manager.set_cookie.call_args.args
        self.site.request.cookies[cookie] = value
        return params["state"][0]

    def finish(self, state, *, host=None, error=None):
        return (host or self.host).complete(state, "synthetic", error, read_secret=self.secret)

    def test_only_identity_is_established_and_repeat_sign_in_keeps_it(self):
        self.assertEqual(self.finish(self.start()), self.person)
        self.assertEqual(self.host.current(self.user), self.person)
        self.assertEqual(self.finish(self.start()), self.person)
        self.assertEqual(self.exchange.call_args.kwargs["callback"], self.host.callback)
        self.assertEqual(list(self.site.session.data), [login.SESSION_KEY])
        self.assertEqual(set(self.site.session.data[login.SESSION_KEY]), {"actor", "scope"})
        self.assertEqual(self.site.local.session_obj.update.call_count, 2)
        self.site.db.commit.assert_not_called()

    def test_configuration_change_requires_a_fresh_sign_in(self):
        state = self.start()
        for other in (replace(self.host, callback="/api/method/other.callback"),
                      replace(self.host, provider=replace(self.provider, client="other"))):
            with self.assertRaises(Held):
                self.finish(state, host=other)
        self.exchange.assert_not_called()
        self.finish(state)
        with self.assertRaises(Held):
            replace(self.host, provider=replace(self.provider, client="other")).current(self.user)

    def test_pending_response_belongs_to_the_initiating_browser_and_is_used_once(self):
        state = self.start()
        cookie = self.site.request.cookies.pop(login.FLOW_COOKIE)
        with self.assertRaises(Held):
            self.finish(state)
        self.site.request.cookies[login.FLOW_COOKIE] = cookie
        self.finish(state)
        with self.assertRaises(Held):
            self.finish(state)
        self.exchange.assert_called_once()

    def test_cancelled_sign_in_does_not_contact_the_provider(self):
        state = self.start()
        with self.assertRaises(Held):
            self.finish(state, error="cancelled")
        self.assertFalse(self.pending)
        self.secret.assert_not_called()
        self.exchange.assert_not_called()
        self.site.local.login_manager.login_as.assert_not_called()

    def test_unlinked_or_disabled_account_never_starts_a_session(self):
        self.enabled = False
        with self.assertRaises(Held):
            self.finish(self.start())
        self.enabled, self.link = True, None
        with self.assertRaises(Held):
            self.finish(self.start())
        self.site.local.login_manager.login_as.assert_not_called()

    def test_authorized_view_requires_the_current_local_link(self):
        self.finish(self.start())
        self.link = None
        with self.assertRaises(Held):
            self.host.current(self.user)

    def test_http_and_other_site_requests_do_not_start_a_flow(self):
        with self.assertRaises(ValueError):
            replace(self.host, origin="http://practice.example.test")
        self.site.request.is_secure = False
        with self.assertRaises(Held):
            self.start()
        self.site.request.is_secure = True
        self.site.request.host = "other.example.test"
        with self.assertRaises(Held):
            self.start()
        self.assertFalse(self.pending)

    def test_site_can_decline_a_linked_user_before_creating_the_local_session(self):
        admit = Mock(return_value=False)
        self.host = replace(self.host, admit_user=admit)
        for decision in (False, None, 1):
            admit.return_value = decision
            with self.assertRaises(Held):
                self.finish(self.start())
            admit.assert_called_with(self.user)
            self.assertEqual(self.site.session.user, "Guest")
        self.site.local.login_manager.login_as.assert_not_called()
        self.site.local.session_obj.update.assert_not_called()

    def test_current_membership_is_checked_after_the_original_sign_in(self):
        admit = Mock(return_value=True)
        self.host = replace(self.host, admit_user=admit)
        self.assertEqual(self.finish(self.start()), self.person)
        self.assertEqual(self.host.current(self.user), self.person)
        admit.return_value = False
        with self.assertRaises(Held):
            self.host.current(self.user)
        self.assertEqual(admit.call_count, 3)

    def test_two_entry_points_on_the_same_realm_require_their_own_sign_in(self):
        staff = replace(self.provider, client="practice-staff")
        self.host = replace(self.host, provider=staff, callback="/api/method/office.staff.callback",
                            admit_user=lambda user: user == self.user)
        self.provider = staff
        self.person = staff._verified_subject("person")
        self.exchange.return_value = self.person
        self.assertEqual(self.finish(self.start()), self.person)
        self.assertEqual(self.host.current(self.user), self.person)
        portal = replace(self.host, provider=replace(staff, client="portal"),
                         callback="/api/method/office.portal.callback")
        with self.assertRaises(Held):
            portal.current(self.user)
        self.assertEqual(self.host.current(self.user), self.person)
