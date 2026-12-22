"""Branding is a display option. Signing in does not open financial records."""

import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from portal import BILLING_STATUS, PortalUI
from portal_model import FlutterPortal
from practice import PRACTICE, Practice


class ReferencePortalTests(TestCase):
    def test_display_name_never_changes_authority(self):
        with TemporaryDirectory() as data:
            site = Practice(data, display_name="Meds Rx & <Demo>")
            ui = PortalUI(site)
            login = ui.render()
            self.assertIn("Meds Rx &amp; &lt;Demo&gt;", login)
            self.assertNotIn("Billing", login)
            ui.sign_in("maya")
            account = ui.render()
            self.assertIn("Staff · Meds Rx &amp; &lt;Demo&gt;", account)
            self.assertIn(BILLING_STATUS, account)
            self.assertTrue(all(g.practice == PRACTICE for g in ui.session.my_accounts()))
            ui.sign_out()
            self.assertNotIn("Billing", ui.render())
            self.assertEqual(Practice(data).display_name, PRACTICE)

    def test_new_login_sees_only_an_unavailable_status(self):
        with TemporaryDirectory() as data:
            site = Practice(data, display_name="Meds Rx")
            ui = FlutterPortal(site)
            self.assertIn("Meds Rx", ui.render())
            site.verify()
            ui.sign_in("lea")
            sections = json.loads(ui.render())["sections"]
            billing, = [s for s in sections if s["heading"] == "Billing"]
            self.assertEqual(billing["lines"], [BILLING_STATUS])
            self.assertFalse(billing["actions"] or billing["choices"])
            self.assertFalse(ui.session.my_accounts())
            ui.sign_out()
            self.assertNotIn("Billing", ui.render())
