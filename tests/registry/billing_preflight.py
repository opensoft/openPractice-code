"""Check the operator's read-only query on the disposable pre-migration site."""

from pathlib import Path
import sys


def documented_query(readme):
    section = readme.split("### Check approved claims before an upgrade", 1)[1]
    query = section.split("```sql\n", 1)[1].split("\n```", 1)[0].strip()
    if not query.startswith("SELECT COUNT(*) AS cases_to_review\n") or query.count(";") != 1:
        raise ValueError("Expected one billing preflight count.")
    return query.removesuffix(";")


def verify_preflight(sql, readme):
    query = documented_query(readme)
    # The source fixture has already released its only approved claim.
    if list(sql(query)) != [(0,)]:
        raise AssertionError("Check approved flu cases before proceeding with the upgrade.")

    # MariaDB can treat padded and full-width digits as equal to ASCII.
    fixture = """
        WITH test_cases AS (
            SELECT 'case1' AS name, %s AS docstatus, %s AS claim_batch,
                   CONVERT(%s USING utf8mb4) COLLATE utf8mb4_unicode_ci AS place_of_service
        ), test_lines AS (
            SELECT 'case1' AS parent, 'OpenPractice Billing Case' AS parenttype,
                   'charges' AS parentfield, %s AS procedure_code
            UNION ALL
            SELECT 'case1', 'OpenPractice Billing Case', 'charges', %s WHERE %s IS NOT NULL
        )
    """
    trial = query.replace("`tabOpenPractice Billing Case`", "test_cases").replace(
        "`tabOpenPractice Billing Charge`", "test_lines"
    )

    def check(status, batch, pos, procedure, expected, second=None):
        params = (status, batch, pos, procedure, second, second)
        if list(sql(fixture + trial, params)) != [(expected,)]:
            raise AssertionError(f"Incorrect upgrade count for synthetic inputs {params!r}")

    for pos in ("01", "60", None, "", "11", "01 ", "60 ", "60\u00a0", "６０"):
        check(1, None, pos, "G0008", int(pos not in ("01", "60")))
    check(1, "", "11", " g0008 ", 1)
    check(1, "released", "60 ", "G0008", 0)
    check(0, None, "11", "G0008", 0)
    check(2, None, "11", "G0008", 0)
    check(1, None, "11", "99213", 0)
    check(1, None, "11", "G0008", 0, second="99213")
    check(1, None, "11", "G0008", 1, second="G0008")


if __name__ == "__main__":
    import frappe
    from practicelab_upgrade import site_context

    with site_context(str(Path.cwd())):
        verify_preflight(frappe.db.sql, sys.stdin.read())
    print("PASS: Source claim preflight and exact flu place-of-service checks")
