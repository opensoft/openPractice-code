"""Rehearse the eleven portal cases with synthetic data. No release authorization."""

import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL = "open_practice.tests.test_"
LAB = "test_lab.Walkthrough.test_"
VISIT = "test_next_visit.NextVisitTests.test_"

CASES = {
    "030-01": ("test_accounts", "test_keyboard_entry", "test_portal_screen", "test_lab.PreviewForms",
               LAB + "staff_tools_require_their_own_grants_even_after_switching"),
    "030-02": ("test_family_intake", "test_enrollment", "test_delegation",
               LAB + "new_parent_verifies_then_signs_in_without_workplace_access",
               LAB + "partial_review_keeps_one_child_out_of_scheduling"),
    "030-03": ("test_workflows", "test_recovery", "test_calendar", "test_facility_calendar", "test_roster",
               VISIT + "next_is_per_person_across_bookings_in_any_order",
               VISIT + "move_two_cancel_one_then_switch_through_both_workplace_roles",
               VISIT + "withdrawal_on_final_read_and_reissue_hide_original_visit",
               VISIT + "cancellation_before_calendar_snapshot_shows_the_later_visit",
               VISIT + "both_patient_permissions_are_required",
               LAB + "transfer_closes_old_access_and_keeps_old_request_out_of_new_site"),
    "030-04": ("test_relationships", LAB + "withdrawn_follow_up_stays_closed_and_onboarding_removes_the_prospect"),
    "030-05": ("test_group_scheduling.FamilyTests", "test_family_search", "test_family_clinic",
               "test_family_return", MODEL + "family_coordination", MODEL + "clinic_capacity"),
    "030-06": ("test_group_scheduling.RoundsTests", "test_group_scheduling.FollowUpTests",
               "test_publication", "test_standing", "test_friday",
               "test_day", "test_onsite", "test_closeout", "test_rebook", "test_round_follow_up",
               MODEL + "recurring_rounds", MODEL + "round_rebooking", MODEL + "standing_book"),
    "030-07": (MODEL + "rounds_simulator", MODEL + "rounds_travel", MODEL + "parallel_rounds",
               MODEL + "rounds_eligibility", MODEL + "standing_capacity", MODEL + "weekly_capacity",
               VISIT + "switch_during_calculation_withholds_the_route",
               VISIT + "withdrawal_during_calculation_withholds_even_an_infeasible_route",
               VISIT + "directed_drives_reconcile_with_accepted_estimates_and_trip_totals",
               "test_cover", LAB + "next_monday_flags_expiry_and_limits_shared_equipment"),
    "030-08": (MODEL + "timing_history", MODEL + "rebalance",
               LAB + "timing_comparison_changes_future_plans_without_writing_requests"),
    "030-09": (MODEL + "territories", LAB + "manager_can_compare_a_hire_and_prospects_without_booking"),
    "030-10": ("test_facility_billing", MODEL + "coverage_pricing",
               LAB + "pricing_calendar_and_practice_margin_are_independent_of_site_override"),
    "030-11": (MODEL + "scheduling_facts", LAB + "unapproved_route_and_outage_keep_both_portals_available",
               LAB + "duration_affects_only_one_request_across_roster_and_planner"),
}


def exercise(names):
    count = 0
    for name in names:
        suite = unittest.TestLoader().loadTestsFromName(name)
        result = unittest.TextTestRunner(verbosity=0).run(suite)
        if not result.testsRun or not result.wasSuccessful() or result.skipped or result.expectedFailures:
            raise SystemExit(f"Incomplete evidence for {name}")
        count += result.testsRun
    return count


def main():
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled.")
    # The isolated recovery check starts fresh interpreters outside this process.
    os.environ["PYTHONPATH"] = str(ROOT / "src")
    sys.path[:0] = [str(ROOT / path) for path in ("src", "apps/rounds_lab", "tests/patient_portal", "tests")]
    from open_practice import __version__

    results = {case: exercise(names) for case, names in CASES.items()}
    print(json.dumps({"profile": "synthetic-portal", "version": __version__,
                      "executions": results, "total": sum(results.values())}, indent=2))


if __name__ == "__main__":
    main()
