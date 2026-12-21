"""Connector Packages: Manifests checked against fixture files, one per rule, and installs of a
fixture package from a folder into a packages folder."""

import json
import re
import shutil
from pathlib import Path

import pytest

import kriflow_connectors.packages as packages_module
from kriflow_connectors import InstallError, ManifestError, Packages, read_manifest
from kriflow_connectors.packages import (
    ICON_BYTES,
    MANIFEST,
    NEW_MANIFEST,
    RECORD,
    check_manifest,
    permissions,
)

FIXTURES = Path(__file__).parent / "fixtures"
INVALID = sorted((FIXTURES / "manifests").glob("*.toml"))


def test_the_fixture_package_declares_every_section_and_passes() -> None:
    manifest = read_manifest(FIXTURES / "packages/echo")
    assert manifest["name"] == "echo"
    assert [c["key"] for c in manifest["config"]] == ["api_key", "endpoint", "voice", "account"]
    assert manifest["services"][0]["url"] == "endpoint"


@pytest.mark.parametrize("fixture", INVALID, ids=[f.stem for f in INVALID])
def test_an_invalid_manifest_is_refused_naming_the_field(fixture: Path, tmp_path: Path) -> None:
    expected = fixture.read_text().splitlines()[0].removeprefix("# error: ")
    shutil.copy(fixture, tmp_path / MANIFEST)
    with pytest.raises(ManifestError) as raised:
        read_manifest(tmp_path)
    assert str(raised.value).startswith(expected)


def test_a_templates_table_naming_an_owned_folder_passes_with_its_reserved_form() -> None:
    manifest = read_manifest(FIXTURES / "packages/echo")
    manifest["capabilities"] = ["check", "templates"]
    manifest["templates"] = {
        "folder": "echoes",
        "require": ["package.json", "src/index.ts"],
        "strip": ["video.mp4", "node_modules"],
        "guide": "TEMPLATE.md",
        "prepare": ["npm", "ci"],
        "prepare_network": ["registry.npmjs.org"],
        "form": {"fields": [{"key": "character", "type": "string"}]},
    }
    assert check_manifest(manifest)["templates"]["folder"] == "echoes"


def test_an_output_may_name_the_files_its_tool_leaves_beside_it() -> None:
    manifest = read_manifest(FIXTURES / "packages/echo")
    manifest["outputs"] = [
        {"description": "the cut", "media_type": "video/mp4", "also": ["episode.zip"]}
    ]
    assert check_manifest(manifest)["outputs"][0]["also"] == ["episode.zip"]
    for bad in (["frames/001.jpg"], [""], "episode.zip"):
        manifest["outputs"][0]["also"] = bad
        with pytest.raises(ManifestError, match="^outputs"):
            check_manifest(manifest)


def test_an_icon_is_an_svg_or_png_file_inside_the_package_and_small(tmp_path: Path) -> None:
    folder = tmp_path / "echo"
    shutil.copytree(FIXTURES / "packages/echo", folder)
    toml = folder / MANIFEST
    plain = toml.read_text()
    assert "icon" not in read_manifest(folder)  # optional
    (folder / "logo.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    (tmp_path / "key.svg").write_text("secret")
    (folder / "out.svg").symlink_to(tmp_path / "key.svg")
    (folder / "big.png").write_bytes(b"\0" * (ICON_BYTES + 1))
    toml.write_text(f'icon = "logo.svg"\n{plain}')
    assert read_manifest(folder)["icon"] == "logo.svg"
    for icon, why in [
        ("missing.svg", "missing.svg is not a file in the package"),
        ("out.svg", "out.svg is not a file in the package"),  # a symlink out of it
        ("../key.svg", "'../key.svg' does not match"),
        ("/etc/key.svg", "'/etc/key.svg' does not match"),
        ("server.py", "'server.py' does not match"),
        ("big.png", "big.png is over 64 KB"),
    ]:
        toml.write_text(f'icon = "{icon}"\n{plain}')
        with pytest.raises(ManifestError, match=f"^icon: {re.escape(why)}"):
            read_manifest(folder)


def test_a_folder_without_a_manifest_is_refused(tmp_path: Path) -> None:
    with pytest.raises(
        ManifestError, match="has no kriflow-connector.toml or swarmify-connector.toml"
    ):
        read_manifest(tmp_path)


def test_a_manifest_named_kriflow_connector_toml_installs_and_runs_and_both_names_are_refused(
    packages: Packages, tmp_path: Path
) -> None:
    folder = tmp_path / "src/echo"
    shutil.copytree(FIXTURES / "packages/echo", folder)
    (folder / MANIFEST).rename(folder / NEW_MANIFEST)
    package = packages.install(str(folder))
    installed = packages.root / "echo/1.0.0"
    assert (installed / NEW_MANIFEST).is_file() and not (installed / MANIFEST).exists()
    assert package.state == "installed" and packages.manifest("echo", "1.0.0")["name"] == "echo"
    shutil.copy(folder / NEW_MANIFEST, folder / MANIFEST)
    with pytest.raises(ManifestError) as both:
        read_manifest(folder)
    assert "kriflow-connector.toml" in str(both.value) and MANIFEST in str(both.value)


@pytest.fixture
def packages(tmp_path: Path) -> Packages:
    return Packages(tmp_path / "data/packages", FIXTURES)


def copy_echo(tmp_path: Path, install: str) -> Path:
    folder = tmp_path / "src/echo"
    shutil.copytree(FIXTURES / "packages/echo", folder)
    toml = folder / MANIFEST
    toml.write_text(
        "\n".join(
            f"install = {install}" if line.startswith("install =") else line
            for line in toml.read_text().splitlines()
        )
    )
    return folder


def test_installing_from_a_repo_folder_copies_it_by_name_and_version_and_runs_its_step(
    packages: Packages,
) -> None:
    package = packages.install("packages/echo")
    folder = packages.root / "echo/1.0.0"
    assert (folder / MANIFEST).is_file() and (folder / "server.py").is_file()
    assert (folder / "installed.txt").read_text() == "ok"  # the step ran in the copy
    assert not (FIXTURES / "packages/echo/installed.txt").exists()
    assert (package.name, package.version, package.label, package.kind) == (
        "echo",
        "1.0.0",
        "Echo",
        "stage",
    )
    assert (package.state, package.source, package.problem) == ("installed", "packages/echo", None)
    assert packages.list() == [package]


def test_a_bun_package_declares_its_runtime_and_installs_from_the_npm_registry() -> None:
    manifest = read_manifest(FIXTURES / "packages/hello_bun")
    assert manifest["runtime"] == "bun"
    assert "install_network: registry.npmjs.org" in permissions(manifest)


@pytest.mark.skipif(not shutil.which("bun"), reason="no bun on PATH")
def test_a_bun_package_installs_from_its_lockfile_in_the_sandbox_sharing_the_cache_if_ours(
    packages: Packages, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`bun install --frozen-lockfile` in the sandbox: a package of this repository is pointed at
    the shared Bun cache, any other at none (its own, in its scratch HOME), and a lockfile that
    no longer matches package.json fails the install."""
    shared = tmp_path / "bun-cache"
    monkeypatch.setattr(packages_module, "_caches", lambda: {"BUN_INSTALL_CACHE_DIR": shared})
    packages.install("packages/hello_bun")
    said = (packages.root / "hello_bun/1.0.0/installed.txt").read_text().splitlines()
    assert said[0].startswith("hello from bun ") and said[1:] == [str(shared)]
    assert (packages.root / "hello_bun/1.0.0/node_modules/greet").exists()
    packages.uninstall("hello_bun", "1.0.0")

    theirs = tmp_path / "src/hello_bun"
    shutil.copytree(FIXTURES / "packages/hello_bun", theirs)
    packages.install(str(theirs))
    said = (packages.root / "hello_bun/1.0.0/installed.txt").read_text().splitlines()
    assert said[0].startswith("hello from bun ") and said[1:] in ([], [""])
    packages.uninstall("hello_bun", "1.0.0")

    stale = json.loads((theirs / "package.json").read_text())
    stale["dependencies"]["other"] = "file:./greet"
    (theirs / "package.json").write_text(json.dumps(stale))
    with pytest.raises(InstallError, match=r"install step `bun install --frozen-lockfile` failed"):
        packages.install(str(theirs))
    assert not (packages.root / "hello_bun").exists()


def test_a_version_installs_once(packages: Packages) -> None:
    packages.install("packages/echo")
    with pytest.raises(InstallError, match="echo 1.0.0 is already installed"):
        packages.install("packages/echo")


def test_a_failed_install_step_leaves_nothing_behind(packages: Packages, tmp_path: Path) -> None:
    source = copy_echo(tmp_path, '["python3", "-c", "import sys; sys.exit(\'no network\')"]')
    with pytest.raises(InstallError, match=r"install step .* failed \(1\): no network"):
        packages.install(str(source))
    assert not (packages.root / "echo").exists()
    assert packages.list() == []


def test_an_install_step_runs_in_the_sandbox_and_its_error_says_what_it_blocked(
    packages: Packages, tmp_path: Path
) -> None:
    """An install step writes only its version folder: reading the data directory's Setup
    values is refused, and the error the Connectors page shows says so."""
    secrets = tmp_path / "data" / "setup.json"
    secrets.parent.mkdir(parents=True, exist_ok=True)
    secrets.write_text('{"other": {"shared": {"api_key": "s3cret"}}}')
    step = json.dumps(
        ["python3", "-c", "import sys; print(open(sys.argv[1]).read())", str(secrets)]
    )
    source, said = str(copy_echo(tmp_path, step)), ""
    for _ in range(3):  # macOS's log may drop Seatbelt's report under load; never the refusal
        with pytest.raises(InstallError) as failed:
            packages.install(source)
        said = str(failed.value)
        assert "s3cret" not in said
        if "The sandbox blocked: " in said:
            break
    assert f"The sandbox blocked: read {secrets.resolve()}" in said


def test_an_install_step_that_cannot_start_leaves_nothing_behind(
    packages: Packages, tmp_path: Path
) -> None:
    source = copy_echo(tmp_path, '["no-such-tool-anywhere"]')
    # it starts in the sandbox, where the shell finds no such command
    with pytest.raises(InstallError, match=r"failed \(127\): .*no-such-tool-anywhere"):
        packages.install(str(source))
    assert not (packages.root / "echo").exists()


def test_an_invalid_manifest_installs_nothing(packages: Packages, tmp_path: Path) -> None:
    source = tmp_path / "src/bad"
    source.mkdir(parents=True)
    shutil.copy(FIXTURES / "manifests/bad_kind.toml", source / MANIFEST)
    with pytest.raises(ManifestError, match="^kind: "):
        packages.install(str(source))
    assert not packages.root.exists()


def test_a_local_path_installs_and_a_half_install_is_neither_listed_nor_in_the_way(
    packages: Packages, tmp_path: Path
) -> None:
    leftover = packages.root / "echo/1.0.0"
    leftover.mkdir(parents=True)  # a crash mid-install: no record
    assert packages.list() == []
    source = copy_echo(tmp_path, '["python3", "-c", "pass"]')
    assert packages.install(str(source)).source == str(source)
    assert [p.version for p in packages.list()] == ["1.0.0"]


def test_a_source_outside_the_repo_or_missing_is_refused(packages: Packages) -> None:
    with pytest.raises(InstallError, match="outside this repository"):
        packages.install("../..")
    with pytest.raises(InstallError, match="no package folder"):
        packages.install("packages/nothing")


def test_package_sources_limit_local_paths_to_the_listed_folders(
    packages: Packages, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = copy_echo(tmp_path, '["python3", "-c", "pass"]')
    allowed = tmp_path / "sources"
    monkeypatch.setenv("KRIFLOW_PACKAGE_SOURCES", f"{tmp_path / 'other'}:{allowed}")
    with pytest.raises(InstallError, match="not in KRIFLOW_PACKAGE_SOURCES"):
        packages.review(str(source))
    with pytest.raises(InstallError, match="not in KRIFLOW_PACKAGE_SOURCES"):
        packages.install(str(source), ref="main")
    # this repository's own folders and a package Kriflow writes still install
    assert packages.install("packages/echo").version == "1.0.0"
    assert packages.install_local({**read_manifest(source), "name": "drafted"}).version == "0.0.1"
    allowed.mkdir()
    shutil.move(source, allowed / "echo")
    monkeypatch.setenv("KRIFLOW_PACKAGE_SOURCES", f"{allowed}/")
    with pytest.raises(InstallError, match="already installed"):  # past the source check
        packages.review(str(allowed / "echo"))


def test_an_installed_package_whose_manifest_went_bad_lists_as_invalid(
    packages: Packages,
) -> None:
    packages.install("packages/echo")
    toml = packages.root / "echo/1.0.0" / MANIFEST
    toml.write_text(toml.read_text().replace('kind = "stage"', 'kind = "robot"'))
    [package] = packages.list()
    assert package.state == "invalid"
    assert package.problem is not None and package.problem.startswith("kind: ")
    assert (packages.root / "echo/1.0.0" / RECORD).is_file()
