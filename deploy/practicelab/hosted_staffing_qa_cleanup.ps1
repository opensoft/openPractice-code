function Confirm-QaSessionRevoked(
  [string]$RunId,
  [string]$Scope,
  [scriptblock]$Wait = { param($Seconds) Start-Sleep -Seconds $Seconds }
) {
  if ($RunId -cnotmatch '^[a-f0-9]{32}$' -or $Scope -cnotmatch '^[A-Za-z0-9+/]+={0,2}$') {
    throw 'Invalid protected PracticeLab session reference.'
  }
  $revoke = @'
set -eu
kubectl -n practicelab exec -i deploy/practicelab-backend -c backend -- sh -c 'cd /home/frappe/frappe-bench/sites && exec ../env/bin/python -' <<'PY'
import ast
import base64
import json

import frappe
from frappe.sessions import Session, delete_session

scope = json.loads(base64.b64decode("__SCOPE__"))
owner, run_id = scope["user"], scope["run_id"]


def decode_session(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = ast.literal_eval(value)
    return value.get("data", value)


def is_verification_session(data):
    return data.get("practicelab_qa_run") == run_id and data.get("audit_user") == "Administrator"


frappe.init(site="practicelab.opensoft.dev", sites_path=".")
frappe.connect()
try:
    cache = frappe.cache
    run_key = cache.make_key(f"practicelab_qa_run:{run_id}")
    # Use the raw hash to avoid Frappe prefixing it again or hiding a connection failure.
    cache_key = cache.make_key("session")
    with cache.lock(run_key + b":lock", timeout=300, blocking_timeout=10):
        state = json.loads(cache.get(run_key) or b"{}")
        session_key = state.get("session_key")
        if session_key is None:
            # The database tag also identifies sessions if the Redis pointer was lost.
            rows = frappe.db.sql("select sid,sessiondata from tabSessions where user=%s", (owner,), as_dict=True)
            keys = [row.sid for row in rows if is_verification_session(decode_session(row.sessiondata))]
            if len(keys) > 1:
                raise RuntimeError("The verification run identifies multiple sessions.")
            session_key = next(iter(keys), None)

        # Keep the run closed even when the mint command is still waiting to execute.
        cache.set(run_key, json.dumps({"session_key": session_key}), ex=3600)

        removed = False
        if session_key is not None:
            rows = frappe.db.sql("select user,sessiondata from tabSessions where sid=%s", (session_key,), as_dict=True)
            for row in rows:
                if row.user != owner or not is_verification_session(decode_session(row.sessiondata)):
                    raise RuntimeError("The database session does not match the verification run.")
            cached = cache.execute_command("HEXISTS", cache_key, session_key)
            if cached:
                data = decode_session(cache.hget("session", session_key) or {})
                if data.get("user") != owner or not is_verification_session(data):
                    raise RuntimeError("The cached session does not match the verification run.")
            if rows or cached:
                key_argument = {"sid_hash" if hasattr(Session, "sid_hash") else "sid": session_key}
                delete_session(**key_argument, user=owner, reason="PracticeLab Staffing QA browser run completed")
                removed = True

            if frappe.db.sql("select user from tabSessions where sid=%s", (session_key,)) or cache.execute_command("HEXISTS", cache_key, session_key):
                raise RuntimeError("The PracticeLab session was still present after revocation.")

        print(json.dumps({"qa_evidence": "staffing_qa_session_removed", "run_id": run_id,
                          "verified_absent": True, "removed": removed}))
finally:
    frappe.destroy()
PY
'@

  $command = $revoke.Replace('__SCOPE__', $Scope)
  $maxAttempts = 4
  for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
    try {
      $receipt = Invoke-QaCommand $command -PollAttempts 12
      if ($receipt.qa_evidence -cne 'staffing_qa_session_removed' -or
          $receipt.run_id -cne $RunId -or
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
