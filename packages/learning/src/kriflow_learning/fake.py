"""A tiny made-up Skill Pack as a git repo with two tags, for tests: a plugin marketplace whose
plugin folder holds two skills and a reference file, and the pack's shared files beside it."""

import json
import subprocess
from pathlib import Path

HOOKS = "---\nname: hooks\ndescription: Open on the hook.\n---\n\nRead references/rules.md.\n"
PACING = "---\nname: pacing\ndescription: Keep it moving.\n---\n\nCut every pause.\n"
CUTS = "---\nname: cuts\ndescription: Cut on the word.\n---\n\nCut on the word.\n"


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def put(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def release(repo: Path, tag: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", tag)
    git(repo, "tag", tag)


def marketplace(*plugins: str) -> str:
    """A `.claude-plugin/marketplace.json` naming each plugin folder of the pack."""
    listed = [{"name": p, "source": f"./{p}"} for p in plugins]
    return json.dumps({"name": "craft", "plugins": listed}) + "\n"


MARKETPLACE = ".claude-plugin/marketplace.json"


def pack_repo(folder: Path) -> Path:
    """`folder` as a repo tagged v1 (plugin shorts: skills hooks and pacing) and v2 (hooks
    changed, pacing gone, plugin edit new with cuts), with a branch `next` that is no release."""
    folder.mkdir(parents=True)
    git(folder, "init", "--quiet", "-b", "main")
    put(
        folder,
        {
            MARKETPLACE: marketplace("shorts"),
            "CONVENTIONS.md": "Shots are numbered.\n",
            "requests.json": '[{"request": "render"}]\n',
            "scripts/check.py": "print('ok')\n",
            "shorts/skills/hooks/SKILL.md": HOOKS,
            "shorts/skills/hooks/references/rules.md": "Three seconds.\n",
            "shorts/skills/pacing/SKILL.md": PACING,
        },
    )
    release(folder, "v1")
    (folder / "shorts/skills/pacing/SKILL.md").unlink()
    put(
        folder,
        {
            MARKETPLACE: marketplace("shorts", "edit"),
            "shorts/skills/hooks/SKILL.md": HOOKS.replace("Open on", "Start with"),
            "edit/skills/cuts/SKILL.md": CUTS,
        },
    )
    release(folder, "v2")
    git(folder, "branch", "next")
    return folder
