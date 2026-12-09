# Helpers shared by sign_release.ps1 and test_sign_release.ps1 (dot-sourced; defines functions only).

function Find-SignToolPath {
    <#
    .SYNOPSIS
        The signtool.exe to use: the explicit path, PATH, then the newest x64 signtool in the Windows SDK.
        Throws "signtool not found" when there is none.
    #>
    param([string]$Explicit)
    if ($Explicit) {
        if (-not (Test-Path -LiteralPath $Explicit)) { throw "signtool not found at $Explicit" }
        return (Resolve-Path -LiteralPath $Explicit).Path
    }
    $onPath = Get-Command signtool.exe -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    $kits = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10\bin"
    if (Test-Path $kits) {
        # Sorted as versions: 10.0.9xxx is older than 10.0.22621, which a string sort gets wrong.
        $found = Get-ChildItem -Path $kits -Directory |
            Where-Object { $_.Name -match '^\d+(\.\d+){3}$' } |
            Sort-Object { [version]$_.Name } -Descending |
            ForEach-Object { Join-Path $_.FullName "x64\signtool.exe" } |
            Where-Object { Test-Path $_ } |
            Select-Object -First 1
        if ($found) { return $found }
    }
    throw "signtool not found. Install the Windows SDK (signing tools) or pass -SignTool / set SIGNTOOL."
}

function ConvertTo-Thumbprint {
    <#
    .SYNOPSIS
        Only the hex digits, upper case. A thumbprint copied from the Windows certificate dialog carries invisible
        characters (U+200E) and spaces; both are dropped.
    #>
    param([string]$Text)
    return ($Text -replace '[^0-9A-Fa-f]', '').ToUpperInvariant()
}

function Test-CodeSigningCertificate {
    <#
    .SYNOPSIS
        True for a certificate that may sign code: it has a private key, is not expired, and its Enhanced Key Usage
        lists code signing. Reads the extension through .NET, so a certificate without one (an empty list) is simply
        "no" and never an error under Set-StrictMode.
    #>
    param([Security.Cryptography.X509Certificates.X509Certificate2]$Certificate)
    if (-not $Certificate.HasPrivateKey -or $Certificate.NotAfter -le (Get-Date)) { return $false }
    foreach ($extension in $Certificate.Extensions) {
        if ($extension -is [Security.Cryptography.X509Certificates.X509EnhancedKeyUsageExtension]) {
            foreach ($usage in $extension.EnhancedKeyUsages) {
                if ($usage.Value -eq "1.3.6.1.5.5.7.3.3") { return $true }
            }
        }
    }
    return $false
}

function Invoke-ProGit {
    param([string]$Checkout, [string[]]$Arguments)
    $output = & git -C $Checkout @Arguments
    if ($LASTEXITCODE -ne 0) { throw "git $($Arguments[0]) failed in the Pro checkout $Checkout (exit code $LASTEXITCODE)" }
    return $output
}

function Get-ProCommit {
    <#
    .SYNOPSIS
        The commit of the Pro checkout that may go into a release: no uncommitted changes, and HEAD on an annotated
        release tag (v<major>.<minor>.<patch>...; a scratch or lightweight tag does not count) or on origin/main (the
        local remote-tracking ref; nothing is fetched). Throws with one line otherwise.
    #>
    param([string]$Checkout)
    if (-not (Test-Path -LiteralPath $Checkout -PathType Container)) { throw "Pro checkout not found: $Checkout" }
    $path = (Resolve-Path -LiteralPath $Checkout).ProviderPath
    # A folder inside some other repository must not pass for the checkout.
    if (Invoke-ProGit $path @("rev-parse", "--show-prefix")) { throw "$path is not the root of a git checkout" }
    $changes = @(Invoke-ProGit $path @("status", "--porcelain", "--untracked-files=normal"))
    if ($changes.Count -gt 0) {
        throw "The Pro checkout $path has uncommitted changes ($($changes.Count), first: $($changes[0].Trim())). Commit or discard them."
    }
    $sha = Invoke-ProGit $path @("rev-parse", "HEAD")
    # Annotated release tags only: `git tag try-fix` on an unmerged commit must not make it releasable.
    $tags = @(Invoke-ProGit $path @("for-each-ref", "--points-at", "HEAD", "--format=%(objecttype) %(refname:short)", "refs/tags"))
    $refs = @($tags | Where-Object { $_ -cmatch '^tag v\d+\.\d+\.\d+\S*$' } | ForEach-Object { $_.Substring(4) })
    $main = Invoke-ProGit $path @("for-each-ref", "--format=%(objectname)", "refs/remotes/origin/main")
    if ($main -eq $sha) { $refs += "origin/main" }
    if ($refs.Count -eq 0) {
        throw "The Pro checkout $path is at $sha, which is neither an annotated release tag (v1.2.3) nor origin/main. Check out a release tag or an up-to-date main."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $path "tools\build_extensions.py"))) {
        throw "The Pro checkout $path has no tools\build_extensions.py at $sha. Update it."
    }
    return [pscustomobject]@{
        Path = $path
        Sha = $sha
        Ref = $refs -join ", "
        Subject = Invoke-ProGit $path @("log", "-1", "--format=%s")
    }
}
