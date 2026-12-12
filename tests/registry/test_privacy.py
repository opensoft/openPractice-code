"""Synthetic communication policy acceptance at the registry delivery boundary."""

from unittest import TestCase

from open_practice.registry.privacy import choose_destination, parse_instruction
from open_practice.registry.transport import ApiFault


HOME = {"use": "home", "lines": ["10 Synthetic Home Street"], "city": "Denver", "region": "CO",
        "country": "US", "preferred": True, "postal_code": "80202"}
ALT = {**HOME, "use": "mailing", "lines": ["Synthetic PO Box 100"]}
PHONE = {"use": "mobile", "number": "555-010-0100", "preferred": True}
EMAIL = {"address": "synthetic.contact@registry.test"}
DAY = "2026-01-02"


def instruction(*codes, alternates=None, **fields):
    return parse_instruction({"restrictions": list(codes), "source_ref": "synthetic-person-instruction",
                              "alternate_channels": alternates or {}, **fields})


class ContactPrivacyTests(TestCase):
    def test_restriction_follows_patient_to_guarantor(self):
        policy = instruction("no_home_mail", alternates={"postal_address": ALT})
        for role in ("patient", "guarantor"):
            with self.subTest(role=role):
                self.assertEqual(choose_destination(role, "postal_mail", [policy], [HOME], day=DAY, home_addresses=[HOME]), ALT)
                no_alternate = instruction("no_home_mail")
                self.assertIsNone(choose_destination(role, "postal_mail", [no_alternate], [HOME], day=DAY, home_addresses=[HOME]))

    def test_home_address_cannot_be_relabelled_as_a_safe_alternate(self):
        relabelled = {**HOME, "use": "mailing", "lines": ["10 SYNTHETIC HOME STREET."],
                      "postal_code": "80202-0000", "preferred": False}
        policy = instruction("no_home_mail", alternates={"postal_address": relabelled})
        self.assertIsNone(choose_destination("guarantor", "postal_mail", [policy], [], day=DAY, home_addresses=[HOME]))

    def test_inherited_flags_protect_delivery_using_only_the_recipients_alternate(self):
        self.assertIsNone(choose_destination("patient", "postal_mail", [], [HOME], day=DAY,
                                             inherited_restrictions={"no_home_mail"}))
        local = instruction("no_home_mail", alternates={"postal_address": ALT})
        self.assertEqual(choose_destination("patient", "postal_mail", [local], [HOME], day=DAY,
                                            inherited_restrictions={"no_home_mail"}), ALT)
        email = instruction("alternate_channel_only", alternates={"email": EMAIL})
        self.assertIsNone(choose_destination("guarantor", "email", [email], [], day=DAY,
                                             inherited_restrictions={"no_email"}))

    def test_only_an_explicit_exception_changes_one_roles_rules(self):
        policy = instruction("no_home_mail", role_exception={
            "role": "guarantor", "effective_on": DAY, "effective_through": "2026-01-03",
        })
        self.assertIsNone(choose_destination("patient", "postal_mail", [policy], [HOME], day=DAY, home_addresses=[HOME]))
        self.assertEqual(choose_destination("guarantor", "postal_mail", [policy], [HOME], day=DAY, home_addresses=[HOME]), HOME)
        for date in ("2026-01-01", "2026-01-04"):
            self.assertIsNone(choose_destination("guarantor", "postal_mail", [policy], [HOME],
                                                 day=date, home_addresses=[HOME]))
        independent = instruction("no_home_mail")
        self.assertIsNone(choose_destination("guarantor", "postal_mail", [policy, independent], [HOME], day=DAY, home_addresses=[HOME]))

    def test_prohibitions_outrank_alternates_and_apply_only_to_their_channel(self):
        restricted = instruction("no_voicemail", "no_text_messages", "no_email",
                                 alternates={"phone": PHONE, "email": EMAIL})
        for channel, contact in (("voicemail", PHONE), ("text_message", PHONE), ("email", EMAIL)):
            with self.subTest(channel=channel):
                self.assertIsNone(choose_destination("patient", channel, [restricted], [contact], day=DAY))
        self.assertEqual(choose_destination("patient", "voice_call", [restricted], [], day=DAY), PHONE)

    def test_alternate_only_and_conflicting_alternates_fail_closed(self):
        restricted = instruction("alternate_channel_only", alternates={"phone": PHONE})
        self.assertIsNone(choose_destination("patient", "email", [restricted], [EMAIL], day=DAY))
        alternative = instruction("alternate_channel_only", alternates={
            "phone": {**PHONE, "number": "555-010-0123"},
        })
        self.assertIsNone(choose_destination("patient", "voice_call", [restricted, alternative], [PHONE], day=DAY))

    def test_instruction_requires_codes_a_source_and_a_known_exception_role(self):
        for overrides in (
            {"restrictions": []}, {"restrictions": ["no_home_mail", "no_home_mail"]},
            {"restrictions": [["no_home_mail"]]}, {"source_ref": ""}, {"role_exception": {"role": "staff", "effective_on": DAY, "effective_through": DAY}},
            {"role_exception": {"role": "patient", "effective_on": DAY, "effective_through": "2026-01-01"}},
            {"alternate_channels": {"fax": {}}}, {"alternate_channels": None},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ApiFault):
                parse_instruction({"restrictions": ["no_home_mail"], "source_ref": "synthetic", **overrides})
