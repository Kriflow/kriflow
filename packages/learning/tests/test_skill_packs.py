"""Skill Packs at the skill files seam, against a made-up pack in a temp git repo: install at a
tag, versions side by side, a World's pin, precedence over the World's own and shared skills,
set-aside and restore, the refused write and the Retro's upstream suggestion."""

import os
from pathlib import Path

import pytest
from test_learning import SHARED, WORLD, FakeAsk, run_event, sent_back, write_shared

from kriflow_learning import Learning, PackError, PackSkill, SkillPacks
from kriflow_learning.fake import CUTS, HOOKS, PACING, git, pack_repo, put, release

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
    os.symlink("../CONVENTIONS.md", repo / "shorts/CONVENTIONS.md")  # a link inside is kept
    release(repo, "v6")
    learning.packs.install(str(repo), "v6")
    assert (tmp_path / "skill-packs/craft/v6/shorts/CONVENTIONS.md").read_text().startswith("Shots")
    assert [p.version for p in learning.packs.installed()] == ["v6"]


def test_a_private_repo_token_reaches_git_by_its_environment_only(tmp_path: Path) -> None:
    from kriflow_learning.packs import git_env

    env = git_env("https://github.com/acme/craft.git", "s3cret")
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    assert "s3cret" not in " ".join(env.values())  # encoded, and only for that host
    assert "GIT_CONFIG_COUNT" not in git_env("https://github.com/acme/craft.git", None)
    assert "GIT_CONFIG_COUNT" not in git_env(str(tmp_path), "s3cret")  # a local path needs none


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
    shutil.rmtree(tmp_path / "skill-packs")
    assert loaded(learning) == [("cite", "shared", None)]
    assert SkillPacks(tmp_path).installed() == []
