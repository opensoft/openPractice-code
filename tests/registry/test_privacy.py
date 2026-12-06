"""Synthetic communication policy acceptance at the registry delivery boundary."""

from unittest import TestCase

from open_practice.registry.privacy import choose_destination, parse_instruction
from open_practice.registry.transport import ApiFault


HOME = {"use": "home", "lines": ["10 Synthetic Home Street"], "city": "Denver", "region": "CO",
        "country": "US", "preferred": True, "postal_code": "80202"}
ALT = {**HOME, "use": "mailing", "lines": ["PO Box 100"]}
PHONE = {"use": "mobile", "number": "555-010-0100", "preferred": True}
EMAIL = {"address": "contact@registry.test"}


def instruction(*codes, alternates=None, **fields):
    return parse_instruction({"restrictions": list(codes), "source_ref": "synthetic-person-instruction",
                              "alternate_channels": alternates or {}, **fields})


class ContactPrivacyTests(TestCase):
    def test_restriction_follows_patient_to_guarantor(self):
        policy = instruction("no_home_mail", alternates={"postal_address": ALT})
        for role in ("patient", "guarantor"):
            with self.subTest(role=role):
                self.assertEqual(choose_destination(role, "postal_mail", [policy], [HOME], [HOME]), ALT)
                no_alternate = instruction("no_home_mail")
                self.assertIsNone(choose_destination(role, "postal_mail", [no_alternate], [HOME], [HOME]))

    def test_home_address_cannot_be_relabelled_as_a_safe_alternate(self):
        relabelled = {**HOME, "use": "mailing", "lines": ["10 SYNTHETIC HOME STREET."],
                      "postal_code": "80202-0000", "preferred": False}
        policy = instruction("no_home_mail", alternates={"postal_address": relabelled})
        self.assertIsNone(choose_destination("guarantor", "postal_mail", [policy], [], [HOME]))

    def test_only_an_explicit_exception_changes_one_roles_rules(self):
        policy = instruction("no_home_mail", except_role="guarantor")
        self.assertIsNone(choose_destination("patient", "postal_mail", [policy], [HOME], [HOME]))
        self.assertEqual(choose_destination("guarantor", "postal_mail", [policy], [HOME], [HOME]), HOME)
        independent = instruction("no_home_mail")
        self.assertIsNone(choose_destination("guarantor", "postal_mail", [policy, independent], [HOME], [HOME]))

    def test_prohibitions_outrank_alternates_and_apply_only_to_their_channel(self):
        restricted = instruction("no_voicemail", "no_text_messages", "no_email",
                                 alternates={"phone": PHONE, "email": EMAIL})
        for channel, contact in (("voicemail", PHONE), ("text_message", PHONE), ("email", EMAIL)):
            with self.subTest(channel=channel):
                self.assertIsNone(choose_destination("patient", channel, [restricted], [contact]))
        self.assertEqual(choose_destination("patient", "voice_call", [restricted], []), PHONE)

    def test_alternate_only_and_conflicting_alternates_fail_closed(self):
        restricted = instruction("alternate_channel_only", alternates={"phone": PHONE})
        self.assertIsNone(choose_destination("patient", "email", [restricted], [EMAIL]))
        alternative = instruction("alternate_channel_only", alternates={
            "phone": {**PHONE, "number": "555-010-0123"},
        })
        self.assertIsNone(choose_destination("patient", "voice_call", [restricted, alternative], [PHONE]))

    def test_instruction_requires_codes_a_source_and_a_known_exception_role(self):
        for overrides in (
            {"restrictions": []}, {"restrictions": ["no_home_mail", "no_home_mail"]},
            {"restrictions": [["no_home_mail"]]}, {"source_ref": ""}, {"except_role": "staff"},
            {"alternate_channels": {"fax": {}}}, {"alternate_channels": None},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ApiFault):
                parse_instruction({"restrictions": ["no_home_mail"], "source_ref": "synthetic", **overrides})
