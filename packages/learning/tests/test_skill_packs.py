"""Skill Packs at the skill files seam, against a made-up pack in a temp git repo: install at a
tag, versions side by side, a World's pin, precedence over the World's own and shared skills,
set-aside and restore, the refused write and the Retro's upstream suggestion."""

import json
import os
from pathlib import Path

import pytest
from test_learning import SHARED, WORLD, FakeAsk, run_event, sent_back, write_shared

from kriflow_kernel import SESSION_FILL
from kriflow_learning import Learning, PackError, PackSkill, SkillPacks
from kriflow_learning.fake import (
    CUTS,
    HOOKS,
    MARKETPLACE,
    PACING,
    git,
    marketplace,
    pack_repo,
    put,
    release,
)

OWN = "---\nname: hooks\ndescription: The World's old copy.\n---\n\nAn old hook rule.\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return pack_repo(tmp_path / "src" / "craft")


def loaded(learning: Learning) -> list[tuple[str, str, str | None]]:
    return [(s.name, s.source, s.pack) for s in learning.skills(WORLD)]


def test_install_keeps_the_release_tree_and_versions_sit_side_by_side(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    packs = learning.packs
    assert packs.installed() == []  # no folder yet is not an error
    first = packs.install(str(repo), "v1")
    assert (first.name, first.version, first.skills) == ("craft", "v1", ["hooks", "pacing"])
    second = packs.install(str(repo), "v2")
    assert second.skills == ["cuts", "hooks"]
    assert [(p.name, p.version) for p in packs.installed()] == [("craft", "v1"), ("craft", "v2")]
    v1, v2 = tmp_path / "skill-packs/craft/v1", tmp_path / "skill-packs/craft/v2"
    kept = sorted(str(p.relative_to(v1)) for p in v1.rglob("*") if p.is_file())
    assert kept == [
        ".claude-plugin/marketplace.json",
        "CONVENTIONS.md",
        "requests.json",
        "scripts/check.py",
        "shorts/skills/hooks/SKILL.md",
        "shorts/skills/hooks/references/rules.md",
        "shorts/skills/pacing/SKILL.md",
    ]  # the whole tree as released, and no .git
    assert (v1 / "shorts/skills/hooks/SKILL.md").read_text() == HOOKS
    assert (v2 / "edit/skills/cuts/SKILL.md").read_text() == CUTS
    assert not (v2 / "shorts/skills/pacing").exists()

    with pytest.raises(PackError, match="already installed"):
        packs.install(str(repo), "v1")
    with pytest.raises(PackError, match="no tag next"):  # a branch is not a release
        packs.install(str(repo), "next")
    with pytest.raises(PackError, match="no tag v9"):
        packs.install(str(repo), "v9")
    with pytest.raises(PackError, match="not a tag"):
        packs.install(str(repo), "--upload-pack=evil")
    with pytest.raises(PackError, match="not a pack name"):
        packs.install(str(repo), "v1", name="../up")
    with pytest.raises(PackError, match="https"):
        packs.install("ssh://git@example.org/craft.git", "v1")
    with pytest.raises(PackError, match="credentials"):
        packs.install("https://user:secret@example.org/craft.git", "v1")
    assert sorted(p.name for p in (tmp_path / "skill-packs").iterdir()) == ["craft"]  # no scraps
    assert packs.install(str(repo), "v1", name="other").name == "other"


def test_two_skills_with_one_name_or_a_link_out_of_the_pack_refuse_the_install(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    put(repo, {"edit/skills/hooks/SKILL.md": HOOKS})
    release(repo, "v3")
    with pytest.raises(PackError, match=r"two skills named hooks.*edit/skills/hooks"):
        learning.packs.install(str(repo), "v3")
    git(repo, "rm", "--quiet", "-r", "edit/skills/hooks")
    (tmp_path / "secret.md").write_text("keys")
    os.symlink("../../../secret.md", repo / "shorts/leak.md")  # resolves outside the install
    release(repo, "v4")
    with pytest.raises(PackError, match=r"shorts/leak.md.*out of the pack"):
        learning.packs.install(str(repo), "v4")
    (repo / "shorts/leak.md").unlink()
    os.symlink("/etc/hosts", repo / "shorts/abs.md")
    release(repo, "v5")
    with pytest.raises(PackError, match="out of the pack"):
        learning.packs.install(str(repo), "v5")
    (repo / "shorts/abs.md").unlink()
    os.symlink("loop2", repo / "loop1")  # links that lead only to each other
    os.symlink("loop1", repo / "loop2")
    release(repo, "v5.1")
    with pytest.raises(PackError, match=r"loop\d is a link out of the pack"):
        learning.packs.install(str(repo), "v5.1")
    assert not (tmp_path / "skill-packs/craft").exists()
    (repo / "loop1").unlink()
    (repo / "loop2").unlink()
    os.symlink("../CONVENTIONS.md", repo / "shorts/CONVENTIONS.md")  # a link inside is kept
    release(repo, "v6")
    learning.packs.install(str(repo), "v6")
    assert (tmp_path / "skill-packs/craft/v6/shorts/CONVENTIONS.md").read_text().startswith("Shots")
    assert [p.version for p in learning.packs.installed()] == ["v6"]
    # A link into a sibling version is a link out, whatever folder the install passes through on
    # its way: it is checked under the name it will live under, so it resolves as it will there.
    for tag, sibling in (("v7", "tree"), ("v8", "v6")):
        (repo / "peek").unlink(missing_ok=True)
        os.symlink(f"../{sibling}/CONVENTIONS.md", repo / "peek")
        release(repo, tag)
        with pytest.raises(PackError, match="peek is a link out of the pack"):
            learning.packs.install(str(repo), tag)
    assert [p.version for p in learning.packs.installed()] == ["v6"]


def test_a_submodule_comes_with_the_pack_and_a_link_to_nothing_refuses_the_install(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    lent = tmp_path / "src" / "lent"  # a second repo, borrowed by the pack as a submodule
    lent.mkdir()
    git(lent, "init", "--quiet", "-b", "main")
    put(lent, {"notes/timing.md": "Cut on the action.\n"})
    release(lent, "v1")
    local = ("-c", "protocol.file.allow=always")
    git(repo, *local, "submodule", "--quiet", "add", "../lent", "vendor/lent")
    refs = repo / "shorts/skills/hooks/references"
    os.symlink("../../../../vendor/lent/notes/timing.md", refs / "timing.md")
    release(repo, "v3")
    learning.packs.install(str(repo), "v3")
    v3 = tmp_path / "skill-packs/craft/v3"
    link = v3 / "shorts/skills/hooks/references/timing.md"
    assert link.is_symlink() and link.read_text() == "Cut on the action.\n"
    assert not list(v3.rglob(".git"))

    os.symlink("../../../../vendor/lent/notes/gone.md", refs / "gone.md")
    release(repo, "v4")
    with pytest.raises(PackError, match=r"references/gone.md is a link to nothing"):
        learning.packs.install(str(repo), "v4")
    (refs / "gone.md").unlink()
    for tag, url in (("v5", "ssh://git@example.org/lent.git"), ("v6", f"file://{lent}")):
        git(repo, "config", "--file", ".gitmodules", "submodule.vendor/lent.url", url)
        release(repo, tag)
        with pytest.raises(PackError, match="submodule's URL is https"):
            learning.packs.install(str(repo), tag)
    assert [p.name for p in (tmp_path / "skill-packs/craft").iterdir() if p.is_dir()] == ["v3"]
    assert not list((tmp_path / "skill-packs").glob(".incoming-*"))  # no scraps


def test_a_packs_skills_are_its_plugins_own_and_never_a_vendored_or_hidden_one(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    """Issue 638: the skills Claude Code's plugin loader would list, `<plugin>/skills/<name>/
    SKILL.md` for each plugin the marketplace manifest names, and nothing else: not a vendored
    submodule's skills, not a hidden folder's, not a folder no plugin is."""
    lent = tmp_path / "src" / "lent"  # someone else's repo of skills, vendored as a submodule
    lent.mkdir()
    git(lent, "init", "--quiet", "-b", "main")
    put(lent, {"skills/review/SKILL.md": CUTS, ".claude/skills/hygiene/SKILL.md": CUTS})
    release(lent, "v1")
    local = ("-c", "protocol.file.allow=always")
    git(repo, *local, "submodule", "--quiet", "add", "../lent", "shorts/vendor/lent")
    put(
        repo,
        {
            "shorts/.claude/skills/hidden/SKILL.md": CUTS,
            "shorts/skills/.draft/SKILL.md": CUTS,
            "shorts/references/skills/deep/SKILL.md": CUTS,
            "loose/skills/stray/SKILL.md": CUTS,  # a folder no plugin is
            "skills/top/SKILL.md": CUTS,  # the root is no plugin here either
        },
    )
    release(repo, "v3")
    pack = learning.packs.install(str(repo), "v3")
    assert pack.skills == ["cuts", "hooks"]
    v3 = tmp_path / "skill-packs/craft/v3"
    assert (v3 / "shorts/vendor/lent/skills/review/SKILL.md").is_file()  # installed, not a skill
    learning.pin_pack(WORLD, "craft", "v3")
    assert [n for n, _, p in loaded(learning) if p] == ["cuts", "hooks"]

    # A plugin at the root (`./`) lists the root's skills folder, and no other.
    put(repo, {MARKETPLACE: marketplace("shorts").replace("./shorts", "./")})
    release(repo, "v4")
    assert learning.packs.install(str(repo), "v4").skills == ["top"]
    # A source outside the tree, or one that is not a path in it, lists nothing.
    listed = '{"plugins": [{"name": "far", "source": "../elsewhere"}, {"name": "gh", "source":'
    put(repo, {MARKETPLACE: listed + ' {"source": "github", "repo": "a/b"}}]}'})
    release(repo, "v5")
    assert learning.packs.install(str(repo), "v5").skills == []
    put(repo, {MARKETPLACE: "{not json"})
    release(repo, "v6")
    with pytest.raises(PackError, match="marketplace.json"):
        learning.packs.install(str(repo), "v6")
    # A plugin listed twice, however spelled, is one plugin: its skills once, so it installs.
    put(
        repo,
        {MARKETPLACE: marketplace("shorts", "shorts").replace('"./shorts"}]', '"./shorts/"}]')},
    )
    release(repo, "v7")
    assert learning.packs.install(str(repo), "v7").skills == ["hooks"]


def test_an_install_whose_manifest_broke_lists_no_skills_and_never_breaks_a_world(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    """Install refuses a manifest that does not parse; one an install made before the manifest
    was read (or edited since) lists no skills, so listing packs and a World's stages go on."""
    pack = learning.packs.install(str(repo), "v1")
    learning.pin_pack(WORLD, "craft", "v1")
    (tmp_path / "skill-packs/craft/v1" / MARKETPLACE).write_text("{not json")
    assert (learning.packs.get("craft", "v1") or pack).skills == [] and pack.skills
    assert [p.skills for p in learning.packs.installed()] == [[]]
    assert not [n for n, _, p in loaded(learning) if p]


def test_a_pack_with_no_marketplace_manifest_has_its_top_level_skills_only(
    learning: Learning, tmp_path: Path
) -> None:
    """A pack that is no plugin marketplace keeps the plain layout: `skills/<name>/SKILL.md` at
    its root, no deeper, nothing hidden."""
    repo = tmp_path / "src" / "plain"
    repo.mkdir(parents=True)
    git(repo, "init", "--quiet", "-b", "main")
    put(
        repo,
        {
            "skills/hooks/SKILL.md": HOOKS,
            "skills/.hidden/SKILL.md": CUTS,
            "plugin/skills/cuts/SKILL.md": CUTS,
            "vendor/x/skills/pacing/SKILL.md": PACING,
        },
    )
    release(repo, "v1")
    assert learning.packs.install(str(repo), "v1").skills == ["hooks"]


def test_a_pack_with_no_manifest_whose_skills_sit_in_a_plugin_folder_says_why_it_lists_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An install made before the manifest was read (`shorts/skills/...`, no marketplace.json)
    lists no skills now: the log says so, so a World's lost skills are never silent."""
    from kriflow_learning.packs import find_skills

    put(tmp_path, {"shorts/skills/cuts/SKILL.md": CUTS})
    assert find_skills(tmp_path) == {}
    assert ".claude-plugin/marketplace.json" in caplog.text
    caplog.clear()
    put(tmp_path, {"skills/hooks/SKILL.md": HOOKS})
    assert list(find_skills(tmp_path)) == ["hooks"]
    assert not caplog.text


def test_a_private_repo_token_reaches_git_by_its_environment_only(tmp_path: Path) -> None:
    from kriflow_learning.packs import git_env

    env = git_env("https://github.com/acme/craft.git", "s3cret")
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    assert "s3cret" not in " ".join(env.values())  # encoded, and only for that host
    assert "GIT_CONFIG_COUNT" not in git_env("https://github.com/acme/craft.git", None)
    assert "GIT_CONFIG_COUNT" not in git_env(str(tmp_path), "s3cret")  # a local path needs none
    assert env["GIT_ALLOW_PROTOCOL"] == "https"  # no local path, a submodule's either
    assert git_env(str(tmp_path), None)["GIT_ALLOW_PROTOCOL"] == "https:file"


def test_a_world_pins_one_installed_version_and_a_new_world_has_none(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    write_shared(tmp_path, "cite", SHARED)
    learning.packs.install(str(repo), "v1")
    learning.packs.install(str(repo), "v2")
    assert learning.pins.get(WORLD) == {} and loaded(learning) == [("cite", "shared", None)]
    with pytest.raises(ValueError, match=r"craft v3 is not installed.*v1, v2"):
        learning.pin_pack(WORLD, "craft", "v3")
    with pytest.raises(ValueError, match="nope v1 is not installed"):
        learning.pin_pack(WORLD, "nope", "v1")
    assert learning.pins.get(WORLD) == {}

    learning.pin_pack(WORLD, "craft", "v1")
    assert learning.pins.get(WORLD) == {"craft": "v1"}
    assert loaded(learning) == [
        ("cite", "shared", None),
        ("hooks", "pack", "craft@v1"),
        ("pacing", "pack", "craft@v1"),
    ]
    hooks = tmp_path / "worlds" / WORLD / "skills" / "hooks"
    assert hooks.is_symlink()
    assert hooks.resolve() == (tmp_path / "skill-packs/craft/v1/shorts/skills/hooks").resolve()
    assert (hooks / "references/rules.md").read_text() == "Three seconds.\n"  # the tree is whole
    assert (hooks / "../../../CONVENTIONS.md").resolve().is_file()

    learning.pin_pack(WORLD, "craft", "v2")  # an upgrade is a change of the pin
    assert loaded(learning) == [
        ("cite", "shared", None),
        ("cuts", "pack", "craft@v2"),
        ("hooks", "pack", "craft@v2"),
    ]
    assert "Start with" in next(s for s in learning.skills(WORLD) if s.name == "hooks").content

    with pytest.raises(KeyError):
        learning.unpin_pack(WORLD, "nope")
    learning.unpin_pack(WORLD, "craft")
    assert learning.pins.get(WORLD) == {} and loaded(learning) == [("cite", "shared", None)]


def test_a_pack_skill_wins_over_the_worlds_own_which_is_set_aside_and_restored_on_unpin(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    write_shared(tmp_path, "pacing", PACING.replace("Cut every", "A shared rule on"))
    write_shared(tmp_path, "cite", SHARED)
    learning.write_skill(WORLD, "hooks", OWN, run_id="run_0")
    assert loaded(learning) == [
        ("cite", "shared", None),
        ("hooks", "world", None),
        ("pacing", "shared", None),
    ]
    learning.packs.install(str(repo), "v1")
    learning.packs.install(str(repo), "v2")

    learning.pin_pack(WORLD, "craft", "v1")
    assert loaded(learning) == [
        ("cite", "shared", None),  # the shared folder keeps working
        ("hooks", "pack", "craft@v1"),  # over the World's own
        ("pacing", "pack", "craft@v1"),  # over the shared one
    ]
    aside = tmp_path / "worlds" / WORLD / "archived-skills" / "hooks" / "SKILL.md"
    assert aside.read_text() == OWN  # kept, not loaded
    listed = [s for s in learning.skills(WORLD, archived=True) if s.set_aside_by]
    assert [(s.name, s.source, s.set_aside_by, s.version) for s in listed] == [
        ("hooks", "world", "craft@v1", 1)
    ]
    assert not [s for s in learning.skills(WORLD) if s.set_aside_by]  # the loaded list hides it

    # A hand-made folder of a pack skill's name is set aside at the next sync too.
    hand = tmp_path / "worlds" / WORLD / "skills" / "pacing"
    hand.unlink()
    hand.mkdir()
    (hand / "SKILL.md").write_text(PACING.replace("Cut every", "By hand, cut every"))
    assert ("pacing", "pack", "craft@v1") in loaded(learning)

    learning.pin_pack(WORLD, "craft", "v2")  # v2 has no pacing: the World's own comes back
    assert loaded(learning) == [
        ("cite", "shared", None),
        ("cuts", "pack", "craft@v2"),
        ("hooks", "pack", "craft@v2"),
        ("pacing", "world", None),
    ]
    learning.unpin_pack(WORLD, "craft")
    assert loaded(learning) == [
        ("cite", "shared", None),
        ("hooks", "world", None),
        ("pacing", "world", None),
    ]
    assert (tmp_path / "worlds" / WORLD / "skills/hooks/SKILL.md").read_text() == OWN
    assert not aside.exists() and not learning.skills(WORLD, archived=True)[0].set_aside_by


def test_an_archived_skill_stays_archived_through_a_pin_and_an_unpin(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    learning.write_skill(WORLD, "hooks", OWN)
    learning.archive_skill(WORLD, "hooks")
    learning.packs.install(str(repo), "v1")
    learning.pin_pack(WORLD, "craft", "v1")
    assert loaded(learning) == [("pacing", "pack", "craft@v1")]  # archived: no stage loads it
    learning.archive_skill(WORLD, "pacing")  # a pack skill can be kept out of a World
    assert loaded(learning) == []
    learning.restore_skill(WORLD, "pacing")
    learning.restore_skill(WORLD, "hooks")  # restored while pinned: the pack's, the own set aside
    assert loaded(learning) == [("hooks", "pack", "craft@v1"), ("pacing", "pack", "craft@v1")]
    learning.archive_skill(WORLD, "hooks")
    learning.unpin_pack(WORLD, "craft")
    assert loaded(learning) == []  # still archived, not restored by the unpin
    learning.restore_skill(WORLD, "hooks")
    assert loaded(learning) == [("hooks", "world", None)]


def test_two_pinned_packs_may_not_share_a_skill_name(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    learning.packs.install(str(repo), "v1")
    learning.packs.install(str(repo), "v2", name="other")
    learning.pin_pack(WORLD, "craft", "v1")
    with pytest.raises(ValueError, match=r"hooks.*craft"):
        learning.pin_pack(WORLD, "other", "v2")
    assert learning.pins.get(WORLD) == {"craft": "v1"}


def test_writing_or_retiring_a_world_version_of_a_pack_skill_is_refused(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    learning.packs.install(str(repo), "v1")
    learning.pin_pack(WORLD, "craft", "v1")
    with pytest.raises(PackSkill, match="hooks is a skill of the Skill Pack craft@v1"):
        learning.write_skill(WORLD, "hooks", OWN)
    with pytest.raises(PackSkill):
        learning.files.write(WORLD, "hooks", OWN)  # at the skill-writing module itself
    with pytest.raises(PackSkill):
        learning.retire_skill(WORLD, "hooks")
    learning.archive_skill(WORLD, "pacing")
    with pytest.raises(PackSkill):  # archived in this World, still the pack's
        learning.write_skill(WORLD, "pacing", PACING)
    assert learning.versions(WORLD, "hooks") == [] and learning.versions(WORLD, "pacing") == []
    link = tmp_path / "worlds" / WORLD / "skills" / "hooks"
    assert link.is_symlink() and (link / "SKILL.md").read_text() == HOOKS
    assert (tmp_path / "skill-packs/craft/v1/shorts/skills/hooks/references/rules.md").is_file()
    learning.write_skill(WORLD, "cite", SHARED)  # the World's own skills are written as before
    assert ("cite", "world", None) in loaded(learning)


def test_a_retro_proposal_against_a_pack_skill_becomes_an_upstream_suggestion(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    learning.packs.install(str(repo), "v1")
    learning.pin_pack(WORLD, "craft", "v1")
    learning.write_skill(WORLD, "cite", SHARED)
    events = [run_event("run_1", [sent_back("Hook sooner.")])]
    change = {
        "skill": {
            "action": "new",
            "name": "hooks",
            "content": HOOKS.replace("Read", "Hook in one second. Read"),
            "summary": "Hook in one second",
            "evidence": ["review: sent back with the note: Hook sooner."],
        }
    }
    made = learning.retro(WORLD, "run_1", "stage_r", "wf_1", None, events, FakeAsk(change))
    assert made is not None and made.pack == "craft@v1" and made.status == "pending"
    assert made.skill is not None and made.skill.evidence == change["skill"]["evidence"]
    assert learning.proposals(WORLD) == [made]  # stored with its evidence
    text = (tmp_path / "worlds" / WORLD / made.path).read_text()
    assert 'pack: "craft@v1"' in text and "Upstream suggestion for Skill Pack craft@v1" in text
    assert "- review: sent back with the note: Hook sooner." in text

    before = sorted(p for p in (tmp_path / "worlds" / WORLD / "skills").rglob("*"))
    decided = learning.decide(made.id, approve=True, content="edited", note="Sent upstream.")
    assert decided.status == "approved" and decided.pack == "craft@v1"
    assert sorted(p for p in (tmp_path / "worlds" / WORLD / "skills").rglob("*")) == before
    assert learning.versions(WORLD, "hooks") == []  # no World version, no World file
    assert (tmp_path / "skill-packs/craft/v1/shorts/skills/hooks/SKILL.md").read_text() == HOOKS

    # A Retro still changes a World's own skill as today.
    own = {"skill": {**change["skill"], "name": "cite", "content": SHARED.replace("Name", "Quote")}}
    made = learning.retro(WORLD, "run_2", "stage_r", "wf_1", None, events, FakeAsk(own))
    assert made is not None and made.pack is None
    learning.decide(made.id, approve=True)
    assert "Quote" in (tmp_path / "worlds" / WORLD / "skills/cite/SKILL.md").read_text()
    assert [v.number for v in learning.versions(WORLD, "cite")] == [1, 2]


def test_a_pin_whose_install_is_gone_loads_nothing_and_breaks_nothing(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    import shutil

    write_shared(tmp_path, "cite", SHARED)
    learning.packs.install(str(repo), "v1")
    learning.pin_pack(WORLD, "craft", "v1")
    learning.write_skill(WORLD, "cite", SHARED.replace("Name", "Quote"))
    learning.archive_skill(WORLD, "cite")
    shutil.rmtree(tmp_path / "skill-packs")
    assert loaded(learning) == []
    assert SkillPacks(tmp_path).installed() == []
    assert [s.name for s in learning.skills(WORLD, archived=True)] == ["cite"]  # stays archived


def test_a_set_aside_skill_loads_again_when_the_install_vanishes_and_is_never_lost(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    import shutil

    world = tmp_path / "worlds" / WORLD
    learning.write_skill(WORLD, "hooks", OWN)
    learning.packs.install(str(repo), "v1")
    learning.pin_pack(WORLD, "craft", "v1")
    assert (world / "archived-skills/hooks/SKILL.md").read_text() == OWN
    shutil.rmtree(tmp_path / "skill-packs/craft/v1")  # by hand, behind Kriflow's back
    assert loaded(learning) == [("hooks", "world", None)]  # no pack skill of its name: it loads
    assert (world / "skills/hooks/SKILL.md").read_text() == OWN
    assert not (world / "archived-skills/hooks").exists()
    learning.write_skill(WORLD, "hooks", OWN + "More.\n")  # and is the World's to write again
    learning.unpin_pack(WORLD, "craft")
    assert loaded(learning) == [("hooks", "world", None)]
    assert [s.name for s in learning.skills(WORLD, archived=True)] == ["hooks"]  # one copy


def test_a_second_folder_of_a_set_aside_name_never_replaces_the_copy_kept(
    learning: Learning, tmp_path: Path, repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world = tmp_path / "worlds" / WORLD
    learning.write_skill(WORLD, "hooks", OWN)
    learning.packs.install(str(repo), "v1")
    learning.pin_pack(WORLD, "craft", "v1")
    for text in ("first by hand", "second by hand"):
        (world / "skills/hooks").unlink()
        (world / "skills/hooks").mkdir()
        (world / "skills/hooks/SKILL.md").write_text(text)
        assert ("hooks", "pack", "craft@v1") in loaded(learning)
    kept = world / "archived-skills"
    assert (kept / "hooks/SKILL.md").read_text() == OWN  # the original, untouched
    assert (kept / "hooks.1/SKILL.md").read_text() == "first by hand"
    assert (kept / "hooks.2/SKILL.md").read_text() == "second by hand"
    assert [r.getMessage().rsplit("/", 1)[1] for r in caplog.records] == ["hooks.1", "hooks.2"]
    assert learning.spare_skills(WORLD) == ["hooks.1", "hooks.2"]  # listed, not only logged
    learning.unpin_pack(WORLD, "craft")
    assert (world / "skills/hooks/SKILL.md").read_text() == OWN  # the original is what returns
    assert (kept / "hooks.1").is_dir() and (kept / "hooks.2").is_dir()  # kept, never loaded
    assert learning.spare_skills(WORLD) == ["hooks.1", "hooks.2"]
    assert loaded(learning) == [("hooks", "world", None)]


def test_a_link_into_an_unpinned_version_however_spelled_does_not_survive_the_sync(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    world = tmp_path / "worlds" / WORLD
    learning.packs.install(str(repo), "v1")
    learning.packs.install(str(repo), "v2")
    learning.pin_pack(WORLD, "craft", "v1")
    os.symlink("../../../skill-packs/craft/v2/edit/skills/cuts", world / "skills/cuts")
    os.symlink("../../../skill-packs/craft/v2/shorts/skills/hooks", world / "skills/sneak")
    (tmp_path / "elsewhere/mine").mkdir(parents=True)
    (tmp_path / "elsewhere/mine/SKILL.md").write_text(CUTS)
    os.symlink(tmp_path / "elsewhere/mine", world / "skills/mine")
    assert loaded(learning) == [
        ("hooks", "pack", "craft@v1"),
        ("mine", "shared", None),  # a link someone made by hand, to somewhere else, stays
        ("pacing", "pack", "craft@v1"),
    ]
    assert not (world / "skills/cuts").is_symlink() and not (world / "skills/sneak").is_symlink()


def test_each_pinned_pack_has_one_marker_link_whatever_skills_the_world_loads(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    marks = tmp_path / "worlds" / WORLD / "skill-packs"
    learning.packs.install(str(repo), "v1")
    learning.packs.install(str(repo), "v2")
    learning.sync(WORLD)
    assert not marks.exists()  # no pin, no folder
    learning.pin_pack(WORLD, "craft", "v1")
    learning.archive_skill(WORLD, "hooks")
    learning.archive_skill(WORLD, "pacing")
    assert loaded(learning) == []  # none of its skills is linked in, and it is pinned still
    v1, v2 = (tmp_path / "skill-packs/craft" / v for v in ("v1", "v2"))
    assert [(m.name, m.resolve()) for m in marks.iterdir()] == [("craft", v1.resolve())]
    learning.pin_pack(WORLD, "craft", "v2")
    assert (marks / "craft").resolve() == v2.resolve()
    os.symlink(v1, marks / "old")  # by hand: the pins are what the sync keeps
    # A real folder made by hand where the marker goes is moved aside, and the marker is back.
    (marks / "craft").unlink()
    (marks / "craft").mkdir()
    (marks / "craft/note.md").write_text("mine")
    learning.sync(WORLD)
    assert (marks / "craft").is_symlink() and (marks / "craft").resolve() == v2.resolve()
    assert (marks / ".craft.1/note.md").read_text() == "mine"
    learning.unpin_pack(WORLD, "craft")
    assert [m.name for m in marks.iterdir()] == [".craft.1"]
    # A plain file where the marker folder goes is moved aside too, and the sync goes on.
    marks.rename(marks.with_name("was"))
    marks.write_text("mine")
    learning.sync(WORLD)  # no pin: left alone
    assert marks.read_text() == "mine"
    learning.pin_pack(WORLD, "craft", "v1")
    assert (marks / "craft").resolve() == v1.resolve()
    assert marks.with_name(".skill-packs.1").read_text() == "mine"


def test_an_install_records_the_tags_commit_and_a_moved_tag_is_said_plainly(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    packs = learning.packs
    commit = git(repo, "rev-parse", "v1^{commit}")
    assert packs.install(str(repo), "v1").commit == commit
    assert [(p.version, p.commit) for p in packs.installed()] == [("v1", commit)]
    kept = sorted(p.name for p in (tmp_path / "skill-packs/craft/v1").iterdir())
    assert kept == [".claude-plugin", "CONVENTIONS.md", "requests.json", "scripts", "shorts"]
    with pytest.raises(PackError, match=rf"already installed, at commit {commit[:12]}, where"):
        packs.install(str(repo), "v1")
    git(repo, "tag", "--force", "-a", "-m", "moved", "v1", "v2")  # annotated: peeled to a commit
    moved = git(repo, "rev-parse", "v2^{commit}")
    with pytest.raises(PackError) as said:
        packs.install(str(repo), "v1")
    text = str(said.value)
    assert "already installed" in text and commit[:12] in text and moved[:12] in text
    assert "the tag was moved" in text and "uninstall" in text
    assert packs.get("craft", "v1").commit == commit  # type: ignore[union-attr]


def test_uninstall_removes_one_version_and_is_refused_while_a_world_pins_it(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    learning.packs.install(str(repo), "v1")
    learning.packs.install(str(repo), "v2")
    learning.pin_pack(WORLD, "craft", "v1")
    with pytest.raises(ValueError, match=rf"craft v1 is pinned by {WORLD}"):
        learning.uninstall_pack("craft", "v1")
    assert (tmp_path / "skill-packs/craft/v1/CONVENTIONS.md").is_file()
    with pytest.raises(KeyError):
        learning.uninstall_pack("craft", "v9")
    assert learning.uninstall_pack("craft", "v2").version == "v2"
    assert [p.version for p in learning.packs.installed()] == ["v1"]
    assert sorted(p.name for p in (tmp_path / "skill-packs/craft").iterdir()) == [".v1.json", "v1"]
    learning.unpin_pack(WORLD, "craft")
    learning.uninstall_pack("craft", "v1")
    assert learning.packs.installed() == [] and not (tmp_path / "skill-packs/craft").exists()
    learning.packs.install(str(repo), "v1")  # a version uninstalled installs again


def test_a_proposal_made_before_the_pin_is_approved_as_an_upstream_suggestion(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    learning.write_skill(WORLD, "hooks", OWN)
    events = [run_event("run_1", [sent_back("Hook sooner.")])]
    change = {
        "skill": {
            "action": "changed",
            "name": "hooks",
            "content": OWN.replace("An old", "A newer"),
            "summary": "Hook sooner",
            "evidence": ["review: sent back with the note: Hook sooner."],
        }
    }
    made = learning.retro(WORLD, "run_1", "stage_r", "wf_1", None, events, FakeAsk(change))
    assert made is not None and made.pack is None
    assert learning.suggestions() == []
    learning.packs.install(str(repo), "v1")
    learning.pin_pack(WORLD, "craft", "v1")
    decided = learning.decide(made.id, approve=True)
    assert (decided.status, decided.pack) == ("approved", "craft@v1")
    assert [v.number for v in learning.versions(WORLD, "hooks")] == [1]  # no World version
    assert (tmp_path / "worlds" / WORLD / "archived-skills/hooks/SKILL.md").read_text() == OWN
    assert learning.suggestions() == [decided]  # the whole server's, for the pack's repo
    again = learning.retro(WORLD, "run_2", "stage_r", "wf_1", None, events, FakeAsk(change))
    assert again is not None and again.pack == "craft@v1"
    learning.decide(again.id, approve=False, note="No.")
    assert learning.suggestions() == [decided]  # a rejected one is not taken upstream


def test_brief_lines_state_where_the_pack_is_and_which_lent_connector_fills_which_request(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    put(repo, {"tools/list.yaml": "requests:\n  - name: render\n  - name: voice\n"})
    keyed = {"skills": ["hooks"], "orders": [{"name": "render"}, {"name": "cut"}], "kind": "x"}
    put(repo, {"tools/keyed.json": json.dumps(keyed)})
    release(repo, "v3")
    learning.packs.install(str(repo), "v1")
    learning.packs.install(str(repo), "v3")
    assert learning.brief_lines(WORLD, ["sketch"]) == []  # no pin, no lines
    with pytest.raises(ValueError, match="does not pin craft"):
        learning.set_requests(WORLD, "craft", "requests.json", {"render": "sketch"})
    learning.pin_pack(WORLD, "craft", "v1")
    v1 = (tmp_path / "skill-packs/craft/v1").resolve()
    where = f"The Skill Pack craft v1 is at {v1}: yours to read, its scripts yours to run."
    assert learning.brief_lines(WORLD, ["sketch"]) == [where]  # no table yet: only the path
    with pytest.raises(ValueError, match=r"no request named voice.*render"):
        learning.set_requests(WORLD, "craft", "requests.json", {"voice": "tts"})
    with pytest.raises(ValueError, match="nope.json"):
        learning.set_requests(WORLD, "craft", "nope.json", {})
    with pytest.raises(ValueError, match=r"not a request id or a connector name: 'render:video'"):
        learning.set_requests(WORLD, "craft", "requests.json", {"render:video": "sketch"})
    with pytest.raises(ValueError, match="nope.json"):
        learning.set_requests(WORLD, "craft", "../v3/nope.json", {})
    assert learning.requests(WORLD) == {}
    learning.set_requests(WORLD, "craft", "requests.json", {"render": "sketch"})
    assert learning.requests(WORLD) == {
        "craft": {"file": "requests.json", "fills": {"render": "sketch"}}
    }
    filled = "Its request render is filled by the connector sketch."
    assert learning.brief_lines(WORLD, ["sketch", "other"]) == [where, filled]
    assert learning.brief_lines(WORLD, ["other"]) == [where]  # not lent to this stage: no line

    # Another version names its list otherwise and lists more: the table follows the pin.
    learning.pin_pack(WORLD, "craft", "v3")
    assert learning.brief_lines(WORLD, ["sketch"]) == [where.replace("v1", "v3"), filled]
    learning.set_requests(WORLD, "craft", "tools/list.yaml", {"voice": "tts", "render": "sketch"})
    assert learning.brief_lines(WORLD, ["tts", "sketch"])[1:] == [
        filled,
        "Its request voice is filled by the connector tts.",
    ]

    # A list under a key of its own is named with the file; no other key is guessed at.
    with pytest.raises(ValueError, match=r"no request named cut \(its list has: none\)"):
        learning.set_requests(WORLD, "craft", "tools/keyed.json", {"cut": "editor"})
    for bad in ("tools/keyed.json#nope", "tools/keyed.json#kind", "tools/list.yaml#orders"):
        with pytest.raises(ValueError, match=f"no list of requests at {bad}"):
            learning.set_requests(WORLD, "craft", bad, {})
    learning.set_requests(WORLD, "craft", "tools/keyed.json#orders", {"cut": "editor"})
    assert learning.requests(WORLD)["craft"]["file"] == "tools/keyed.json#orders"
    assert learning.brief_lines(WORLD, ["editor"])[1:] == [
        "Its request cut is filled by the connector editor."
    ]
    learning.unpin_pack(WORLD, "craft")
    assert learning.brief_lines(WORLD, ["sketch"]) == [] and learning.requests(WORLD) == {}


def test_a_request_the_session_fills_itself_and_the_line_an_agent_with_no_shell_gets(
    learning: Learning, tmp_path: Path, repo: Path
) -> None:
    """Issue 638: a fill may name the session itself (`session`), filled by the pack's own skills
    in the session's shell, whatever is lent; a connector's name keeps working beside it. An
    agent with no shell (swarm, planner, judge) gets the same path line, without the scripts."""
    learning.packs.install(str(repo), "v2")
    put(repo, {"requests.json": '["render", "captions"]'})
    release(repo, "v3")
    learning.packs.install(str(repo), "v3")
    learning.pin_pack(WORLD, "craft", "v3")
    learning.set_requests(
        WORLD, "craft", "requests.json", {"captions": SESSION_FILL, "render": "r"}
    )
    v3 = (tmp_path / "skill-packs/craft/v3").resolve()
    where = f"The Skill Pack craft v3 is at {v3}: yours to read"
    itself = "Its request captions is filled by this session itself, with the pack's own skills."
    assert learning.brief_lines(WORLD, []) == [f"{where}, its scripts yours to run.", itself]
    assert learning.brief_lines(WORLD, ["r"])[1:] == [
        itself,
        "Its request render is filled by the connector r.",
    ]
    assert learning.brief_lines(WORLD, ["r"], shell=False) == [
        f"{where}.",
        "Its request render is filled by the connector r.",
    ]  # no shell: nothing it could fill itself


def test_only_the_list_of_requests_is_read_for_request_ids() -> None:
    from kriflow_learning.packs import request_ids

    assert request_ids(["render", {"id": "voice"}, {"name": "cut"}, {"request": "mix"}, 3]) == [
        "render",
        "voice",
        "cut",
        "mix",
    ]
    listed = {"requests": ["render"], "authors": ["anna"], "tags": [{"name": "x"}]}
    assert request_ids(listed) == ["render"]  # no other list in the file is a request
    assert request_ids({"authors": ["anna"]}) == [] and request_ids("render") == []
