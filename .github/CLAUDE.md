# NexusVox — CI/CD

## Workflows

**CI** (`.github/workflows/ci.yml`) — runs once per PR (`pull_request`) and on every push to `main`: Ruff lint + format check on Linux/3.11, then pytest on `ubuntu-latest` × Python 3.11/3.12/3.13 plus one `windows-latest` job on Python 3.13 (4 jobs, `fail-fast: false`). Windows minutes bill double and are slower, so Windows runs the suite once, for the Win32 tests that skip on Linux; the packaging smoke test still runs on both.

**Release** (`.github/workflows/release.yml`) — runs on version tags (`v*.*.*`): lint, the full test matrix (`ubuntu-latest` × `windows-latest` × Python 3.11/3.12/3.13, as releases are rare), build `.whl` + `.tar.gz` on Linux/3.11, build the Windows installer (the `installer` job calls `installer.yml`), create a **draft** GitHub Release with the wheel, the sdist and the unsigned installer under two names (`NexusVox-Setup.exe` for the website, `NexusVox-Update.exe`, a byte-identical copy, for the in-app updater: GitHub's per-asset download counts then separate new installs from updates; only apps from 1.0.4 on download the update copy, so older apps' updates still count as Setup downloads), then attach the LGPL FFmpeg's source to it (`packaging/attach_ffmpeg_source.py`; the `installer` job runs its `--dry-run` before the build, so a source archive GitHub no longer serves as pinned fails early) (publish it once the signed installer has replaced the unsigned one, `docs/SIGNING.md`).

**Installer** (`.github/workflows/installer.yml`) — on `windows-latest` / Python 3.12, Inno Setup pinned (`INNO_SETUP_VERSION`; the job installs that version if the runner has another): `pip install .`, then PyInstaller built from its source distribution (`PYINSTALLER_COMPILE_BOOTLOADER=1` with `pip install --no-cache-dir --no-binary pyinstaller`: the bootloader is compiled on the runner instead of using the shared prebuilt one, and `packaging/check_bootloader.py` fails the step when the installed stubs equal the ones PyPI publishes), `packaging/build.py` (one-folder app; it first replaces PyPI's PyAV, whose FFmpeg carries the GPL x264/x265, with PyAV built from its sdist against BtbN's LGPL FFmpeg - `packaging/lgpl_av.py`: ~100 MB of SHA-256-pinned downloads, an MSVC compile, a wheel cached in `build/lgpl-av/` - and refuses an app with a GPL DLL or GPL configure switch), `packaging/build_installer.py` (writes `THIRD_PARTY_NOTICES.txt` with `packaging/third_party_notices.py` - it fails the build for a bundled package without a licence text, add `packaging/licences/<name>.txt` for such a wheel - then compiles `packaging/nexusvox.iss`, version from `pyproject.toml`), then a check that `NexusVox.exe` and `NexusVox-Setup.exe` carry the logo (some pixel of the extracted icon is the violet of the mark; `packaging/nexusvox.ico` is made by `packaging/make_icon.py` from the kit files in `packaging/icon_sources/` and `src/nexusvox/system/tray_icons/` and used by `nexusvox.spec` and `SetupIconFile`), then one PowerShell script with a log per Setup/uninstaller run: silent install, start of the installed app (waits for "NexusVox started" in the log), an install attempt over the running app (must exit non-zero and say NexusVox is running), an upgrade (old `_internal` files gone, add-ons kept, unticked autostart removes the Run value) and uninstalls that check user data survives unless `/DELETEDATA` / `/DELETEMODELS` are given (it waits for the uninstaller's "Log closed." line). Called by the release workflow; also runs on pull requests that touch `packaging/`, `src/`, the licence files, `pyproject.toml` or either workflow file; a newer push cancels a running pull-request build. Only release runs upload the installer. CI never signs: the installer it publishes is unsigned, and the maintainer replaces it with the locally signed one (`packaging/sign_release.ps1`, tested by `packaging/test_sign_release.ps1`; steps in `docs/SIGNING.md`). The CI installer is core-only: Pro is built into the signed one locally (`-ProCheckout`), because CI has no token for the private repository. An installer that carries `extensions` replaces that folder on an upgrade (`[InstallDelete]`), so CI's upgrade step, which keeps a marker file there, covers the core-only case only. Its file name is **`NexusVox-Setup.exe` for every version**: the website links to `releases/latest/download/NexusVox-Setup.exe`, so never put a version in it.


## Releasing

1. Update `version` in `pyproject.toml` **and** `__version__` in `src/nexusvox/__init__.py` -- they must agree
2. Merge that through a pull request like any other change
3. Write the tag message to `release-notes/v<version>.md` in the same pull request (first line = release title, then features / fixes / docs and upgrade notes). Tag the merge commit on `main` with an **annotated** tag:

   ```bash
   git tag -a v0.2.0 -F release-notes/v0.2.0.md   # or without -F to use an editor
   git push origin v0.2.0
   ```

4. The release workflow lints, runs the full test matrix, builds the wheel and
   sdist, verifies the built wheel with `scripts/packaging_smoke_test.py`, and
   creates a draft GitHub Release with both artifacts and the unsigned installer attached as `NexusVox-Setup.exe` and `NexusVox-Update.exe`
5. Sign the installer locally, replace the asset on the draft and publish it (`docs/SIGNING.md`: SimplySign login, `packaging\sign_release.ps1 -ProCheckout <nexusvox-pro checkout> -Tag <tag>` for the public installer, which carries the Pro add-on built from that checkout on this PC (the section "A release with Pro" in `docs/SIGNING.md`; without `-ProCheckout` the installer is core-only), which uploads both names, `signtool verify /pa /v`, a check that the draft holds the FFmpeg source, `gh release edit --draft=false`). If the certificate is not ready, publish the draft unsigned and say so in the release notes

**The tag annotation becomes the release page.** Its first line is the release
title, the rest is the body, and GitHub's generated list of merged pull requests
is appended below it. Write the annotation for someone who has never seen the
project: what this version is and what changed, not a restatement of the commit
log -- the appended list already covers that.

A lightweight tag (`git tag v0.2.0` without `-a`) still produces a release, but
it has no annotation, so the release is titled with the bare tag name and has no
body beyond the generated list.

## Repository

Branching model: `main` (stable) + `feature/*` / `fix/*` branches merged via PR. Direct commits and pushes to `main` are rejected by the hooks in `.githooks/` (see CONTRIBUTING.md); branch protection replaces them as the authoritative check once the repository is public.
