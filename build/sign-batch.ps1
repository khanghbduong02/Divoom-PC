param(
    [Parameter(Mandatory = $true)][string]$Manifest,
    [Parameter(Mandatory = $true)][string]$Output,
    [string]$TimestampServer = ''
)

$ErrorActionPreference = 'Stop'
if (-not $TimestampServer) {
    $TimestampServer = if ($env:SIGN_TIMESTAMP_URL) { $env:SIGN_TIMESTAMP_URL } else { 'http://timestamp.digicert.com' }
}

$importedCerts = @()
$beforeThumbprints = @()
$certExisted = $false
try {
    $thumbprint = if ($env:SIGN_CERT_SHA1) { $env:SIGN_CERT_SHA1 -replace '\s', '' } else { '' }
    $pfxPath = if ($env:SIGN_PFX_PATH) { $env:SIGN_PFX_PATH.Trim().Trim('"') } else { '' }
    if ($pfxPath) {
        if (-not $env:SIGN_PFX_PASSWORD) { throw 'SIGN_PFX_PASSWORD is not set.' }
        $secure = ConvertTo-SecureString $env:SIGN_PFX_PASSWORD -AsPlainText -Force
        $beforeThumbprints = @(Get-ChildItem -LiteralPath Cert:\CurrentUser\My | ForEach-Object { $_.Thumbprint })

        # Read the leaf certificate without `Get-PfxCertificate -Password`:
        # Windows PowerShell 5.1 does not expose that parameter.
        $collection = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2Collection
        try {
            $collection.Import($pfxPath, $env:SIGN_PFX_PASSWORD, [System.Security.Cryptography.X509Certificates.X509KeyStorageFlags]::EphemeralKeySet)
        } catch {
            $collection.Import($pfxPath, $env:SIGN_PFX_PASSWORD, [System.Security.Cryptography.X509Certificates.X509KeyStorageFlags]::DefaultKeySet)
        }
        $pfxCert = $collection | Where-Object { $_.HasPrivateKey } | Select-Object -First 1
        if (-not $pfxCert) { throw 'The PFX contains no certificate with a private key.' }
        $existingPath = 'Cert:\CurrentUser\My\' + $pfxCert.Thumbprint
        $certExisted = Test-Path -LiteralPath $existingPath
        try {
            $importedCerts = @(Import-PfxCertificate -FilePath $pfxPath -CertStoreLocation Cert:\CurrentUser\My -Password $secure)
            $cert = $importedCerts | Where-Object { $_.HasPrivateKey } | Select-Object -First 1
            if (-not $cert) { $cert = $importedCerts | Select-Object -First 1 }
        } catch {
            # A copy of this certificate may already be installed; use it rather
            # than leaving a duplicate, and never remove the user's own copy.
            if (-not $certExisted) { throw }
            $cert = Get-Item -LiteralPath $existingPath
        }
    } elseif ($thumbprint) {
        $cert = Get-Item -LiteralPath ('Cert:\CurrentUser\My\' + $thumbprint)
    } else {
        throw 'Set SIGN_CERT_SHA1 or SIGN_PFX_PATH.'
    }
    if (-not $cert.HasPrivateKey) { throw 'The signing certificate has no private key.' }
    if ($cert.NotAfter -lt (Get-Date)) { throw 'The signing certificate has expired.' }

    $items = Get-Content -LiteralPath $Manifest -Raw | ConvertFrom-Json
    # Windows PowerShell returns a JSON array as one object; keep it iterable.
    if ($items -isnot [System.Array]) { $items = @($items) }
    $results = @()
    foreach ($item in $items) {
        $source = [string]$item.src
        $sig = Get-AuthenticodeSignature -LiteralPath $source
        $signedNow = $false
        if ($sig.Status -eq 'Valid') {
            $target = $source
            $status = 'already-valid'
        } else {
            if ([bool]$item.in_place) {
                $target = $source
            } else {
                $target = [string]$item.stage
                Copy-Item -LiteralPath $source -Destination $target -Force
            }
            Set-AuthenticodeSignature `
                -FilePath $target `
                -Certificate $cert `
                -HashAlgorithm SHA256 `
                -TimestampServer $TimestampServer | Out-Null
            $sig = Get-AuthenticodeSignature -LiteralPath $target
            $status = [string]$sig.Status
            $signedNow = $true
        }
        $signer = if ($sig.SignerCertificate) { [string]$sig.SignerCertificate.Subject } else { '' }
        $issuer = if ($sig.SignerCertificate) { [string]$sig.SignerCertificate.Issuer } else { '' }
        $certThumbprint = if ($sig.SignerCertificate) { [string]$sig.SignerCertificate.Thumbprint } else { '' }
        $results += [pscustomobject]@{
            id          = [string]$item.id
            dest        = [string]$item.dest
            path        = $target
            status      = $status
            signed_now  = $signedNow
            signer      = $signer
            issuer      = $issuer
            thumbprint  = $certThumbprint
            timestamped = [bool]$sig.TimeStamperCertificate
        }
    }
    $results | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $Output -Encoding UTF8
} finally {
    foreach ($imported in $importedCerts) {
        if ($beforeThumbprints -notcontains $imported.Thumbprint) {
            Remove-Item -LiteralPath ('Cert:\CurrentUser\My\' + $imported.Thumbprint) -Force -ErrorAction SilentlyContinue
        }
    }
}
