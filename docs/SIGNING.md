# Signing a release

The Windows installer (`NexusVox-Setup.exe`), the uninstaller inside it (`unins000.exe`) and the `NexusVox.exe` it
installs are signed with the company's **Certum Standard Code Signing in the Cloud** certificate (organisation
validated, SimplySign) and carry an RFC 3161 timestamp, so the signatures stay valid after the certificate expires.

Signing happens **on the maintainer's PC, not in CI**: SimplySign asks for a one-time code from a phone at every
login, and the private key never leaves Certum. A tag run creates a **draft** release with the installer CI built
(unsigned); the signed installer built on your PC replaces it, and only then is the draft published. Nobody can download
the unsigned file in between.

**Never print, read, copy or commit certificate secrets, PINs or QR codes.** The script picks the certificate by its
public thumbprint and passes nothing secret on a command line.

## One-time setup

- SimplySign Desktop installed and set up with your Certum account.
- The Windows SDK signing tools (`signtool.exe`, found automatically under `Windows Kits\10\bin\*\x64`; or set `SIGNTOOL`).
- [Inno Setup](https://jrsoftware.org/isinfo.php) 6, the version in `INNO_SETUP_VERSION` of `.github/workflows/installer.yml`.
- Visual Studio C++ build tools, and a Python environment, created with the Python version the installer workflow
  builds with (`python-version` in `.github/workflows/installer.yml`; `build.py` stops when the running Python's
  major.minor differs, so the shipped build matches the installer CI tested), with NexusVox installed **as a regular package**
  (`pip install .`, not editable) and PyInstaller with a bootloader built from source, as in CI:

  ```powershell
  $env:PYINSTALLER_COMPILE_BOOTLOADER = "1"
  pip install --no-cache-dir --force-reinstall --no-binary pyinstaller "pyinstaller>=6,<7"
  python packaging\check_bootloader.py
  ```

  `--no-cache-dir` matters: pip otherwise reuses a cached PyInstaller wheel, which carries the shared prebuilt
  bootloader that antivirus engines flag. `check_bootloader.py` compares the installed bootloaders with the ones PyPI
  publishes and exits non-zero when they are identical. Run it again after any PyInstaller reinstall.

  Use an environment only for building: `packaging/build.py` replaces the PyAV from PyPI in it (its FFmpeg carries
  the GPL encoders x264 and x265) with PyAV built from source against an LGPL-only FFmpeg (`packaging/lgpl_av.py`).
  The first build downloads both sources (about 100 MB, pinned by SHA-256, kept in `build\lgpl-av\`) and compiles
  PyAV with the C++ build tools; later builds reuse the wheel. `python packaging\lgpl_av.py --check` tells whether
  the environment already has that build. `build.py` refuses an app that still contains a GPL library.
- Optional: set `NEXUSVOX_SIGN_THUMBPRINT` to the certificate's SHA-1 thumbprint (public data; SimplySign Desktop or
  `Get-ChildItem Cert:\CurrentUser\My` shows it; spaces and the invisible characters the Windows dialog adds are
  ignored). Without it the script uses the only code-signing certificate in the store and asks for `-Thumbprint` if
  there are several.

## Release steps

Do the normal release first ([.github/CLAUDE.md](../.github/CLAUDE.md#releasing)): version bump, pull request, annotated
tag. The tag run creates the draft release. Then, on your PC, from a checkout of the tag:

1. **Log in to SimplySign Desktop** (phone one-time code). The certificate now shows up as a virtual smart card.
2. **Reinstall the checkout into the signing environment**, check it, then build. A stale install there is what gets
   bundled, whatever the checkout says. The first command brings the dependencies up to the pins of this tag, the
   second replaces nexusvox itself even when the version number did not change:

   ```powershell
   python -m pip install .
   python -m pip install --no-deps --force-reinstall .
   python packaging\build.py --check
   python packaging\check_bootloader.py
   python packaging\build.py --clean
   ```

   `build.py --check` runs the checks `build.py` makes before every build and stops with one line when the running
   Python differs from the one `installer.yml` builds with, or the installed nexusvox (the `__version__` of the copy
   Python finds first) differs from the checkout. If it cannot read the Python version from the workflow, set
   `NEXUSVOX_CI_PYTHON` to it (for example `3.12`).
3. Run the script:

   ```powershell
   powershell -File packaging\sign_release.ps1 -Tag <tag>
   ```

   That builds a **core-only** installer. The public installer is meant to carry Pro: use "A release with Pro" below
   instead of this command.

   It signs `dist\NexusVox\NexusVox.exe`, builds the installer from the signed exe (`packaging/build_installer.py`;
   Inno Setup signs the embedded uninstaller and the setup with the same `signtool` command), signs
   `dist\installer\NexusVox-Setup.exe` again so the result never depends on the build, and runs `signtool verify /pa /v`
   on both files. With `-Tag` it then copies the installer to `dist\installer\NexusVox-Update.exe` (byte-identical, so
   the signature stays valid) and uploads both files to the draft with one `gh release upload --clobber`, which also
   does step 6. Parameters: `-Thumbprint`, `-TimestampUrl` (default `http://time.certum.pl`), `-SignTool`, `-Python`;
   `Get-Help .\packaging\sign_release.ps1` lists the rest.
4. Check the result yourself:

   ```powershell
   signtool verify /pa /v dist\installer\NexusVox-Setup.exe
   signtool verify /pa /v dist\NexusVox\NexusVox.exe
   ```

   Both must end with `Successfully verified`, show **NightShift AI GmbH** as the signer and list a timestamp.
5. **Install it once.** The shipped installer is the one built on your PC, not the one CI built and tested. Install
   `dist\installer\NexusVox-Setup.exe` over your current copy, start NexusVox, then check the Digital Signatures tab of
   `unins000.exe` in the install folder. If anything differs from CI's tested installer, stop here. (`-Tag` has already
   uploaded to the draft by now; a draft is not public, so fix and rerun the script, or delete the two assets.)
6. The unsigned installer on the draft was replaced by step 3 (`-Tag`), under both names: `NexusVox-Setup.exe` (the
   website links to it; manual installs) and `NexusVox-Update.exe` (only the in-app updater downloads it). GitHub counts
   downloads per asset, so new installs and in-app updates show up separately, with no telemetry:
   `gh release view <tag> --json assets --jq ".assets[] | [.name, .downloadCount]"`. Only apps from 1.0.4 on download
   `NexusVox-Update.exe`: an older app that updates still downloads `NexusVox-Setup.exe`, so the Setup count includes
   those updates until they have all moved on. The script refuses a tag that is not a draft. If you ran it without
   `-Tag`, upload both files by hand, **always both** (the app only uses the Update copy while it matches the Setup, but
   a draft left with CI's unsigned copy next to a signed Setup sends every update to the Setup count):

   ```powershell
   gh release upload <tag> dist\installer\NexusVox-Setup.exe dist\installer\NexusVox-Update.exe --clobber
   ```

7. **Check that the draft holds the FFmpeg source**, then publish. The installer ships an LGPL FFmpeg, and the LGPL asks
   for its source, so the release workflow attaches it to the draft itself (`packaging/attach_ffmpeg_source.py`, run
   from the tag: the FFmpeg commit the installer was built from, and the build scripts that name the source of every
   library linked into it). `gh release upload --clobber` of the installer leaves it alone. Look before you publish:

   ```powershell
   gh release view <tag> --json assets --jq ".assets[] | [.name, .size, .digest]"
   gh release edit <tag> --draft=false
   ```

   The list must show `ffmpeg-<version>-source.tar.gz` and `ffmpeg-builds-<release>-scripts.tar.gz` next to
   `NexusVox-Setup.exe` and `NexusVox-Update.exe`, and the Setup and Update lines must show the same size and digest
   (they are the same signed file). If they are missing (the workflow step failed), repair the draft from a checkout of the tag,
   which the script insists on: `git checkout <tag>`, then `python packaging\attach_ffmpeg_source.py <tag>` (it also
   refuses a release without the installer and a published one; `--allow-published` adds the source to a published
   release). If a run stops with "is not the pinned file", GitHub served other content for the same commit: check that
   `FFMPEG_COMMIT` is still the `g...` commit in `FFMPEG_VERSION`, pin the new digest in `SOURCE_ARCHIVES` through a
   pull request and tag after that, because the pins of a tag are the ones the script uses. The installer workflow
   runs `--dry-run` before it builds, so a pull request that touches the pins finds this early.

8. Log out of SimplySign Desktop.

### A release with Pro

The public installer carries the Pro add-on, locked until a licence key is entered. It is built here, on your PC, from
a local checkout of the private `nexusvox-pro` repository: CI holds no token for it, and the installer CI puts on the
draft is core-only. Once per signing environment you need Nuitka in it next to the Visual Studio C++ build tools; the
version is the one `nexusvox-pro` pins (see `tools\build_extensions.py` in the checkout), so the command below reads it
from there instead of repeating a number. Its `public_key.pem` must hold the current **and** the reserve key, or the build stops.

Log in to SimplySign Desktop (step 1), then run these in order, in the checkout of the tag with the signing environment
active. They replace steps 2 and 3:

```powershell
$pro = "F:\Claude-Projects\nexusvox-pro"
git -C $pro status --short                    # must print nothing
git -C $pro fetch origin
git -C $pro switch main                       # or: git -C $pro checkout <Pro tag>
git -C $pro merge --ff-only origin/main       # skip this line for a Pro tag

python -m pip install .
python -m pip install --no-deps --force-reinstall .
python -m pip install (Select-String -Path "$pro\tools\build_extensions.py" -Pattern "nuitka==[0-9.]+").Matches[0].Value
python packaging\build.py --check
python packaging\check_bootloader.py
python packaging\build.py --clean

powershell -File packaging\sign_release.ps1 -ProCheckout $pro -Tag <tag>
```

The script refuses a Pro checkout with uncommitted changes, or one whose HEAD is neither an annotated release tag
(`v1.2.3`; a lightweight or scratch tag does not count) nor `origin/main` as last fetched. It prints the Pro commit at
the start and the end (note it down with the release), builds an export of that commit with
`tools\build_extensions.py` into `dist\NexusVox\extensions` before signing anything, and stops if that build or its ship
check fails. It also prints the packages that went into `extensions`: the Pro dependencies are whatever pip resolved
within the ranges of Pro's `pyproject.toml`, so note those versions down with the release and compare them with the ones
Pro's CI tested.

What the installer does with the folder:

- The licence notices (`THIRD_PARTY_NOTICES.txt`) list the packages and DLLs in `extensions`, and the build stops on a GPL
  library there as it does in the app.
- An upgrade replaces `{app}\extensions` as a whole (`[InstallDelete]` in `nexusvox.iss`, only in an installer that
  carries the folder), so the old version's `.dist-info`, licensing module and dependencies cannot stay next to the new
  ones. A core-only installer leaves the folder alone.
- A run **without** `-ProCheckout` refuses a leftover `extensions` folder next to the app exe, because it would ship the
  Pro build of an earlier run. For a core-only release run `python packaging\build.py --clean` first;
  `-AllowExistingExtensions` ships the folder as it is and prints its packages.

Then do step 4 and step 5. To check Pro in the installed app, quit NexusVox from the tray, run
`dist\installer\NexusVox-Setup.exe` with *Start NexusVox* unticked on the last page, and start it once without a licence
key. The environment variable points the app at a key file that does not exist, so a key installed on your PC stays
where it is:

```powershell
$app = "$env:LOCALAPPDATA\Programs\NexusVox"
(Get-ChildItem "$app\extensions\nexusvox_pro" -Filter "licensing.*").Name     # only licensing.<abi>.pyd
Test-Path "$app\extensions\nexusvox_pro\public_key.pem"                        # False
$env:NEXUSVOX_PRO_LICENSE_FILE = "$env:TEMP\no-pro-licence.key"
Start-Process "$app\NexusVox.exe"
Remove-Item Env:NEXUSVOX_PRO_LICENSE_FILE
Start-Sleep -Seconds 30
Select-String "$env:LOCALAPPDATA\NexusVox\logs\nexusvox.log" -Pattern "Pro licence at start|Loaded extension nexusvox-pro" |
    Select-Object -Last 2
```

Both lines must carry the time of this start: `Pro licence at start: locked (missing, plan -)` and
`Loaded extension nexusvox-pro <version>`. If one is missing or older, wait a little and run `Select-String` again; if
it stays that way, do not publish. Afterwards quit NexusVox from the tray and start it normally. Then continue with
steps 7 and 8.

A core-only release after a Pro run needs a fresh `python packaging\build.py --clean` (see above: the script refuses the
leftover folder).

### Test the script without the real certificate

`powershell -File packaging\test_sign_release.ps1` creates a throw-away self-signed certificate in memory, runs the
whole flow on stand-in files and checks the order (exe signed, installer built, installer signed) and the guards. It
never touches SimplySign, the certificate store or `dist\`. `pytest tests/test_installer_packaging.py` runs it on Windows
when `signtool` is installed. Use only that certificate for experiments with the script.

## VirusTotal

Upload the signed installer to VirusTotal **only after the maintainer agrees**: an upload shares the file with
antivirus vendors and cannot be undone. When the maintainer agrees, put the report link and the number of engines
that flag the file into the release notes (`release-notes/v<version>.md`), and report a false positive to the
vendor that flags it. Do not upload other builds under the same version.

## What the app checks before it installs an update

*Install update* in the dashboard (`src/nexusvox/system/update_install.py`) downloads `NexusVox-Update.exe` (a copy of the
installer; releases without it fall back to `NexusVox-Setup.exe`) from the release and runs it only when Windows (`WinVerifyTrust`, through `system/authenticode.py`) confirms the signature is
valid and trusted, carries a timestamp, and the signing certificate's common name or organisation is exactly
`NightShift AI GmbH` (`SIGNER`). Anything else deletes the file unrun. So:

- An unsigned release (next section) cannot be installed from inside the app; users of the previous version get a
  red line and fall back to *Open the release page*.
- A new certificate under another name needs `SIGNER` changed in a release **before** the first one signed with it,
  or the in-app update of every older version refuses it.
- Keep the timestamp (`-TimestampUrl`): a release signed without one is refused.
- Revocation is checked for the whole chain except the root. A revoked certificate always refuses. When the CRL and
  OCSP servers cannot be reached (a network that blocks them), the check is repeated without revocation and the
  install goes ahead; the log says so (`revocation not checked`).
- The installer must stay per-user (`PrivilegesRequired=lowest`) and accept `/SILENT /SP- /NORESTART`, which is how the
  app runs it once it has quit.

## If the certificate is not ready: ship unsigned

An unsigned 1.0 is acceptable; a delayed 1.0 for a certificate is not. Skip steps 1 to 6 and 8, check step 7 (the draft
carries the FFmpeg source without any local work) and publish the draft as CI built it, and say so in the release
notes: *"This installer is not signed yet. Windows SmartScreen shows it as from an unknown publisher."* Sign from the
next release on.

## What users see: SmartScreen

A valid signature gives the SmartScreen and UAC dialogs a verified publisher name. It does **not** give instant
SmartScreen reputation: reputation builds with downloads of the same file, so a fresh release can still show the blue
"Windows protected your PC" dialog, signed or not. The user-facing steps are in the
[README](../README.md#download); in short: click **More info**, then **Run anyway**. Never change the file
name (`NexusVox-Setup.exe`, no version) and never publish two different builds under one version: reputation is tracked
per file, which is why the release stays a draft until the signed installer is on it.

Not signed: the DLL and `.pyd` files inside the app folder (only `NexusVox.exe`, the uninstaller and the setup are).
