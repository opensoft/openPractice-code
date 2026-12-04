#Requires -Version 7.2
$ErrorActionPreference = 'Stop'
$WarningPreference = 'SilentlyContinue'
. (Join-Path $PSScriptRoot 'hosted_staffing_qa_cleanup.ps1')

$fingerprint = 'a' * 64
$scope = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes('{"user":"qa@example.invalid","practice":"Synthetic QA"}'))
$script:commands = @()
$script:sleeps = @()
$script:sessionPresent = $true
$script:alwaysLoseReceipt = $false

$wait = { param([double]$Seconds)
  $script:sleeps += $Seconds
}

function Invoke-QaCommand([string]$Command, [int]$PollAttempts) {
  $script:commands += $Command
  if ($PollAttempts -ne 12 -or -not $Command.Contains($fingerprint) -or -not $Command.Contains($scope)) {
    throw 'The cleanup command did not target the expected session.'
  }
  $wasPresent = $script:sessionPresent
  $script:sessionPresent = $false
  if ($wasPresent -or $script:alwaysLoseReceipt) {
    throw 'Azure dropped the cleanup receipt.'
  }
  [pscustomobject]@{
    qa_evidence = 'staffing_qa_session_removed'
    fingerprint = $fingerprint
    verified_absent = $true
    removed = $false
  }
}

$result = Confirm-QaSessionRevoked $fingerprint $scope -Wait $wait
if ($script:sessionPresent -or $script:commands.Count -ne 2 -or $script:commands[0] -cne $script:commands[1] -or
    ($script:sleeps -join ',') -ne '2' -or $result -notlike '*(attempt 2).') {
  throw 'Expected the same cleanup to retry and confirm the session was already absent.'
}

$script:alwaysLoseReceipt = $true
$script:commands = @()
$script:sleeps = @()
$failed = $false
try {
  Confirm-QaSessionRevoked $fingerprint $scope -Wait $wait
} catch {
  $failed = $_.Exception.Message -eq 'Could not confirm PracticeLab QA session revocation after 4 Azure attempts.'
}
if (-not $failed -or $script:commands.Count -ne 4 -or ($script:sleeps -join ',') -ne '2,4,8') {
  throw 'Unconfirmed revocation should fail after four attempts.'
}
Write-Output 'PracticeLab revocation confirms cleanup after a missing receipt and fails if Azure never confirms.'
