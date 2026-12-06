param(
    [string]$Path = ''
)

# One-command answer to "will Smart App Control run this build?": this PC's
# policy state, the exe's Authenticode result, and whether a SAC-ready marker
# sits next to it with matching rules. The publisher repeats these checks in
# full before it uploads anything.

$ErrorActionPreference = 'Stop'

function Get-SacState {
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy'
    try {
        $value = (Get-ItemProperty -Path $key -Name VerifiedAndReputablePolicyState -ErrorAction Stop).VerifiedAndReputablePolicyState
    } catch {
        return 'unavailable'
    }
    switch ([int]$value) {
        0 { return 'off' }
        1 { return 'on (enforced)' }
        2 { return 'evaluation' }
        default { return "unknown ($value)" }
    }
}

$state = Get-SacState
Write-Output ("Smart App Control : " + $state)

if (-not $Path) {
    $Path = Join-Path $PSScriptRoot '..\server\dist\GateThemeStudio.exe'
}
$resolved = [System.IO.Path]::GetFullPath($Path)
if (-not (Test-Path -LiteralPath $resolved)) {
    Write-Output ("File              : missing (" + $resolved + ")")
    exit 1
}

$sig = $null
try {
    $sig = Get-AuthenticodeSignature -LiteralPath $resolved
} catch {
    Write-Output ("Signature         : unreadable (" + $_.Exception.Message + ")")
}
$valid = $false
if ($sig) {
    $valid = $sig.Status -eq 'Valid'
    Write-Output ("File              : " + $resolved)
    Write-Output ("Signature         : " + $sig.Status)
    # For NotSigned, PowerShell returns a stock execution-policy message that
    # has nothing to do with this file; printing it only confuses.
    if ($sig.StatusMessage -and $sig.Status -ne 'NotSigned') {
        Write-Output ("Detail            : " + $sig.StatusMessage)
    }
    if ($sig.SignerCertificate) {
        Write-Output ("Signer            : " + $sig.SignerCertificate.Subject)
        Write-Output ("Issuer            : " + $sig.SignerCertificate.Issuer)
        Write-Output ("Expires           : " + $sig.SignerCertificate.NotAfter.ToString('yyyy-MM-dd'))
    } else {
        Write-Output 'Signer            : none'
    }
    $stamp = if ($sig.TimeStamperCertificate) { $sig.TimeStamperCertificate.Subject } else { 'none' }
    Write-Output ("Timestamp         : " + $stamp)
}

$marker = $resolved + '.sac-ready.json'
if (Test-Path -LiteralPath $marker) {
    $data = $null
    try {
        $data = Get-Content -LiteralPath $marker -Raw | ConvertFrom-Json
    } catch {
        Write-Output 'SAC-ready marker  : unreadable (not valid JSON)'
    }
    if ($data) {
        $sha = (Get-FileHash -LiteralPath $resolved -Algorithm SHA256).Hash
        $hashMatches = [bool]($data.sha256) -and ($sha.ToLower() -eq ([string]$data.sha256).ToLower())
        $fullySigned = $data.fully_signed -eq $true
        $native = 0
        if ($data.native_files) {
            try { $native = [int]$data.native_files } catch { $native = 0 }
        }
        $label = if ($fullySigned) { 'yes' } else { 'TEST BUILD ONLY' }
        Write-Output ("SAC-ready marker  : " + $label + " (native files: " + $native + ")")
        Write-Output ("Marker matches exe: " + $(if ($hashMatches) { 'yes' } else { 'NO - the marker belongs to a different build' }))
        if (-not $fullySigned) {
            Write-Output '                    a self-signed test marker; the publisher refuses it'
        }
    }
} else {
    Write-Output 'SAC-ready marker  : no'
}

# This script is a readout. The publisher's validator is the authority: it also
# checks the version, the signer identity and the release notes.
Write-Output 'Publisher gate    : python build\publish_release.py --check <exe>'

if (($state -like 'on*') -and (-not $valid)) {
    Write-Output ''
    Write-Output 'This PC enforces Smart App Control and the file is not validly signed: Windows will block it.'
    exit 2
}
exit 0
