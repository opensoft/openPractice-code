#Requires -Version 7.2
$ErrorActionPreference = 'Stop'
$WarningPreference = 'SilentlyContinue'
. (Join-Path $PSScriptRoot 'hosted_staffing_qa_cleanup.ps1')

$runId = 'a' * 32
$scopeJson = @{ user = 'qa@example.invalid'; practice = 'Synthetic QA'; run_id = $runId } | ConvertTo-Json -Compress
$scope = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($scopeJson))
$script:commands = @()
$script:sleeps = @()
$script:sessionPresent = $true
$script:alwaysLoseReceipt = $false

$wait = { param([double]$Seconds)
  $script:sleeps += $Seconds
}

function Invoke-QaCommand([string]$Command, [int]$PollAttempts) {
  $script:commands += $Command
  if ($PollAttempts -ne 12 -or -not $Command.Contains($scope)) {
    throw 'The cleanup command did not target the expected session.'
  }
  $wasPresent = $script:sessionPresent
  $script:sessionPresent = $false
  if ($wasPresent -or $script:alwaysLoseReceipt) {
    throw 'Azure dropped the cleanup receipt.'
  }
  [pscustomobject]@{
    qa_evidence = 'staffing_qa_session_removed'
    run_id = $runId
    verified_absent = $true
    removed = $false
  }
}

$result = Confirm-QaSessionRevoked $runId $scope -Wait $wait
if ($script:sessionPresent -or $script:commands.Count -ne 2 -or $script:commands[0] -cne $script:commands[1] -or
    ($script:sleeps -join ',') -ne '2' -or $result -notlike '*(attempt 2).') {
  throw 'Expected the same cleanup to retry and confirm the session was already absent.'
}

$script:alwaysLoseReceipt = $true
$script:commands = @()
$script:sleeps = @()
$failed = $false
try {
  Confirm-QaSessionRevoked $runId $scope -Wait $wait
} catch {
  $failed = $_.Exception.Message -eq 'Could not confirm PracticeLab QA session revocation after 4 Azure attempts.'
}
if (-not $failed -or $script:commands.Count -ne 4 -or ($script:sleeps -join ',') -ne '2,4,8') {
  throw 'Unconfirmed revocation should fail after four attempts.'
}
Write-Output 'PracticeLab revocation confirms cleanup after a missing receipt and fails if Azure never confirms.'

# Exercise the runner's finally block when Azure started the mint but returned no receipt.
$mintCase = @{ scope = $null; requests = 0 }
function az {
  $global:LASTEXITCODE = 0
  if ($args[2] -eq 'invoke') {
    $mintCase.requests++
    $path = $args[[Array]::IndexOf($args, '--file') + 1]
    $attached = [IO.File]::ReadAllText($path)
    $encoded = [regex]::Match($attached, 'base64\.b64decode\("([A-Za-z0-9+/=]+)"\)').Groups[1].Value
    if ($mintCase.requests -eq 1) {
      if (-not $attached.Contains('staffing_qa_session_created')) { throw 'Expected a mint request.' }
      $mintCase.scope = $encoded
    } elseif ($encoded -cne $mintCase.scope -or -not $attached.Contains('staffing_qa_session_removed')) {
      throw 'Cleanup did not use the original mint scope.'
    }
    Write-Output ('command id: ' + ('b' * 32))
    return
  }
  if ($mintCase.requests -eq 1) {
    Write-Output '{"provisioningState":"Failed","exitCode":null,"logs":null}'
    return
  }
  $scopeData = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($mintCase.scope)) | ConvertFrom-Json
  $logs = [ordered]@{qa_evidence = 'staffing_qa_session_removed'; run_id = $scopeData.run_id; verified_absent = $true; removed = $true}
  @{provisioningState = 'Succeeded'; exitCode = 0; logs = ($logs | ConvertTo-Json -Compress)} | ConvertTo-Json -Compress
}

$receiptPath = Join-Path ([IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString('N') + '.json')
$mintFailed = $false
$confirmation = [Collections.Generic.List[string]]::new()
try {
  $runnerParams = @{
    Image = 'sha256:' + ('c' * 64)
    QaUser = 'qa@example.invalid'
    Practice = 'Synthetic QA'
    BookingDate = '2026-12-03'
    FirstBooking = '00000001'
    SecondBooking = '00000002'
    ReceiptPath = $receiptPath
  }
  & (Join-Path $PSScriptRoot 'run_hosted_staffing_qa.ps1') @runnerParams | ForEach-Object { $confirmation.Add($_) }
} catch {
  $mintFailed = $_.Exception.Message -eq 'The PracticeLab command did not complete successfully.'
}
if (-not $mintFailed -or $mintCase.requests -ne 2 -or -not ($confirmation -like 'Verified the protected QA session*')) {
  throw 'Lost mint receipt should fail the browser check and still confirm revocation for the same run.'
}
Write-Output 'PracticeLab runner attempts and confirms cleanup even when Azure loses the mint receipt.'