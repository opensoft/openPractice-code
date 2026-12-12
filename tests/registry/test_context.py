"""Unit tests for the registry policy after server-side context resolution."""

from dataclasses import replace
from unittest import TestCase

from open_practice.registry.context import (
    RegistryAccessDenied,
    RegistryActor,
    RegistryGrant,
    authorize_registry_action,
)


class RegistryContextTest(TestCase):
    def setUp(self):
        self.grant = RegistryGrant(
            user_id="synthetic-registry-registrar",
            roster_id="synthetic-roster-A",
            party_id="synthetic-party-A",
            practice_id="synthetic-practice-A",
            role="registrar",
            actor_kind="human",
            capabilities=frozenset({"patient.read"}),
            office_ids=frozenset({"synthetic-office-A1"}),
            active=True,
        )

    def test_office_scoped_staff_return_the_used_actor(self):
        actor = authorize_registry_action(
            self.grant.user_id,
            self.grant,
            practice_id="synthetic-practice-A",
            capability="patient.read",
            office_id="synthetic-office-A1",
        )

        self.assertIsInstance(actor, RegistryActor)
        self.assertEqual(actor.roster_id, "synthetic-roster-A")
        self.assertEqual(actor.party_id, "synthetic-party-A")
        self.assertEqual(actor.role, "registrar")
        self.assertEqual(actor.practice_id, "synthetic-practice-A")
        self.assertEqual(actor.office_id, "synthetic-office-A1")

    def test_practice_wide_grant_covers_practice_and_office_actions(self):
        grant = replace(self.grant, office_ids=None)
        for office_id in (None, "synthetic-office-A2"):
            with self.subTest(office_id=office_id):
                actor = authorize_registry_action(
                    grant.user_id,
                    grant,
                    practice_id="synthetic-practice-A",
                    capability="patient.read",
                    office_id=office_id,
                )
                self.assertEqual(actor.practice_id, "synthetic-practice-A")
                self.assertEqual(actor.office_id, office_id)

    def test_missing_or_expired_session_cannot_use_a_grant(self):
        with self.assertRaises(RegistryAccessDenied):
            authorize_registry_action(
                None,
                self.grant,
                practice_id="synthetic-practice-A",
                capability="patient.read",
                office_id="synthetic-office-A1",
            )

    def test_setup_only_identity_has_no_explicit_registry_grant(self):
        with self.assertRaises(RegistryAccessDenied):
            authorize_registry_action(
                "synthetic-setup-administrator",
                None,
                practice_id="synthetic-practice-A",
                capability="patient.read",
                office_id="synthetic-office-A1",
            )

    def test_a_grant_cannot_be_used_by_another_authenticated_user(self):
        with self.assertRaises(RegistryAccessDenied):
            authorize_registry_action(
                "synthetic-other-user",
                self.grant,
                practice_id="synthetic-practice-A",
                capability="patient.read",
                office_id="synthetic-office-A1",
            )

    def test_cross_practice_request_is_denied(self):
        with self.assertRaises(RegistryAccessDenied):
            authorize_registry_action(
                self.grant.user_id,
                self.grant,
                practice_id="synthetic-practice-B",
                capability="patient.read",
                office_id="synthetic-office-B1",
            )

    def test_office_grant_denies_out_of_scope_and_practice_level_actions(self):
        for office_id in (None, "synthetic-office-A2"):
            with self.subTest(office_id=office_id):
                with self.assertRaises(RegistryAccessDenied):
                    authorize_registry_action(
                        self.grant.user_id,
                        self.grant,
                        practice_id="synthetic-practice-A",
                        capability="patient.read",
                        office_id=office_id,
                    )

    def test_ungranted_capability_is_denied(self):
        with self.assertRaises(RegistryAccessDenied):
            authorize_registry_action(
                self.grant.user_id,
                self.grant,
                practice_id="synthetic-practice-A",
                capability="patient.register",
                office_id="synthetic-office-A1",
            )

    def test_revoked_grant_is_denied(self):
        grant = replace(self.grant, active=False)
        with self.assertRaises(RegistryAccessDenied):
            authorize_registry_action(
                grant.user_id,
                grant,
                practice_id="synthetic-practice-A",
                capability="patient.read",
                office_id="synthetic-office-A1",
            )

    def test_missing_named_actor_binding_is_denied(self):
        for field in ("roster_id", "party_id", "role"):
            with self.subTest(field=field):
                grant = replace(self.grant, **{field: ""})
                with self.assertRaises(RegistryAccessDenied):
                    authorize_registry_action(
                        grant.user_id,
                        grant,
                        practice_id="synthetic-practice-A",
                        capability="patient.read",
                        office_id="synthetic-office-A1",
                    )

    def test_frappe_special_identities_cannot_access_the_staff_registry(self):
        for user_id in ("Guest", "Administrator"):
            with self.subTest(user_id=user_id):
                grant = replace(self.grant, user_id=user_id)
                with self.assertRaises(RegistryAccessDenied):
                    authorize_registry_action(
                        user_id,
                        grant,
                        practice_id="synthetic-practice-A",
                        capability="patient.read",
                        office_id="synthetic-office-A1",
                    )

    def test_nonhuman_actor_kinds_cannot_exercise_staff_grants(self):
        for actor_kind in ("agent", "integration"):
            with self.subTest(actor_kind=actor_kind):
                grant = replace(self.grant, actor_kind=actor_kind)
                with self.assertRaises(RegistryAccessDenied):
                    authorize_registry_action(
                        grant.user_id,
                        grant,
                        practice_id="synthetic-practice-A",
                        capability="patient.read",
                        office_id="synthetic-office-A1",
                    )

    def test_unknown_grant_state_is_denied(self):
        grant = replace(self.grant, active="unknown")
        with self.assertRaises(RegistryAccessDenied):
            authorize_registry_action(
                grant.user_id,
                grant,
                practice_id=grant.practice_id,
                capability="patient.read",
                office_id="synthetic-office-A1",
            )

    def test_malformed_office_list_cannot_authorize_a_practice_action(self):
        grant = replace(self.grant, office_ids=frozenset({None, "synthetic-office-A1"}))
        with self.assertRaises(RegistryAccessDenied):
            authorize_registry_action(
                grant.user_id,
                grant,
                practice_id=grant.practice_id,
                capability="patient.read",
            )
