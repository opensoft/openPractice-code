import base64
import json
from time import time
from unittest import TestCase
from unittest.mock import patch

from open_practice import qa_teams_auth
from open_practice.openhr_adapter import FrappeClient


class StaffingQAAuthenticationTest(TestCase):
    def test_teams_requires_token_for_the_requested_synthetic_actor(self):
        settings = {"tenant": "qa-tenant", "app": "qa-app", "workers": {"RN-02": "manager", "RN-03": "float"}}
        claims = {"aud": "https://graph.microsoft.com", "tid": "qa-tenant", "appid": "qa-app",
                  "oid": "float", "scp": "Schedule.ReadWrite.All", "exp": time() + 900}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        token = "header." + encoded + ".signature"
        self.assertEqual(qa_teams_auth._check_token(token, settings, "float"), token)
        with self.assertRaises(qa_teams_auth.DeviceSignInError):
            qa_teams_auth._check_token(token, settings, "manager")

    @patch("open_practice.qa_teams_auth._post", return_value={"pending": True, "slow_down": True})
    def test_device_poll_honors_microsoft_backoff(self, post):
        state = {"secret": "device-secret", "expires": time() + 900, "poll_at": 0, "interval": 5}
        self.assertIsNone(qa_teams_auth.poll({}, state))
        self.assertIsNone(qa_teams_auth.poll({}, state))
        self.assertEqual(state["interval"], 10)
        post.assert_called_once()

    def test_internal_http_rest_transport_is_exactly_scoped(self):
        for url, site, allowed in (
            ("http://practicelab-backend:8000", "openhr.practicelab.internal", False),
            ("http://practicelab-backend:8000", "other.internal", True),
            ("http://other-backend:8000", "openhr.practicelab.internal", True),
        ):
            with self.subTest(url=url, site=site, allowed=allowed), self.assertRaises(ValueError):
                FrappeClient(url, "test-key", "test-secret", site_name=site, allow_practicelab_qa=allowed)
        FrappeClient("http://practicelab-backend:8000", "test-key", "test-secret",
                     site_name="openhr.practicelab.internal", allow_practicelab_qa=True)
