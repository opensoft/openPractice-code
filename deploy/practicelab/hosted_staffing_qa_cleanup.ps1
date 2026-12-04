function Confirm-QaSessionRevoked(
  [string]$Fingerprint,
  [string]$Scope,
  [scriptblock]$Wait = { param($Seconds) Start-Sleep -Seconds $Seconds }
) {
  if ($Fingerprint -cnotmatch '^[a-f0-9]{64}$' -or $Scope -cnotmatch '^[A-Za-z0-9+/]+={0,2}$') {
    throw 'Invalid protected PracticeLab session reference.'
  }
  $revoke = @'
set -eu
kubectl -n practicelab exec -i deploy/practicelab-backend -c backend -- sh -c 'cd /home/frappe/frappe-bench/sites && exec ../env/bin/python -' <<'PY'
import base64
import hashlib
import json

import frappe
from frappe.sessions import Session, delete_session

scope = json.loads(base64.b64decode("__SCOPE__"))
owner, company = scope["user"], scope["practice"]
fingerprint = "__FINGERPRINT__"
frappe.init(site="practicelab.opensoft.dev", sites_path=".")
frappe.connect()
try:
    practice_admin = frappe.db.get_value("OpenPractice Practice Setup", {"legal_entity_name": company}, "practice_admin")
    if owner != practice_admin:
        raise RuntimeError("The PracticeLab session scope could not be confirmed.")
    cache = frappe.cache
    cache_key = cache.make_key("session")
    uses_hashed_keys = hasattr(Session, "sid_hash")

    if uses_hashed_keys:
        stored_key = fingerprint
    else:
        owner_sessions = frappe.db.sql("select sid from tabSessions where user=%s", (owner,), pluck=True)
        stored_key = next((sid for sid in owner_sessions if hashlib.sha256(sid.encode()).hexdigest() == fingerprint), None)
        if stored_key is None:
            # An interrupted delete can remove the database row before clearing Redis.
            stored_key = next((key.decode() for key in cache.hkeys(cache_key)
                               if hashlib.sha256(key).hexdigest() == fingerprint), None)

    removed = False
    if stored_key is not None:
        row_owners = frappe.db.sql("select user from tabSessions where sid=%s", (stored_key,), pluck=True)
        cached = cache.hexists(cache_key, stored_key)
        if row_owners and row_owners != [owner]:
            raise RuntimeError("The session belongs to a different PracticeLab account.")
        if cached:
            data = cache.hget("session", stored_key) or {}
            data = data.get("data", data)
            if data.get("user") != owner or data.get("audit_user") != "Administrator":
                raise RuntimeError("The cached session does not match the verification session.")
        if row_owners or cached:
            key_argument = {"sid_hash" if uses_hashed_keys else "sid": stored_key}
            delete_session(**key_argument, user=owner, reason="PracticeLab Staffing QA browser run completed")
            removed = True

        if frappe.db.sql("select user from tabSessions where sid=%s", (stored_key,)) or cache.hexists(cache_key, stored_key):
            raise RuntimeError("The PracticeLab session was still present after revocation.")

    print(json.dumps({"qa_evidence": "staffing_qa_session_removed", "fingerprint": fingerprint,
                      "verified_absent": True, "removed": removed}))
finally:
    frappe.destroy()
PY
'@

  $command = $revoke.Replace('__FINGERPRINT__', $Fingerprint).Replace('__SCOPE__', $Scope)
  $maxAttempts = 4
  for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
    try {
      $receipt = Invoke-QaCommand $command -PollAttempts 12
      if ($receipt.qa_evidence -cne 'staffing_qa_session_removed' -or
          $receipt.fingerprint -cne $Fingerprint -or
          $receipt.verified_absent -isnot [bool] -or -not $receipt.verified_absent) {
        throw 'Azure did not return the expected session revocation receipt.'
      }
      Write-Output "Verified the protected QA session is absent from the database and cache (attempt $attempt)."
      return
    } catch {
      if ($attempt -eq $maxAttempts) {
        throw "Could not confirm PracticeLab QA session revocation after $maxAttempts Azure attempts."
      }
      Write-Warning "Azure did not confirm PracticeLab QA session revocation on attempt $attempt. Retrying."
      & $Wait ([math]::Pow(2, $attempt))
    }
  }
}
