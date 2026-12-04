#Requires -Version 7.2
param(
  [Parameter(Mandatory)][ValidatePattern('^sha256:[a-f0-9]{64}$')][string]$Image,
  [Parameter(Mandatory)][string]$QaUser,
  [Parameter(Mandatory)][ValidatePattern('^Synthetic \S')][string]$Practice,
  [Parameter(Mandatory)][ValidatePattern('^\d{4}-\d{2}-\d{2}$')][string]$BookingDate,
  [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{8}$')][string]$FirstBooking,
  [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{8}$')][string]$SecondBooking,
  [Parameter(Mandatory)][string]$ReceiptPath
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'hosted_staffing_qa_cleanup.ps1')

function Invoke-QaCommand([string]$Command, [int]$PollAttempts = 30) {
  $flags = @(
    '--subscription', '297b2389-33bf-48c8-8deb-0b92838431e4',
    '--resource-group', 'rg-opensoft-platform-aks-qa',
    '--name', 'aks-opensoft-platform-qa-01', '--only-show-errors', '--output', 'json'
  )
  $tempFile = [IO.Path]::GetTempFileName()
  try {
    [IO.File]::WriteAllText($tempFile, $Command.Replace("`r`n", "`n"))
    $started = az aks command invoke @flags --file $tempFile --command "sh $([IO.Path]::GetFileName($tempFile))" --no-wait 2>&1 | Out-String
    $id = [regex]::Match($started, 'command id: ([a-f0-9]{32})').Groups[1].Value
    if (-not $id) { throw 'Azure did not return a PracticeLab command ID.' }
  } finally {
    Remove-Item -LiteralPath $tempFile
  }

  Wait-QaCommandReceipt $id $flags $PollAttempts
}

function Wait-QaCommandReceipt([string]$CommandId, [string[]]$Flags, [int]$PollAttempts) {
  for ($attempt = 0; $attempt -lt $PollAttempts; $attempt++) {
    $raw = az aks command result @Flags --command-id $CommandId 2>$null | Out-String
    if ($LASTEXITCODE -ne 0 -or -not $raw.TrimStart().StartsWith('{')) {
      Start-Sleep -Seconds 4
      continue
    }
    $result = ConvertFrom-Json $raw
    if (-not $result.finishedAt -and $result.provisioningState -notin @('Succeeded', 'Failed', 'Canceled')) {
      Start-Sleep -Seconds 4
      continue
    }
    if ($result.provisioningState -ne 'Succeeded' -or $null -eq $result.exitCode -or $result.exitCode -ne 0) {
      throw 'The PracticeLab command did not complete successfully.'
    }
    $receipts = @($result.logs -split '\r?\n' | Where-Object { $_.StartsWith('{"qa_evidence":') })
    if ($receipts.Count -ne 1) { throw 'Azure did not return a single PracticeLab receipt.' }
    return ConvertFrom-Json $receipts[0]
  }
  throw 'Azure did not confirm the PracticeLab command in time.'
}

function Move-PracticeLabEvidence([string]$Path, [string]$Destination) {
  if (Test-Path -LiteralPath $Path -PathType Leaf) {
    [IO.File]::Move($Path, $Destination)
  }
}

$mint = @'
set -eu
backend=deploy/practicelab-backend
image="$(kubectl -n practicelab get "$backend" -o "jsonpath={.spec.template.spec.containers[?(@.name=='backend')].image}")"
case "$image" in *"@__IMAGE__") ;; *) exit 1;; esac
kubectl -n practicelab rollout status "$backend" --timeout=30s
selector="$(kubectl -n practicelab get "$backend" -o 'go-template={{range $key, $value := .spec.selector.matchLabels}}{{$key}}={{$value}},{{end}}')"
test -n "$selector"
pods="$(kubectl -n practicelab get pods -l "${selector%,}" -o "jsonpath={range .items[*]}{.metadata.name}{' '}{.status.conditions[?(@.type=='Ready')].status}{' '}{.status.containerStatuses[?(@.name=='backend')].imageID}{'\n'}{end}")"
# Refuse mixed ready replicas, even if the deployment already lists the requested digest.
pod="$(printf '%s\n' "$pods" | awk -v digest="__IMAGE__" '
  $2 == "True" {
    if (substr($3, length($3) - length(digest) + 1) != digest) exit 1
    if (!pod) pod = $1
  }
  END { if (!pod) exit 1; print pod }
')"
kubectl -n practicelab exec -i "$pod" -c backend -- sh -c 'cd /home/frappe/frappe-bench/sites && exec ../env/bin/python -' <<'PY'
import base64
import json
import time
from datetime import datetime, timedelta, timezone

import frappe
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from frappe.sessions import Session
from open_practice.frappe_staffing_qa import _company, _require
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

scope = json.loads(base64.b64decode("__SCOPE__"))
owner, company, run_id = scope["user"], scope["practice"], scope["run_id"]
frappe.init(site="practicelab.opensoft.dev", sites_path=".")
frappe.connect()
try:
    practice_admin = frappe.db.get_value("OpenPractice Practice Setup", {"legal_entity_name": company}, "practice_admin")
    if owner != practice_admin or not frappe.db.get_value("User", owner, "enabled"):
        raise RuntimeError("The selected synthetic practice must belong to the verification account.")
    frappe.set_user(owner)
    _require()
    if _company() != company:
        raise RuntimeError("The verification account is using a different practice.")
    request = EnvironBuilder(path="/staffing-qa", base_url="https://openpractice.opensoft.dev",
                             environ_base={"REMOTE_ADDR": "127.0.0.1"})
    frappe.local.request = Request(request.get_environ())
    frappe.local.form_dict = frappe._dict()
    key = serialization.load_der_public_key(base64.b64decode("__PUBLIC_KEY__"))
    cache = frappe.cache
    run_key = cache.make_key(f"practicelab_qa_run:{run_id}")
    with cache.lock(run_key + b":lock", timeout=300, blocking_timeout=10):
        if time.time() > scope["mint_deadline"] or cache.get(run_key) is not None:
            raise RuntimeError("This PracticeLab verification can no longer create a session.")

        class VerificationSession(Session):
            def insert_session_record(self):
                self.data["data"]["practicelab_qa_run"] = run_id
                session_key = self.sid_hash if hasattr(Session, "sid_hash") else self.sid
                cache.set(run_key, json.dumps({"session_key": session_key}), ex=3600)
                super().insert_session_record()

        expires = datetime.now(timezone.utc) + timedelta(minutes=25)
        session = VerificationSession(owner, resume=False, session_end=expires.isoformat(), audit_user="Administrator")
        frappe.db.commit()
        sealed = key.encrypt(session.sid.encode(),
                             padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        print(json.dumps({"qa_evidence": "staffing_qa_session_created", "run_id": run_id,
                          "sealed": base64.b64encode(sealed).decode()}))
finally:
    frappe.destroy()
PY
'@

if ($FirstBooking -ieq $SecondBooking) { throw 'Choose two different bookings.' }
$receipt = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ReceiptPath)
if ([IO.Path]::GetExtension($receipt) -ine '.json' -or (Test-Path -LiteralPath $receipt) -or
    (Test-Path -LiteralPath ([IO.Path]::ChangeExtension($receipt, '.png')))) {
  throw 'Choose a new JSON receipt path.'
}
$screenshot = [IO.Path]::ChangeExtension($receipt, '.png')
$null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($receipt))
$runId = [Guid]::NewGuid().ToString('N')
$scopeJson = @{
  user = $QaUser
  practice = $Practice
  run_id = $runId
  mint_deadline = [DateTimeOffset]::UtcNow.AddMinutes(3).ToUnixTimeSeconds()
} | ConvertTo-Json -Compress
$scope = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($scopeJson))
$facts = @{
  image = $Image
  user = $QaUser
  practice = $Practice
  date = $BookingDate
  bookings = @($FirstBooking.ToLowerInvariant(), $SecondBooking.ToLowerInvariant())
}
$rsa = [Security.Cryptography.RSA]::Create(2048)
$mintAttempted = $false
try {
  $publicKey = [Convert]::ToBase64String($rsa.ExportSubjectPublicKeyInfo())
  $mintAttempted = $true
  $session = Invoke-QaCommand ($mint.Replace('__IMAGE__', $Image).Replace('__SCOPE__', $scope).Replace('__PUBLIC_KEY__', $publicKey))
  if ($session.qa_evidence -cne 'staffing_qa_session_created' -or $session.run_id -cne $runId) {
    throw 'Azure did not confirm creation of the protected PracticeLab session.'
  }
  $sid = $rsa.Decrypt([Convert]::FromBase64String($session.sealed), [Security.Cryptography.RSAEncryptionPadding]::OaepSHA256)
  $facts.sid = [Text.Encoding]::UTF8.GetString($sid)
  $evidence = New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString('N')))
  $report = Join-Path $evidence.FullName 'staffing-qa.json'
  $imageFile = Join-Path $evidence.FullName 'staffing-qa.png'
  Push-Location -LiteralPath $evidence.FullName
  try {
    $facts | ConvertTo-Json -Compress | python -u (Join-Path $PSScriptRoot 'hosted_staffing_qa_verify.py')
    $browserExitCode = $LASTEXITCODE
  } finally {
    Pop-Location
    Move-PracticeLabEvidence $report $receipt
    Move-PracticeLabEvidence $imageFile $screenshot
    Remove-Item -LiteralPath $evidence.FullName
  }
} finally {
  $facts.Remove('sid')
  $rsa.Dispose()
  if ($mintAttempted) {
    Confirm-QaSessionRevoked $runId $scope
  }
}
exit $browserExitCode
