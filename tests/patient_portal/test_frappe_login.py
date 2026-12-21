"""Portal sign-in is a Frappe identity, separate from every practice decision."""

from contextlib import ExitStack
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
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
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
        self.stack.enter_context(patch.object(login, "frappe", api))
        self.pending = {}
        self.oidc = Mock(IDENTITY="OpenPractice Identity", FLOW_SECONDS=600)
        self.oidc._valid_key.side_effect = lambda x: isinstance(x, str) and len(x) == 64
        self.oidc._digest.side_effect = lambda x: sha256(x.encode()).hexdigest()
        self.oidc._identity_name.side_effect = lambda issuer, sub: self.provider._verified_subject(sub).actor
        self.oidc._store.side_effect = lambda kind, key, row: self.pending.update({(kind, key): row})
        self.oidc._read.side_effect = self.read
        self.stack.enter_context(patch.object(login, "oidc", self.oidc))
        self.exchange = self.stack.enter_context(patch.object(Keycloak, "exchange", return_value=self.person))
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

    def site_login(self, **settings):
        self.site.DoesNotExistError = LookupError
        self.site.conf = {"open_practice_portal_sign_in": 1, "open_practice_portal_keycloak": dict(
            origin=self.host.origin, issuer=self.provider.issuer, client=self.provider.client)}
        self.site.conf["open_practice_portal_keycloak"].update(settings)
        return login.PortalLogin.for_site(admit_user=lambda user: user == self.user)

    def test_one_worker_uses_each_sites_origin_issuer_client_and_fixed_return(self):
        first = self.site_login()
        other = self.site_login(origin="https://second.test", issuer="https://id.test/realms/second",
                                client="second-portal")
        self.assertEqual(first.provider, self.provider)
        self.assertEqual(first.origin, self.host.origin)
        self.assertEqual(other.provider, Keycloak("https://id.test/realms/second", "second-portal"))
        self.site.request.host = "second.test"
        redirect = urlsplit(other.begin())
        self.assertEqual(redirect.netloc, "id.test")
        self.assertEqual(parse_qs(redirect.query)["redirect_uri"],
                         ["https://second.test/api/method/open_practice.patient_portal.sign_in.callback"])
        with self.assertRaises(Held):
            first.begin()

    def test_site_change_requires_a_new_flow_and_a_new_session(self):
        self.host = self.site_login()
        state = self.start()
        with self.assertRaises(Held):
            self.finish(state, host=self.site_login(client="other"))
        self.secret.assert_not_called()
        self.finish(state, host=self.site_login())
        for other in (self.site_login(client="other"), self.site_login(issuer="https://id.test/realms/new")):
            with self.assertRaises(Held):
                other.current(self.user)
        self.assertEqual(self.site_login().current(self.user), self.person)

    def test_unconfigured_portal_never_inherits_staff_or_previous_registration(self):
        self.site_login()
        for config in (None, {}, True, {"origin": self.host.origin}):
            self.site.conf["open_practice_portal_keycloak"] = config
            self.site.conf["open_practice_keycloak_client"] = "staff"
            with self.assertRaises(LookupError):
                login.PortalLogin.for_site(admit_user=lambda _: True)
        for fields in (dict(origin="http://site.test"), dict(issuer=""), dict(client=17),
                       dict(client="  "), dict(secret="fixture"), dict(callback="/another")):
            with self.subTest(fields=fields), self.assertRaises(LookupError):
                self.site_login(**fields)
        self.site_login()
        with self.assertRaises(LookupError):
            login.PortalLogin.for_site(admit_user=None)
        self.site.conf["open_practice_portal_sign_in"] = 0
        with self.assertRaises(LookupError):
            login.PortalLogin.for_site(admit_user=lambda _: True)
        self.secret.assert_not_called()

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

    def native_login(self):
        self.enter(self.user)
        self.site.conf = {"open_practice_portal_native_staff": 1, "open_practice_portal_invitations": 1}
        self.stack.enter_context(patch.dict("os.environ", {"OPEN_PRACTICE_PORTAL_INVITATIONS": "1"}))
        self.oidc.CALLBACK = "/api/method/open_practice.frappe_keycloak.callback"
        self.oidc.staff_sso_required.return_value = True
        settings = (self.host.origin, self.provider.issuer, "staff")
        self.oidc.configuration.return_value = (*settings, "local-test")
        return settings

    def test_existing_staff_sign_in_records_only_an_actor_and_scope(self):
        settings = self.native_login()
        login.remember_native_staff(self.user, settings, "person")
        expected = Keycloak(settings[1], "staff")._verified_subject("person")
        self.assertEqual(login.current_native_staff(self.user), expected)
        self.assertEqual(list(self.site.session.data), [login.SESSION_KEY])
        self.assertEqual(set(self.site.session.data[login.SESSION_KEY]), {"actor", "scope"})
        self.site.local.login_manager.login_as.assert_not_called()
        self.site.db.commit.assert_not_called()
        with self.assertRaises(Held):
            self.host.current(self.user)

    def test_new_staff_binding_requires_the_same_session_user_and_current_link(self):
        settings = self.native_login()
        for user in ("Guest", "another@example.test"):
            with self.assertRaises(Held):
                login.remember_native_staff(user, settings, "person")
        self.link.local_user = "another@example.test"
        with self.assertRaises(Held):
            login.remember_native_staff(self.user, settings, "person")
        self.assertFalse(self.site.session.data)
        self.site.local.session_obj.update.assert_not_called()

    def test_native_staff_link_and_client_are_rechecked_after_login(self):
        settings = self.native_login()
        login.remember_native_staff(self.user, settings, "person")
        self.oidc.configuration.return_value = (*settings[:2], "other", "local-test")
        with self.assertRaises(Held):
            login.current_native_staff(self.user)
        self.oidc.configuration.return_value = (*settings, "local-test")
        self.link = None
        with self.assertRaises(Held):
            login.current_native_staff(self.user)

    def test_disabling_native_staff_does_not_change_login_or_restore_a_portal_identity(self):
        settings = self.native_login()
        for field in list(self.site.conf):
            with patch.dict(self.site.conf, {field: 0}):
                login.remember_native_staff(self.user, settings, "person")
        with patch.dict("os.environ", {"OPEN_PRACTICE_PORTAL_INVITATIONS": "0"}):
            login.remember_native_staff(self.user, settings, "person")
        self.oidc.staff_sso_required.return_value = False
        login.remember_native_staff(self.user, settings, "person")
        self.site.local.session_obj.update.assert_not_called()
        self.assertFalse(self.site.session.data)
        self.oidc.staff_sso_required.return_value = True
        login.remember_native_staff(self.user, settings, "person")
        self.site.conf.clear()
        with self.assertRaises(Held):
            login.current_native_staff(self.user)

    def test_portal_return_cannot_stand_in_for_native_staff_sign_in(self):
        self.native_login()
        self.enter("Guest")
        self.finish(self.start())
        with self.assertRaises(Held):
            login.current_native_staff(self.user)

    def test_native_hint_is_sent_only_to_the_configured_realm(self):
        settings = self.native_login()
        config = (*settings, "local-test")
        fields = {"client_id": "staff", "login_hint": self.user, "code_challenge_method": "S256"}
        post = self.oidc.requests.post
        reply = post.return_value
        reply.status_code = 201
        uri = "urn:ietf:params:oauth:request_uri:synthetic"
        reply.json.return_value = {"request_uri": uri, "expires_in": 60}
        self.assertEqual(login.native_staff_request(config, fields), {"client_id": "staff", "request_uri": uri})
        post.assert_called_once_with(settings[1] + "/protocol/openid-connect/ext/par/request",
                                     auth=("staff", "local-test"), data=fields, allow_redirects=False, timeout=(5, 10))

    def test_native_push_failure_does_not_redirect_using_the_email(self):
        config = (*self.native_login(), "local-test")
        self.site.ValidationError = ValueError
        post = self.oidc.requests.post
        self.oidc.requests.RequestException = OSError
        fields = {"login_hint": self.user}
        uri = "urn:ietf:params:oauth:request_uri:test"
        for code, payload in ((302, None), (500, {}), (201, None), (201, []),
                              (201, {"request_uri": uri, "expires_in": 0}),
                              (201, {"request_uri": self.user, "expires_in": 60})):
            post.return_value.status_code = code
            post.return_value.json.return_value = payload
            with self.assertRaisesRegex(ValueError, "temporarily unavailable"):
                login.native_staff_request(config, fields)
        post.side_effect = OSError("Interrupted")
        with self.assertRaisesRegex(ValueError, "temporarily unavailable"):
            login.native_staff_request(config, fields)

    def test_ordinary_sign_in_keeps_its_existing_prefill(self):
        config = (*self.native_login(), "local-test")
        self.site.conf.clear()
        fields = {"login_hint": self.user}
        self.assertEqual(login.native_staff_request(config, fields), fields)
        self.oidc.requests.post.assert_not_called()
