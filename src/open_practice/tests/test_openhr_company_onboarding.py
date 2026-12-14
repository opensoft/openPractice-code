"""Connector checks that do not need a running Frappe site."""

import json
import runpy
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from open_practice.openhr_company import REQUEST_FIELD, CompanyConflict, CompanyConnector, CompanyUnavailable


REQUEST_ID = "bc7233537b4544e39a90db8bc5ccbc69"
COMPANY = "Synthetic Solo LLC"


class CompanyConnectorTest(unittest.TestCase):
    def setUp(self):
        self.connector = CompanyConnector("https://openhr.test.invalid", "test-key:test-secret")
        self.received = []

    def find(self, path, payload=None):
        self.received.append((path, payload))
        filters = parse_qs(urlsplit(path).query)["filters"][0]
        self.assertEqual(json.loads(filters), [[REQUEST_FIELD, "=", REQUEST_ID]])

    def test_retry_recovers_company_after_lost_response(self):
        remote = []
        submitted = Mock()

        def send(path, payload=None, *, timeout=None):
            if payload is not None:
                self.received.append((path, payload))
                submitted.assert_called_once()
                self.assertEqual(payload[REQUEST_FIELD], REQUEST_ID)
                remote.append({"name": payload["company_name"], "is_group": 0, REQUEST_FIELD: REQUEST_ID})
                raise CompanyUnavailable("Response lost")
            self.find(path)
            return remote

        self.connector._request = send
        with self.assertRaises(CompanyUnavailable):
            self.connector.create_or_recover(REQUEST_ID, COMPANY, submitted=False, mark_submitted=submitted)
        company = self.connector.create_or_recover(REQUEST_ID, COMPANY, submitted=True, mark_submitted=submitted)

        self.assertEqual(company, COMPANY)
        self.assertEqual(len(remote), 1)
        self.assertEqual(sum(payload is not None for _, payload in self.received), 1)

    @patch("open_practice.openhr_company.sleep")
    def test_overlapping_create_waits_for_the_original_company(self, pause):
        remote = {"name": COMPANY, "is_group": 0, REQUEST_FIELD: REQUEST_ID}
        self.connector._request = Mock(side_effect=[[], [], [remote]])
        mark_submitted = Mock()

        company = self.connector.create_or_recover(
            REQUEST_ID, COMPANY, submitted=True, mark_submitted=mark_submitted,
        )

        self.assertEqual(company, COMPANY)
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(self.connector._request.call_count, 3)
        for request in self.connector._request.call_args_list:
            self.assertEqual(len(request.args), 1)
            self.find(request.args[0])
        mark_submitted.assert_not_called()

    @patch("open_practice.openhr_company.sleep")
    @patch("open_practice.openhr_company.monotonic", side_effect=[0, 0, 8])
    def test_an_unresolved_retry_does_not_issue_another_create(self, clock, pause):
        self.connector._request = Mock(return_value=[])
        mark_submitted = Mock()
        with self.assertRaises(CompanyUnavailable):
            self.connector.create_or_recover(REQUEST_ID, COMPANY, submitted=True, mark_submitted=mark_submitted)
        self.connector._request.assert_called_once()
        self.find(self.connector._request.call_args.args[0])
        mark_submitted.assert_not_called()

    def test_unverified_lookup_cannot_authorize_creation_or_recovery(self):
        valid = {"name": COMPANY, "is_group": 0, REQUEST_FIELD: REQUEST_ID}
        invalid = [
            None, "incomplete", {"is_group": 0, REQUEST_FIELD: REQUEST_ID},
            {"name": COMPANY, REQUEST_FIELD: REQUEST_ID}, {"name": COMPANY, "is_group": 0},
            *[dict(valid, is_group=value) for value in (None, "", {}, 2, 0.0)],
            *[{**valid, REQUEST_FIELD: value} for value in (None, "", " ", 7)],
            *[dict(valid, name=value) for value in ("", " ", " padded ", 7, None, "x" * 141)],
        ]
        for row in invalid:
            for submitted in (False, True):
                with self.subTest(row=row, submitted=submitted):
                    send = Mock(return_value=[row])
                    self.connector._request = send
                    mark = Mock()
                    with self.assertRaises(CompanyUnavailable):
                        self.connector.create_or_recover(
                            REQUEST_ID, COMPANY, submitted=submitted, mark_submitted=mark,
                        )
                    mark.assert_not_called()
                    send.assert_called_once()
                    self.find(*send.call_args.args)

    def test_incomplete_readback_after_create_reconciles_without_a_second_write(self):
        valid = {"name": COMPANY, "is_group": 0, REQUEST_FIELD: REQUEST_ID}
        send = Mock(side_effect=[[], valid, [dict(valid, name="")], [valid]])
        self.connector._request = send
        mark = Mock()
        with self.assertRaises(CompanyUnavailable):
            self.connector.create_or_recover(REQUEST_ID, COMPANY, submitted=False, mark_submitted=mark)
        company = self.connector.create_or_recover(REQUEST_ID, COMPANY, submitted=True, mark_submitted=mark)
        self.assertEqual(company, COMPANY)
        mark.assert_called_once()
        self.assertEqual([len(call.args) for call in send.call_args_list], [1, 2, 1, 1])
        self.assertEqual(send.call_args_list[1].args[1][REQUEST_FIELD], REQUEST_ID)

    def test_incomplete_link_response_is_unresolved(self):
        for response in (
            None, [], "incomplete", {"is_group": 0},
            {"name": COMPANY, REQUEST_FIELD: None},
            *[{"name": COMPANY, REQUEST_FIELD: None, "is_group": flag} for flag in (None, "", {}, 2, 0.0)],
            *[{"name": COMPANY, REQUEST_FIELD: owner, "is_group": 0} for owner in (7, " ")],
        ):
            with self.subTest(response=response):
                self.connector._request = Mock(return_value=response)
                with self.assertRaises(CompanyUnavailable):
                    self.connector.link(COMPANY, REQUEST_ID)
                self.connector._request.assert_called_once_with("/Synthetic%20Solo%20LLC")

    def test_conflicting_companies_still_require_review(self):
        valid = {"name": COMPANY, "is_group": 0, REQUEST_FIELD: REQUEST_ID}
        for rows in ([valid, valid], [dict(valid, is_group=1)], [{**valid, REQUEST_FIELD: "other"}]):
            with self.subTest(rows=rows):
                self.connector._request = Mock(return_value=rows)
                mark = Mock()
                with self.assertRaises(CompanyConflict):
                    self.connector.create_or_recover(REQUEST_ID, COMPANY, submitted=False, mark_submitted=mark)
                mark.assert_not_called()
                self.connector._request.assert_called_once()

    def test_ineligible_detail_stops_before_the_ownership_lookup(self):
        for row, error in (
            ({"name": COMPANY, "is_group": 0.0}, CompanyUnavailable),
            ({"name": COMPANY, "is_group": 1}, CompanyConflict),
            ({"name": COMPANY, "is_group": True}, CompanyConflict),
            ({"name": "Another Company", "is_group": 0}, CompanyConflict),
        ):
            with self.subTest(row=row):
                self.connector._request = Mock(return_value=row)
                with self.assertRaises(error):
                    self.connector.link(COMPANY, REQUEST_ID)
                self.connector._request.assert_called_once_with("/Synthetic%20Solo%20LLC")

    def test_link_verifies_an_omitted_custom_field_by_exact_company_id(self):
        partial = {"name": COMPANY, "is_group": 0}
        for rows, error in (
            ([{**partial, REQUEST_FIELD: None}], None),
            ([{**partial, REQUEST_FIELD: REQUEST_ID}], None),
            ([{**partial, REQUEST_FIELD: "different"}], CompanyConflict),
            ([{**partial, REQUEST_FIELD: None, "name": "Another Company"}], CompanyConflict),
            ([{**partial, REQUEST_FIELD: None, "is_group": 1}], CompanyConflict),
            ([], CompanyUnavailable),
            ([partial], CompanyUnavailable),
            ([None], CompanyUnavailable),
            ([partial, partial], CompanyConflict),
        ):
            with self.subTest(rows=rows):
                send = Mock(side_effect=[partial, rows])
                self.connector._request = send
                if error:
                    with self.assertRaises(error):
                        self.connector.link(COMPANY, REQUEST_ID)
                else:
                    self.assertEqual(self.connector.link(COMPANY, REQUEST_ID), COMPANY)
                document, lookup = send.call_args_list
                self.assertEqual(document.args, ("/Synthetic%20Solo%20LLC",))
                self.assertEqual(len(lookup.args), 1)
                query = parse_qs(urlsplit(lookup.args[0]).query)
                self.assertEqual(json.loads(query["filters"][0]), [["name", "=", COMPANY]])
                self.assertIn(REQUEST_FIELD, json.loads(query["fields"][0]))

    def test_link_uses_the_exact_id_and_does_not_write_to_openhr(self):
        for owner in (None, "", REQUEST_ID):
            with self.subTest(owner=owner):
                row = {"name": COMPANY, "is_group": 0, REQUEST_FIELD: owner}
                self.connector._request = Mock(return_value=row)
                self.assertEqual(self.connector.link(COMPANY, REQUEST_ID), COMPANY)
                self.connector._request.assert_called_once_with("/Synthetic%20Solo%20LLC")

    def test_boolean_checkbox_flags_match_the_integer_flags(self):
        for flag in (False, True):
            with self.subTest(flag=flag):
                row = {"name": COMPANY, "is_group": flag, REQUEST_FIELD: REQUEST_ID}
                self.connector._request = Mock(side_effect=[[row], row])
                if flag:
                    with self.assertRaises(CompanyConflict):
                        self.connector._find_request(REQUEST_ID)
                    with self.assertRaises(CompanyConflict):
                        self.connector.link(COMPANY, REQUEST_ID)
                else:
                    self.assertEqual(self.connector._find_request(REQUEST_ID), COMPANY)
                    self.assertEqual(self.connector.link(COMPANY, REQUEST_ID), COMPANY)

    def test_link_conflicts_require_review_without_writing_to_openhr(self):
        valid = {"name": COMPANY, "is_group": 0, REQUEST_FIELD: None}
        for response in (dict(valid, name="Other"), dict(valid, is_group=1), {**valid, REQUEST_FIELD: "other"}):
            with self.subTest(response=response):
                self.connector._request = Mock(return_value=response)
                with self.assertRaises(CompanyConflict):
                    self.connector.link(COMPANY, REQUEST_ID)
                self.connector._request.assert_called_once_with("/Synthetic%20Solo%20LLC")


class PracticeDraftTest(unittest.TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.frappe.whitelist.side_effect = lambda **_: lambda fn: fn
        self.frappe.session.user = "admin@example.invalid"
        self.frappe.PermissionError = PermissionError
        modules = {
            "frappe": self.frappe, "frappe.utils": Mock(),
            "open_practice.frappe_session_desk": Mock(),
        }
        with patch.dict("sys.modules", modules):
            source = Path(__file__).parents[1] / "frappe_practice_onboarding.py"
            self.draft = runpy.run_path(str(source))["_draft"]

    def test_first_save_does_not_lock_an_empty_admin_index_range(self):
        self.frappe.db.get_value.return_value = None
        self.assertIsNone(self.draft(lock=True))
        self.frappe.db.get_value.assert_called_once_with(
            "OpenPractice Practice Setup", {"practice_admin": self.frappe.session.user},
        )
        self.frappe.get_doc.assert_not_called()

    def test_mutation_locks_the_existing_practice_by_primary_key(self):
        self.frappe.db.get_value.return_value = "practice-a"
        practice = self.frappe.get_doc.return_value
        practice.practice_admin = self.frappe.session.user
        self.assertIs(self.draft(lock=True), practice)
        self.frappe.get_doc.assert_called_once_with("OpenPractice Practice Setup", "practice-a", for_update=True)

    def test_reassigned_practice_is_refused_after_the_lock(self):
        self.frappe.db.get_value.return_value = "practice-a"
        self.frappe.get_doc.return_value.practice_admin = "other@example.invalid"
        with self.assertRaises(PermissionError):
            self.draft(lock=True)

    def test_connection_checks_the_saved_legal_entity_under_lock(self):
        runtime = self.draft.__globals__
        self.frappe.get_roles.return_value = [runtime["ROLE"]]
        self.frappe.throw.side_effect = ValueError
        runtime["self_service_creator"] = lambda user: False
        connector = Mock(site="openhr.example.invalid")
        runtime["_connector"] = Mock(return_value=connector)
        self.frappe.db.get_value.return_value = "practice-a"
        draft = self.frappe.get_doc.return_value
        draft.practice_admin = self.frappe.session.user
        draft.legal_entity_name = "Synthetic Group LLC"
        draft.request_id = REQUEST_ID
        draft.openhr_company = draft.openhr_site = None
        draft.create_submitted = 0
        connect = runtime["connect_company"]
        link = "Link existing Company"
        for mode, entity, confirmed in (
            (link, None, True), (link, "Previous LLC", True),
            (link, draft.legal_entity_name, False),
            ("Create Company", "Previous LLC", False), ("Create Company", None, False),
        ):
            with self.subTest(mode=mode, entity=entity, confirmed=confirmed):
                self.frappe.get_doc.reset_mock()
                with self.assertRaises(ValueError):
                    connect(mode, company_id=COMPANY, confirmed=confirmed, legal_entity_name=entity)
                self.frappe.get_doc.assert_called_once_with("OpenPractice Practice Setup", "practice-a", for_update=True)
                runtime["_connector"].assert_not_called()
                draft.save.assert_not_called()

        connector.link.return_value = COMPANY
        connect(link, company_id=COMPANY, confirmed=True, legal_entity_name=draft.legal_entity_name)
        connector.link.assert_called_once_with(COMPANY, REQUEST_ID)
        connector.create_or_recover.assert_not_called()
        self.assertEqual(draft.openhr_company, COMPANY)
        draft.save.assert_called_once_with(ignore_permissions=True)

    def test_company_response_is_bound_to_the_original_practice_and_request(self):
        runtime = self.draft.__globals__
        self.frappe.get_roles.return_value = [runtime["ROLE"]]
        connector = Mock(site="openhr.example.invalid")
        runtime["_connector"] = lambda: connector
        for owner_changed, replacement, request_changed in (
            (True, None, False), (True, "practice-b", False), (False, "practice-a", True),
        ):
            with self.subTest(owner_changed=owner_changed, replacement=replacement, request_changed=request_changed):
                user = self.frappe.session.user
                original = Mock(practice_admin=user, request_id=REQUEST_ID, create_submitted=1,
                                openhr_company=None, openhr_site=connector.site)
                original.name = "practice-a"
                current = Mock(practice_admin="other@example.invalid" if owner_changed else user,
                               request_id="different" if request_changed else REQUEST_ID, openhr_company=None)
                other = Mock(practice_admin=user, openhr_company=None)
                self.frappe.db.get_value.return_value = original.name
                self.frappe.get_doc.side_effect = None
                self.frappe.get_doc.return_value = original

                def respond(*args, **kwargs):
                    self.frappe.db.get_value.return_value = replacement
                    self.frappe.get_doc.side_effect = lambda _, name, **kw: current if name == original.name else other
                    return COMPANY

                connector.create_or_recover.side_effect = respond
                with self.assertRaises(PermissionError):
                    runtime["connect_company"]("Create Company")
                self.frappe.get_doc.assert_called_with("OpenPractice Practice Setup", original.name, for_update=True)
                for record in (current, other):
                    record.save.assert_not_called()
                    self.assertIsNone(record.openhr_company)
