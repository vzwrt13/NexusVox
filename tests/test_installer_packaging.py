"""The installer's build helpers (packaging/third_party_notices.py, packaging/build_installer.py)."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest
from packaging_scripts import PACKAGING, load_packaging_script

notices = load_packaging_script("third_party_notices")
build_installer = load_packaging_script("build_installer")


def make_dist(tmp_path: Path, name: str, files: dict[str, str], requires: tuple[str, ...] = (), extra_meta: str = ""):
    """An installed distribution on disk: `<name>-1.0.dist-info` plus the given files (path -> content)."""
    info = tmp_path / f"{name}-1.0.dist-info"
    info.mkdir()
    lines = [f"Name: {name}", "Version: 1.0", *(f"Requires-Dist: {r}" for r in requires)]
    (info / "METADATA").write_text("\n".join(lines) + "\n" + extra_meta, encoding="utf-8")
    record = [f"{name}-1.0.dist-info/METADATA,,"]
    for relative, content in files.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        record.append(f"{relative},,")
    (info / "RECORD").write_text("\n".join(record), encoding="utf-8")
    return metadata.PathDistribution(info)


@pytest.mark.parametrize(
    "path",
    [
        "pkg-1.0.dist-info/licenses/COPYING.LGPL",
        "pkg-1.0.dist-info/LICENSE.APACHE",
        "pkg-1.0.dist-info/LICENSE.PSF",
        "pkg-1.0.dist-info/licenses/anything-at-all",
        "pkg/LICENSE",
        "pkg-1.0.dist-info/NOTICE",
    ],
)
def test_licence_files_are_found_whatever_their_extension(path):
    assert notices._is_licence_file(metadata.PackagePath(path))


@pytest.mark.parametrize("path", ["pkg/license_utils.py", "pkg/deep/er/LICENSE", "tests/LICENSE", "pkg/COPYING.dll"])
def test_other_files_are_not_licence_texts(path):
    assert not notices._is_licence_file(metadata.PackagePath(path))


def test_every_licence_file_of_a_package_is_kept(tmp_path):
    dist = make_dist(
        tmp_path,
        "pynput",
        {
            "pynput-1.0.dist-info/licenses/COPYING.LGPL": "LGPL text",
            "pynput-1.0.dist-info/licenses/COPYING": "GPL text",
        },
    )
    assert {name for name, _ in notices.licence_texts(dist, overrides=tmp_path / "none")} == {"COPYING.LGPL", "COPYING"}


def test_an_override_stands_in_for_a_wheel_without_a_licence(tmp_path):
    dist = make_dist(tmp_path, "tokenizers", {})
    overrides = tmp_path / "licences"
    overrides.mkdir()
    (overrides / "tokenizers.txt").write_text("Apache text", encoding="utf-8")
    assert notices.licence_texts(dist, overrides=overrides) == [("tokenizers.txt", "Apache text")]
    assert notices.licence_texts(dist, overrides=tmp_path / "none") == []


def test_checked_in_overrides_exist_for_the_packages_that_need_them():
    for name in ("ctranslate2", "tokenizers", "flatbuffers", "sherpa-onnx-core"):
        assert (PACKAGING / "licences" / f"{name}.txt").read_text(encoding="utf-8").strip()


def test_sherpa_onnx_core_gets_its_apache_text_from_the_checked_in_override(tmp_path):
    # The Pro add-on's sherpa-onnx pulls in sherpa-onnx-core, whose wheel carries no licence file.
    dist = make_dist(tmp_path, "sherpa-onnx-core", {"sherpa_onnx/lib/sherpa-onnx-c-api.dll": ""})
    [(name, text)] = notices.licence_texts(dist)
    assert name == "sherpa-onnx-core.txt"
    assert "Apache License" in text and "Version 2.0, January 2004" in text
    assert "Xiaomi" in text
    assert notices.package_entry(dist) is not None


def test_a_required_package_that_is_not_installed_fails_instead_of_vanishing(tmp_path):
    root = make_dist(tmp_path, "root", {}, requires=("ghost>=1",))

    def lookup(name):
        if notices.canonicalize_name(name) == "root":
            return root
        raise metadata.PackageNotFoundError(name)

    with pytest.raises(notices.MissingLicenceError, match="ghost"):
        notices.runtime_distributions("root", lookup=lookup)


def test_requirements_are_followed_by_canonical_name_and_markers_are_honoured(tmp_path):
    dists = {
        "root": make_dist(
            tmp_path, "root", {}, requires=("Some_Dep>=1", 'skipped; sys_platform == "nope"', 'e; extra == "x"')
        ),
        "some-dep": make_dist(tmp_path, "Some_Dep", {}),
    }
    found = notices.runtime_distributions("root", lookup=lambda n: dists[notices.canonicalize_name(n)])
    assert [d.metadata["Name"] for d in found] == ["Some_Dep"]


def test_the_homepage_is_the_homepage_not_just_the_first_url(tmp_path):
    dist = make_dist(
        tmp_path,
        "pkg",
        {},
        extra_meta="Project-URL: Documentation, https://docs.example\nProject-URL: Source, https://src.example\n",
    )
    assert notices.homepage(dist) == "https://src.example"
    bare = make_dist(tmp_path, "bare", {}, extra_meta="Project-URL: Changelog, https://log.example\n")
    assert notices.homepage(bare) == ""


def test_native_libraries_are_named_and_gpl_ones_are_called_out(tmp_path):
    assert notices.identify_binary("libx264-165-0f71.dll") == ("x264", "GPL-2.0-or-later")
    assert notices.identify_binary("libmp3lame-0.dll")[1].startswith("LGPL")
    assert notices.identify_binary("something-new.dll")[0] == "not identified"

    internal = tmp_path / "_internal"
    (internal / "av.libs").mkdir(parents=True)
    (internal / "av.libs" / "libx264-165-abc.dll").write_bytes(b"")
    (internal / "python312.dll").write_bytes(b"")
    section = notices._binaries_section(tmp_path)
    assert "libx264-165-abc.dll\n    x264 - GPL-2.0-or-later" in section and "python312.dll" in section
    assert notices.bundle_gpl_parts(tmp_path) == [f"{Path('_internal/av.libs/libx264-165-abc.dll')} is a GPL library"]


def test_no_gpl_library_means_no_gpl_notice(tmp_path):
    (tmp_path / "_internal").mkdir()
    (tmp_path / "_internal" / "python312.dll").write_bytes(b"")
    assert notices.bundle_gpl_parts(tmp_path) == []


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.7.0", "0.7.0.0"),
        ("1.0.0rc1", "1.0.0.0"),
        ("1.2", "1.2.0.0"),
        ("1.0.0.dev3", "1.0.0.0"),
        ("2.3.4.5", "2.3.4.5"),
    ],
)
def test_the_installer_gets_a_numeric_only_file_version(version, expected):
    assert build_installer.numeric_version(version) == expected


def test_a_version_without_digits_is_refused():
    with pytest.raises(ValueError):
        build_installer.numeric_version("dev")


def test_iscc_signs_nothing_without_a_sign_command():
    command = build_installer.iscc_command("ISCC.exe", "1.0.0")
    assert command[0] == "ISCC.exe"
    assert "/DAppVersion=1.0.0" in command
    assert not any(argument.startswith(("/S", "/DSignInstaller")) for argument in command)


def test_iscc_gets_the_sign_command_for_the_setup_and_the_uninstaller():
    command = build_installer.iscc_command("ISCC.exe", "1.0.0", "signtool sign $f")
    assert "/Snexusvox=signtool sign $f" in command  # the sign tool the script's SignTool= directive names
    assert "/DSignInstaller=1" in command
    assert command[-1].endswith("nexusvox.iss")
    iss = (PACKAGING / "nexusvox.iss").read_text(encoding="utf-8")
    assert "SignTool=nexusvox" in iss
    assert "SignedUninstaller=yes" in iss


def test_the_bootloader_check_flags_the_shared_prebuilt_stub():
    check = load_packaging_script("check_bootloader")
    published = {"run.exe": b"shared", "runw.exe": b"shared-w"}
    assert check.identical_stubs({"run.exe": b"shared", "runw.exe": b"shared-w"}, published) == ["run.exe", "runw.exe"]
    assert check.identical_stubs({"run.exe": b"mine", "runw.exe": b"shared-w"}, published) == ["runw.exe"]
    assert check.identical_stubs({"run.exe": b"mine", "runw.exe": b"mine-w"}, published) == []


@pytest.mark.skipif(sys.platform != "win32", reason="signtool and Authenticode are Windows-only")
def test_the_release_signing_script_signs_the_exe_then_the_installer():
    """packaging/sign_release.ps1 with throw-away self-signed certificates: never the real certificate."""
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("PowerShell not found")
    result = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PACKAGING / "test_sign_release.ps1")],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode == 77:  # the script's own "signtool.exe (Windows SDK) not installed"
        pytest.skip(result.stdout.strip())
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_installer_accepts_windows_10_2004_and_newer():
    iss = (PACKAGING / "nexusvox.iss").read_text(encoding="utf-8")
    assert "MinVersion=10.0.19041" in iss


def _bundle_with_extensions(tmp_path: Path) -> Path:
    """A bundle whose `extensions` folder holds what `pip install --target` leaves: the add-on and a dependency."""
    bundle = tmp_path / "NexusVox"
    extensions = bundle / "extensions"
    extensions.mkdir(parents=True)
    make_dist(extensions, "nexusvox-pro", {"nexusvox_pro/__init__.py": ""})
    make_dist(extensions, "sherpa-onnx", {"sherpa_onnx-1.0.dist-info/licenses/LICENSE": "Apache sherpa text"})
    (extensions / "sherpa_onnx" / "lib").mkdir(parents=True)
    (extensions / "sherpa_onnx" / "lib" / "onnxruntime.dll").write_bytes(b"MZ")
    return bundle


def test_the_packages_in_extensions_are_read_but_not_the_add_on_itself(tmp_path):
    names = [d.metadata["Name"] for d in notices.extension_distributions(_bundle_with_extensions(tmp_path))]
    assert names == ["sherpa-onnx"]
    assert notices.extension_distributions(tmp_path / "no-bundle") == []


def test_the_dlls_of_the_extensions_are_listed_among_the_native_libraries(tmp_path):
    bundle = _bundle_with_extensions(tmp_path)
    assert [p.name for p in notices.bundled_binaries(bundle)] == ["onnxruntime.dll"]


def test_a_gpl_dll_in_extensions_is_refused_like_one_in_the_app(tmp_path):
    bundle = _bundle_with_extensions(tmp_path)
    (bundle / "extensions" / "libx264-164.dll").write_bytes(b"MZ")
    with pytest.raises(notices.GplLibraryError, match="libx264-164.dll is a GPL library"):
        notices.build_notices(bundle)


def test_the_installer_replaces_the_extensions_folder_only_when_it_carries_one():
    iss = (PACKAGING / "nexusvox.iss").read_text(encoding="utf-8")
    start = iss.index("[InstallDelete]")
    assert "#if DirExists(" in iss[start - 200 : start]
    assert 'Name: "{app}\\extensions"' in iss[start : iss.index("#endif", start)]


def test_the_notices_credit_parakeet_ultra_and_the_copy_the_app_downloads():
    from nexusvox.config import MODEL_REGISTRY

    ultra = MODEL_REGISTRY["parakeet-tdt-0.6b-ultra"]
    (entry,) = re.findall(r"^    Parakeet Ultra - .*?(?=^    \w+ TDT|^\n)", notices.FOOTER, re.S | re.M)
    for part in ("CC-BY-4.0", "Moondream", "NVIDIA", ultra["hf_name"], ultra["download_repo"]):
        assert part in entry, part
    assert notices.FOOTER.splitlines()[1] == "-" * len("Speech models")
