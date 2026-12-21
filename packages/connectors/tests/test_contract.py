"""The Package Contract (issue 582): a Manifest's `contract` is checked against the range this
core runs before anything else of it, at review, install, the installed list, enable and a
stage; the curated index says which entries this core can run."""

import re
import shutil
from pathlib import Path

import pytest

import kriflow_connectors.packages as module
from kriflow_connectors import (
    ConnectorError,
    Connectors,
    InstallError,
    ManifestError,
    Packages,
    cache,
    read_manifest,
)
from kriflow_connectors.index import read_index
from kriflow_connectors.packages import MANIFEST, check_manifest

FIXTURES = Path(__file__).parent / "fixtures"
NEWER = (
    "echo 1.0.0 needs package contract 6, and this Kriflow runs contracts 1 to 5."
    " Update Kriflow first, or install an older echo."
)


def echo(tmp_path: Path, head: str) -> Path:
    """The echo fixture with `head` above its Manifest; its install step marks that it ran."""
    folder = tmp_path / "src/echo"
    shutil.copytree(FIXTURES / "packages/echo", folder)
    (folder / MANIFEST).write_text(f"{head}\n{(folder / MANIFEST).read_text()}")
    return folder


def test_a_manifest_without_a_contract_reads_as_1_and_one_inside_the_range_passes(
    tmp_path: Path,
) -> None:
    assert "contract" not in read_manifest(FIXTURES / "packages/echo")
    assert read_manifest(echo(tmp_path, "contract = 1"))["contract"] == 1


def test_a_newer_contract_is_refused_for_its_contract_before_its_unknown_field(
    tmp_path: Path,
) -> None:
    folder = echo(tmp_path, 'contract = 6\nfield_of_contract_6 = "yes"')
    with pytest.raises(ManifestError) as refused:
        read_manifest(folder)
    assert str(refused.value) == NEWER


def test_the_messages_name_the_range_and_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "OLDEST_CONTRACT", 2)
    monkeypatch.setattr(module, "NEWEST_CONTRACT", 3)
    with pytest.raises(ManifestError) as older:
        read_manifest(FIXTURES / "packages/echo")  # no contract: 1
    assert str(older.value) == (
        "echo 1.0.0 was written for package contract 1, and this Kriflow runs contracts 2 to 3."
        " Install a newer echo."
    )
    with pytest.raises(ManifestError) as newer:
        read_manifest(echo(tmp_path, "contract = 4"))
    assert str(newer.value).startswith("echo 1.0.0 needs package contract 4, and this Kriflow")
    assert "runs contracts 2 to 3. Update Kriflow first, or install an older echo." in str(
        newer.value
    )


@pytest.mark.parametrize("value", ["0", '"2"', "1.5", "true"])
def test_a_contract_that_is_not_a_whole_number_from_1_is_a_schema_error(
    tmp_path: Path, value: str
) -> None:
    with pytest.raises(ManifestError, match="^contract: "):
        read_manifest(echo(tmp_path, f"contract = {value}"))


def test_review_and_install_refuse_a_newer_contract_before_any_step_runs(tmp_path: Path) -> None:
    packages = Packages(tmp_path / "data/packages", FIXTURES)
    folder = echo(tmp_path, "contract = 6")
    with pytest.raises(ManifestError, match="needs package contract 6"):
        packages.review(str(folder))
    with pytest.raises(ManifestError, match="needs package contract 6"):
        packages.install(str(folder))
    assert not (folder / "installed.txt").exists() and not packages.root.exists()


def test_an_installed_version_outside_the_range_lists_invalid_and_does_not_enable(
    connectors: Connectors,
) -> None:
    packages = Packages(connectors.packages.root, FIXTURES)
    packages.install("packages/echo")
    connectors.enable("w1", "echo", "1.0.0")
    toml = packages.root / "echo/1.0.0" / MANIFEST
    toml.write_text(f"contract = 6\n{toml.read_text()}")
    [listed] = packages.list()
    assert (listed.state, listed.problem) == ("invalid", NEWER)
    with pytest.raises(ValueError, match="^echo 1.0.0 needs package contract 6"):
        connectors.enable("w2", "echo", "1.0.0")
    with pytest.raises(ConnectorError) as stage:
        connectors.run_stage("w1", "r1", "s1", {"calls": "echo", "params": {}})
    assert str(stage.value) == NEWER
    with pytest.raises(InstallError):
        packages.manifest("echo", "9.9.9")


def test_a_local_package_carries_the_newest_contract_and_is_reused(tmp_path: Path) -> None:
    packages = Packages(tmp_path / "data/packages", FIXTURES)
    drafted = {**read_manifest(echo(tmp_path, "")), "name": "drafted"}
    del drafted["install"]
    first = packages.install_local(drafted)
    assert packages.manifest("drafted", first.version)["contract"] == 5
    assert packages.install_local(drafted) == first
    # one a Kriflow with an older newest contract wrote is reused, not drafted again
    toml = packages.root / "drafted" / first.version / MANIFEST
    toml.write_text(toml.read_text().replace("contract = 5", "contract = 4"))
    assert packages.install_local(drafted) == first


def test_the_index_reads_an_entry_contract_absent_as_1(tmp_path: Path) -> None:
    file = tmp_path / "index.toml"
    entry = """
[[packages]]
name = "echo"
description = "Says it back."
git = "https://example.org/echo.git"
ref = "echo-v2.0.0"
permissions = []
"""
    file.write_text(entry + entry.replace("[[packages]]", "[[packages]]\ncontract = 2"))
    assert [e["contract"] for e in read_index(str(file))] == [1, 2]


# Package contract 5 (#695): [cache], effect, paid, preflight


def contract5(**extra: object) -> dict[str, object]:
    manifest = read_manifest(FIXTURES / "packages/echo")
    return {**manifest, "contract": 5, **extra}


def test_a_manifest_below_contract_5_reads_as_never_and_is_refused_the_new_fields() -> None:
    old = read_manifest(FIXTURES / "packages/echo")
    assert cache.policy(old, "echo") == "never"
    assert cache.key_identity(old) == cache.session_identity(old) == "1.0.0"
    assert not cache.effect(old, "echo") and not cache.paid(old, "echo")
    assert cache.reads(old) == cache.settings(old) == [] and cache.preflight(old) is None
    for field in ({"cache": {"echo": "pure"}}, {"preflight": "echo_health"}):
        with pytest.raises(ManifestError, match="^(cache|preflight): is package contract 5"):
            check_manifest({**old, "contract": 4, **field})
    # forced in, a lower contract still reads as never
    assert cache.policy({**old, "cache": {"echo": "pure"}}, "echo") == "never"


def test_contract_5_declares_each_tool_pure_or_never_and_the_rest_of_cache() -> None:
    manifest = check_manifest(
        contract5(
            preflight="echo_health",
            cache={
                "echo": "pure",
                "echo_types": "never",
                "reads": ["soundlib", "eleven_voices"],
                "settings": ["endpoint", "voice"],
                "epoch": "0.9.0",
                "session_epoch": "0.8.0",
                "effect": ["echo_post"],
                "paid": ["echo"],
            },
        )
    )
    assert cache.policy(manifest, "echo") == "pure"
    assert cache.policy(manifest, "echo_types") == cache.policy(manifest, "other") == "never"
    assert cache.key_identity(manifest) == "0.9.0" and cache.session_identity(manifest) == "0.8.0"
    assert cache.effect(manifest, "echo_post") and not cache.effect(manifest, "echo")
    assert cache.paid(manifest, "echo") and not cache.paid(manifest, "echo_post")
    assert cache.reads(manifest) == ["soundlib", "eleven_voices"]
    assert cache.settings(manifest) == ["endpoint", "voice"]
    assert cache.preflight(manifest) == "echo_health"
    # no session_epoch: the session keys as the rest of the package does
    del manifest["cache"]["session_epoch"]
    assert cache.session_identity(manifest) == "0.9.0"
    assert cache.key_identity(contract5()) == "1.0.0"


@pytest.mark.parametrize(
    ("table", "field"),
    [
        ({"echo": "always"}, "cache.echo"),
        ({"epoch": "next"}, "cache.epoch"),
        ({"reads": ["../etc"]}, "cache.reads"),
        ({"settings": ["nope"]}, "cache.settings"),
        ({"settings": ["api_key"]}, "cache.settings"),  # a secret never joins a key
        ({"settings": ["account"]}, "cache.settings"),  # nor a sign-in
        ({"effect": ["echo"], "echo": "pure"}, "cache.effect"),  # an effect is never reused
    ],
)
def test_a_bad_cache_table_is_refused_naming_its_field(
    table: dict[str, object], field: str
) -> None:
    with pytest.raises(ManifestError, match=f"^{re.escape(field)}"):
        check_manifest(contract5(cache=table))


def test_the_test_kit_names_what_a_pure_tool_wrote_outside_its_stage_folder(
    tmp_path: Path,
) -> None:
    world = tmp_path / "worlds/w1"
    artifacts = world / "runs/r1/s1/artifacts"
    (world / "assets/voices").mkdir(parents=True)
    (world / "assets/voices/a.json").write_text("{}")
    (world / "runs/r1/s0").mkdir(parents=True)
    artifacts.mkdir(parents=True)

    def clean() -> None:
        for name in ("cut.mp4", "cut.mp4.md", "cut.zip", "takes/l1.mp3"):
            (artifacts / name).parent.mkdir(exist_ok=True)
            (artifacts / name).write_text(name)

    assert cache.pure_writes(world, artifacts / "cut.mp4", clean) == []

    def dirty() -> None:
        (artifacts / "cut.mp4").write_text("again")
        (world / "runs/r1/s0/stray.txt").write_text("another stage's folder")
        (world / "assets/voices/a.json").write_text('{"new": 1}')
        (world / "assets/voices/b.json").write_text("{}")

    assert cache.pure_writes(world, artifacts / "cut.mp4", dirty) == [
        "assets/voices/a.json",
        "assets/voices/b.json",
        "runs/r1/s0/stray.txt",
    ]
