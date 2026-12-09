<#
.SYNOPSIS
    Sign the bundled NexusVox.exe, build the Inno Setup installer around it, then sign the installer; optionally
    build the Pro add-on into the app first (-ProCheckout).

.DESCRIPTION
    The release is signed on the maintainer's PC, never in CI: the Certum cloud certificate (SimplySign) needs a
    one-time code from a phone for every login. Order matters. The installer contains NexusVox.exe, so the exe is
    signed first, the installer is built from that signed exe, and the installer is signed last. Both signatures
    carry an RFC 3161 timestamp, so they stay valid after the certificate expires.

    Prerequisites (docs/SIGNING.md has the full release steps):
      1. `python packaging/build.py` has produced dist\NexusVox\NexusVox.exe (the bootloader built from source).
      2. SimplySign Desktop is running and logged in, so the certificate is visible to Windows as a virtual
         smart card.
      3. signtool.exe (Windows SDK) and Inno Setup 6 are installed.

    The script never reads, prints or stores certificate secrets. The certificate is picked by its public
    thumbprint; the private key stays in the SimplySign virtual smart card.

.PARAMETER Thumbprint
    SHA-1 thumbprint of the signing certificate (public data). Defaults to $env:NEXUSVOX_SIGN_THUMBPRINT. When
    both are empty and exactly one code-signing certificate with a private key sits in the CurrentUser store,
    that one is used.

.PARAMETER TimestampUrl
    RFC 3161 timestamp server. Defaults to Certum's (http://time.certum.pl).

.PARAMETER SignTool
    Path to signtool.exe. Default: $env:SIGNTOOL, PATH, then the newest x64 signtool in the Windows SDK.

.PARAMETER Python
    The Python used to run packaging/build_installer.py. Default: python.

.PARAMETER AppExe
    The bundled exe to sign. Default: dist\NexusVox\NexusVox.exe.

.PARAMETER InstallerExe
    The installer the build produces. Default: dist\installer\NexusVox-Setup.exe.

.PARAMETER BuildInstaller
    Script block that builds the installer. Default: runs packaging/build_installer.py. The self-test replaces it.

.PARAMETER ProCheckout
    Path to a local nexusvox-pro checkout. When given, its tools\build_extensions.py (run with -Python, which needs
    nuitka and MSVC) fills the `extensions` folder next to the app exe before anything is signed, so the installer
    carries Pro, locked until a licence key is entered. The checkout must have no uncommitted changes and its HEAD
    must be a tag or origin/main; the build uses an export of that commit, so ignored files never ship and nothing is
    written into the checkout. An `extensions` folder from an earlier run is replaced, and removed again when the
    build fails. Without it a leftover `extensions` folder next to the exe is refused (it would ship Pro from an
    earlier run, unnoticed): run `python packaging\build.py --clean` for a core-only release, or pass
    -AllowExistingExtensions.

.PARAMETER AllowExistingExtensions
    Without -ProCheckout: pack the `extensions` folder that is already next to the app exe. The script prints which
    packages it holds, so the release notes can name them. Not needed with -ProCheckout, which replaces the folder.

.PARAMETER Tag
    Release tag (for example v1.0.4). When given, the signed installer is uploaded to that release under both asset
    names with one `gh release upload --clobber`: `NexusVox-Setup.exe` (website download, manual installs) and
    `NexusVox-Update.exe` (a byte-identical copy that only the in-app updater downloads), so GitHub's download counts
    separate new installs from in-app updates. Without it nothing is uploaded; the copy is still made next to the
    installer.

.PARAMETER PfxPath
    TEST ONLY. Sign with this .pfx file instead of a certificate in the store. Used by
    packaging/test_sign_release.ps1 with a throw-away self-signed certificate. Never point it at a real
    certificate: Certum does not hand out the private key.

.PARAMETER PfxPassword
    TEST ONLY. Password of the test .pfx.

.PARAMETER NoTimestamp
    TEST ONLY, and only together with -PfxPath: skip the timestamp. A release is never signed without one.

.PARAMETER SkipVerify
    TEST ONLY, and only together with -PfxPath: skip `signtool verify /pa`, which fails on an untrusted
    self-signed certificate by design. A release is always verified.

.EXAMPLE
    powershell -File packaging\sign_release.ps1 -Thumbprint 0123456789ABCDEF0123456789ABCDEF01234567

.EXAMPLE
    powershell -File packaging\sign_release.ps1 -ProCheckout F:\Claude-Projects\nexusvox-pro -Tag v1.0.5
#>
[CmdletBinding()]
param(
    [string]$Thumbprint = $env:NEXUSVOX_SIGN_THUMBPRINT,
    [string]$TimestampUrl = "http://time.certum.pl",
    [string]$SignTool = $env:SIGNTOOL,
    [string]$Python = "python",
    [string]$AppExe,
    [string]$InstallerExe,
    [scriptblock]$BuildInstaller,
    [string]$ProCheckout,
    [switch]$AllowExistingExtensions,
    [string]$Tag,
    [string]$PfxPath,
    [string]$PfxPassword,
    [switch]$NoTimestamp,
    [switch]$SkipVerify
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

. (Join-Path $PSScriptRoot "sign_helpers.ps1")

$root = Split-Path -Parent $PSScriptRoot
if (-not $AppExe) { $AppExe = Join-Path $root "dist\NexusVox\NexusVox.exe" }
if (-not $InstallerExe) { $InstallerExe = Join-Path $root "dist\installer\NexusVox-Setup.exe" }
if (-not $BuildInstaller) {
    # Inno Setup runs the same signtool command (--sign-command) on the uninstaller it embeds and on the setup, so
    # the unins000.exe that lands in the user's install folder is signed too.
    $BuildInstaller = {
        & $Python (Join-Path $root "packaging\build_installer.py") --sign-command (Get-InnoSignCommand)
        if ($LASTEXITCODE -ne 0) { throw "build_installer.py failed (exit code $LASTEXITCODE)" }
    }
}

function Resolve-Thumbprint {
    if ($Thumbprint) { return ConvertTo-Thumbprint $Thumbprint }
    # Only public certificate data is read here: the thumbprint, the key flag and the key usage.
    $candidates = @(Get-ChildItem Cert:\CurrentUser\My | Where-Object { Test-CodeSigningCertificate $_ })
    if ($candidates.Count -eq 1) { return $candidates[0].Thumbprint }
    if ($candidates.Count -eq 0) {
        throw "No code-signing certificate with a private key in Cert:\CurrentUser\My. Is SimplySign Desktop logged in?"
    }
    throw "$($candidates.Count) code-signing certificates found. Pass -Thumbprint (or set NEXUSVOX_SIGN_THUMBPRINT)."
}

function Invoke-SignTool([string[]]$Arguments) {
    # The output is shown as it is; none of it contains secrets (the PIN is never passed on a command line).
    & $script:signtoolPath @Arguments
    if ($LASTEXITCODE -ne 0) { throw "signtool failed (exit code $LASTEXITCODE): signtool $($Arguments[0])" }
}

function Get-SignArguments([string]$Target) {
    $arguments = @("sign", "/fd", "SHA256", "/d", "NexusVox", "/du", "https://nightshift-ai.de")
    if ($PfxPath) {
        $arguments += @("/f", $PfxPath)
        if ($PfxPassword) { $arguments += @("/p", $PfxPassword) }
    } else {
        $arguments += @("/sha1", $script:certThumbprint)
    }
    if (-not $NoTimestamp) { $arguments += @("/tr", $TimestampUrl, "/td", "SHA256") }
    return $arguments + $Target
}

function Get-InnoSignCommand {
    # The command Inno Setup runs for each file it signs: `$f` is the file, `$q` a double quote (Inno's own syntax).
    $parts = @('$q' + $script:signtoolPath + '$q')
    $parts += Get-SignArguments '$f' | ForEach-Object { if ($_ -match '\s') { '$q' + $_ + '$q' } else { $_ } }
    return $parts -join " "
}

function Sign-File([string]$Path) {
    Write-Host "Signing $Path"
    Invoke-SignTool (Get-SignArguments $Path)
    if (-not $SkipVerify) { Invoke-SignTool @("verify", "/pa", "/v", $Path) }
}

function Write-ShippedPackages([string]$Extensions) {
    # The dependencies are whatever pip resolved today (Pro's pyproject gives ranges): print them for the release notes.
    $packages = @(Get-ChildItem -LiteralPath $Extensions -Directory -Filter "*.dist-info" | ForEach-Object { $_.Name -replace "\.dist-info$", "" })
    Write-Host "Packages in ${Extensions}: $($packages -join ', ')"
}

function Build-ProExtensions($Commit) {
    $extensions = Join-Path (Split-Path -Parent (Resolve-Path -LiteralPath $AppExe).ProviderPath) "extensions"
    # The Pro build refuses a folder that already holds one; a rerun starts from nothing.
    if (Test-Path -LiteralPath $extensions) { Remove-Item -LiteralPath $extensions -Recurse -Force }
    $export = Join-Path ([IO.Path]::GetTempPath()) ("nexusvox-pro-build-" + [guid]::NewGuid().ToString("N"))
    $archive = "$export.zip"
    $built = $false
    try {
        # An export of the commit, not the working folder: an ignored build\ folder there would end up in the package.
        $null = Invoke-ProGit $Commit.Path @("archive", "--format=zip", "--output=$archive", $Commit.Sha)
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($archive, $export)
        Write-Host "Building the Pro add-on into $extensions"
        # Without --python it compiles for the interpreter running it; never --allow-single-key for a release.
        & $Python (Join-Path $export "tools\build_extensions.py") --extensions $extensions | Out-Host
        if ($LASTEXITCODE -ne 0) {
            throw "The Pro build or its ship check failed (build_extensions.py exit code $LASTEXITCODE, error above). Nothing was signed."
        }
        $built = $true
        Write-ShippedPackages $extensions
    } finally {
        # A half-built add-on can hold the plain licence source: a later run without -ProCheckout must not ship it.
        if (-not $built -and (Test-Path -LiteralPath $extensions)) { Remove-Item -LiteralPath $extensions -Recurse -Force }
        Remove-Item -LiteralPath $export, $archive -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# --- Checks before anything is signed or built.
if (($NoTimestamp -or $SkipVerify) -and -not $PfxPath) {
    throw "-NoTimestamp and -SkipVerify are for the self-signed test only: a release is always timestamped and verified."
}
if ($PfxPath -and -not (Test-Path -LiteralPath $PfxPath)) { throw "Test certificate not found: $PfxPath" }
if (-not (Test-Path -LiteralPath $AppExe)) { throw "$AppExe not found. Run 'python packaging/build.py' first." }
$proCommit = $null
if ($ProCheckout) {
    $proCommit = Get-ProCommit $ProCheckout
    Write-Host "Pro commit: $($proCommit.Sha) ($($proCommit.Ref)) $($proCommit.Subject)"
}
if (-not $ProCheckout) {
    $leftover = Join-Path (Split-Path -Parent (Resolve-Path -LiteralPath $AppExe).ProviderPath) "extensions"
    if (Test-Path -LiteralPath $leftover) {
        if (-not $AllowExistingExtensions) {
            throw "$leftover exists and no -ProCheckout was given: the installer would ship that Pro build from an earlier run. Run 'python packaging\build.py --clean' for a core-only release, give -ProCheckout, or give -AllowExistingExtensions to ship it as it is."
        }
        Write-Host "Shipping the existing extensions folder as it is."
        Write-ShippedPackages $leftover
    }
}
$script:signtoolPath = Find-SignToolPath $SignTool
Write-Host "signtool: $script:signtoolPath"
if (-not $PfxPath) {
    $script:certThumbprint = Resolve-Thumbprint
    $cert = Get-Item "Cert:\CurrentUser\My\$script:certThumbprint" -ErrorAction SilentlyContinue
    if (-not $cert) { throw "Certificate $script:certThumbprint not found in Cert:\CurrentUser\My. Is SimplySign Desktop logged in?" }
    Write-Host "Certificate: $($cert.Subject) (valid until $($cert.NotAfter.ToString('yyyy-MM-dd')))"
}

# --- Pro goes into the app folder first: the installer is built from that folder.
if ($proCommit) { Build-ProExtensions $proCommit }

# --- 1. The bundled exe, 2. the installer built from it (Inno signs the uninstaller and the setup), 3. the installer
# again: signing is repeated on purpose so the result never depends on what the build command did.
Sign-File $AppExe
if (Test-Path -LiteralPath $InstallerExe) { Remove-Item -LiteralPath $InstallerExe -Force }  # never sign a stale build
# The update copy of an earlier release must not survive a failed run: a manual upload would publish its old bytes.
$updateExe = Join-Path (Split-Path -Parent $InstallerExe) "NexusVox-Update.exe"
if (Test-Path -LiteralPath $updateExe) { Remove-Item -LiteralPath $updateExe -Force }
Write-Host "Building the installer"
& $BuildInstaller
if (-not (Test-Path -LiteralPath $InstallerExe)) { throw "The installer build did not produce $InstallerExe" }
Sign-File $InstallerExe

$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $InstallerExe).Hash
# The same signed file under the second name; Copy-Item keeps every byte, so the signature stays valid.
Copy-Item -LiteralPath $InstallerExe -Destination $updateExe -Force
if ($Tag) {
    # Only a draft may be overwritten: a mistyped or older tag must not replace the installer of a published release.
    $isDraft = (& gh release view $Tag --json isDraft --jq ".isDraft")
    if ($LASTEXITCODE -ne 0) { throw "gh release view $Tag failed (exit code $LASTEXITCODE)" }
    if ("$isDraft" -ne "true") { throw "Release $Tag is not a draft: refusing to replace its assets." }
    Write-Host "Uploading both asset names to release $Tag"
    & gh release upload $Tag $InstallerExe $updateExe --clobber
    if ($LASTEXITCODE -ne 0) { throw "gh release upload failed (exit code $LASTEXITCODE)" }
}

Write-Host ""
Write-Host "Done. Signed installer: $InstallerExe"
Write-Host "Update copy: $updateExe"
Write-Host "SHA256: $hash"
if ($proCommit) { Write-Host "Pro commit in this build: $($proCommit.Sha) ($($proCommit.Ref))" }
