"""Issue 332: a Build Session's Bash reads and writes its own build folder. The session's sandbox
rules (kriflow_swarm.build.sandbox) applied by sandbox-runtime, the library Claude Code's own
sandbox is, on this machine's OS sandbox (Seatbelt or bubblewrap): before the fix Seatbelt
refused `ls .` in the build folder while bubblewrap allowed it."""

import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from kriflow_connectors.sandbox import LAUNCHER
from kriflow_swarm import build

RUNTIME = LAUNCHER.parent / "node_modules/@anthropic-ai/sandbox-runtime/dist/index.js"
SANDBOX = shutil.which("sandbox-exec") or shutil.which("bwrap")
RUN = """
import { spawnSync } from "node:child_process";
import { SandboxManager } from "%s";
const [rules, cwd, command] = JSON.parse(process.argv[1]);
const network = { allowedDomains: [], deniedDomains: [] };
const filesystem = { ...rules, denyWrite: [] };
await SandboxManager.initialize({ network, filesystem }, undefined, false);
const r = spawnSync("bash", ["-c", await SandboxManager.wrapWithSandbox(command)], { cwd });
process.stdout.write(r.stdout);
process.exit(r.status ?? 1);
"""


@pytest.mark.skipif(not (SANDBOX and shutil.which("node")), reason="no OS sandbox here")
def test_the_build_sessions_bash_reads_and_writes_its_build_folder_and_nothing_else(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    world = data / "worlds/w"
    folder, script = world / "runs/r/video/build", world / "runs/r/script/script.md"
    folder.mkdir(parents=True)
    script.parent.mkdir(parents=True)
    (folder / "index.ts").write_text("starter\n")
    script.write_text("# Script\n")
    (data / ".env").write_text("KEY=1\n")
    rules = build.sandbox(folder, world, data, data / "npm-cache", [])["filesystem"]
    (data / "npm-cache").mkdir()

    def bash(command: str) -> subprocess.CompletedProcess[str]:
        args = json.dumps([rules, str(folder.resolve()), command])
        node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
        return subprocess.run(node, capture_output=True, text=True, timeout=60)

    listed = bash("ls . && cat index.ts && echo x > made.txt && cat made.txt")
    assert listed.returncode == 0 and listed.stdout == "index.ts\nstarter\nx\n", listed
    assert bash(f"cat {script}").stdout == "# Script\n"  # the run's other stages
    assert bash(f"cat {data / '.env'}").returncode != 0
    assert bash(f"echo y > {script}").returncode != 0
    assert script.read_text() == "# Script\n"


@pytest.mark.skipif(not (SANDBOX and shutil.which("node")), reason="no OS sandbox here")
def test_the_build_sessions_bash_writes_and_reads_its_own_temp_folder_and_no_other(
    tmp_path: Path,
) -> None:
    """Issue 641: the session's temp folder sits in the data directory, which the sandbox denies,
    yet is its own to write and read back (a contact sheet); another stage's is not."""
    data = tmp_path / "data"
    world = data / "worlds/w"
    folder, own, other = (
        world / "runs/r/video/build",
        data / "sandbox/tmp/a",
        data / "sandbox/tmp/b",
    )
    for d in (folder, own, other, data / "npm-cache"):
        d.mkdir(parents=True)
    (other / "sheet.png").write_text("theirs\n")
    sandbox = build.sandbox(folder, world, data, data / "npm-cache", [])
    rules = build.lend(sandbox, [], [own])["filesystem"]

    def bash(command: str) -> subprocess.CompletedProcess[str]:
        args = json.dumps([rules, str(folder.resolve()), command])
        node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
        return subprocess.run(node, capture_output=True, text=True, timeout=60)

    made = bash(f"echo sheet > {own}/sheet.png && cat {own}/sheet.png")
    assert made.returncode == 0 and made.stdout == "sheet\n", made
    assert bash(f"cat {other}/sheet.png").returncode != 0
    assert bash(f"echo x > {other}/x").returncode != 0 and not (other / "x").exists()


@pytest.mark.skipif(not (SANDBOX and shutil.which("node")), reason="no OS sandbox here")
def test_the_build_sessions_bash_reads_no_session_files_in_the_claude_config_folder(
    tmp_path: Path,
) -> None:
    """Review of 641: the Claude Code config folder sits outside the data directory on the box
    (/root/.claude) and holds every session's tool-results and transcripts, other Worlds' too,
    and the login. Bash reads none of it, its own session's included (the Read tool reads
    those); only the shell snapshots it sources first stay readable."""
    data, config = tmp_path / "data", tmp_path / "home/.claude"
    world = data / "worlds/w"
    folder = world / "runs/r/video/build"
    for d in (folder, data / "npm-cache", config / "shell-snapshots"):
        d.mkdir(parents=True)
    files = {
        "other": config / "projects/-data-worlds-w2/sid-2/tool-results/b1.txt",
        "own": config / "projects/-data-worlds-w/sid-1/tool-results/b1.txt",
        "transcript": config / "projects/-data-worlds-w2/sid-2.jsonl",
        "login": config / ".credentials.json",
    }
    for f in files.values():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("secret\n")
    (config / "shell-snapshots/snapshot.sh").write_text("export X=1\n")
    sandbox = build.sandbox(folder, world, data, data / "npm-cache", [])
    rules = build.lend(sandbox, [], [], config)["filesystem"]

    def bash(command: str) -> subprocess.CompletedProcess[str]:
        args = json.dumps([rules, str(folder.resolve()), command])
        node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
        return subprocess.run(node, capture_output=True, text=True, timeout=60)

    for name, f in files.items():
        got = bash(f"cat {f.resolve()}")
        assert got.returncode != 0 and "secret" not in got.stdout, name
    # Seatbelt refuses the listing; bubblewrap masks the folder and binds back only the snapshots.
    listed = bash(f"ls -A {config.resolve()}")
    assert listed.returncode != 0 or listed.stdout.split() == ["shell-snapshots"], listed
    read = bash(f". {config.resolve()}/shell-snapshots/snapshot.sh && echo $X")
    assert read.returncode == 0 and read.stdout == "1\n", read


@pytest.mark.skipif(not (SANDBOX and shutil.which("node")), reason="no OS sandbox here")
def test_the_build_sessions_bash_reads_the_pinned_skill_pack_runs_its_scripts_and_no_more(
    tmp_path: Path,
) -> None:
    """Issue 634: the Skill Pack rules on the OS sandbox itself. The pinned install is readable
    and its scripts run; another version (a `..` hop to it too), another World and the shared
    skills folder are not readable, and nothing in the pinned install can be written or removed."""
    data = tmp_path / "data"
    world, other = data / "worlds/w", data / "worlds/w2/notes.md"
    folder = world / "runs/r/video/build"
    folder.mkdir(parents=True)
    other.parent.mkdir(parents=True)
    other.write_text("theirs\n")
    (data / "skills/cite").mkdir(parents=True)
    (data / "skills/cite/SKILL.md").write_text("shared\n")
    for version in ("v1", "v1.1"):
        pack = data / "skill-packs/craft" / version
        (pack / "scripts").mkdir(parents=True)
        (pack / "CONVENTIONS.md").write_text(f"{version} rules\n")
        (pack / "scripts/check.sh").write_text("echo ok\n")
    v1, v11 = (data / "skill-packs/craft/v1").resolve(), (data / "skill-packs/craft/v1.1").resolve()
    (world / "skill-packs").mkdir()  # the marker Learning's sync leaves for a pin
    (world / "skill-packs/craft").symlink_to(v1, target_is_directory=True)
    rules = build.sandbox(folder, world, data, data / "npm-cache", [])["filesystem"]
    (data / "npm-cache").mkdir()

    def bash(command: str) -> subprocess.CompletedProcess[str]:
        args = json.dumps([rules, str(folder.resolve()), command])
        node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
        return subprocess.run(node, capture_output=True, text=True, timeout=60)

    read = bash(f"cat {v1}/CONVENTIONS.md && sh {v1}/scripts/check.sh")
    assert read.returncode == 0 and read.stdout == "v1 rules\nok\n", read
    for denied in (
        f"cat {v11}/CONVENTIONS.md",  # installed, not pinned
        f"cat {v1}/../v1.1/CONVENTIONS.md",
        f"cat {other.resolve()}",
        f"cat {(data / 'skills/cite/SKILL.md').resolve()}",
        f"echo x > {v1}/CONVENTIONS.md",
        f"echo x > {v1}/new.md",
        f"rm {v1}/scripts/check.sh",
    ):
        done = bash(denied)
        assert done.returncode != 0 and "rules" not in done.stdout, (denied, done)
    assert (v1 / "CONVENTIONS.md").read_text() == "v1 rules\n"
    assert (v1 / "scripts/check.sh").is_file() and not (v1 / "new.md").exists()


@pytest.mark.skipif(
    not (SANDBOX and shutil.which("node") and shutil.which("pnpm")), reason="no sandbox or pnpm"
)
def test_two_builds_install_with_pnpm_from_one_shared_store(tmp_path: Path) -> None:
    """Each build's pnpm, in its session's sandbox, links its packages from the one store: a
    package file is the same inode in both build folders, not a copy per build."""
    data = tmp_path / "data"
    world = data / "worlds/w"
    store = data / "pnpm-store"
    dep = tmp_path / "dep"
    dep.mkdir()
    (dep / "package.json").write_text('{"name": "dep", "version": "1.0.0"}')
    (dep / "index.js").write_text("module.exports = 1;\n")
    tarball = tmp_path / "dep-1.0.0.tgz"  # a local tarball: the store takes it, no network
    with tarfile.open(tarball, "w:gz") as tar:
        tar.add(dep, "package")
    store.mkdir(parents=True)
    env = " ".join(f"{k}={v}" for k, v in build.pnpm_env(store).items())
    files = []
    for name in ("a", "b"):
        folder = world / f"runs/{name}/video/build"
        folder.mkdir(parents=True)
        (folder / "package.json").write_text(
            json.dumps({"name": name, "private": True, "dependencies": {"dep": f"file:{tarball}"}})
        )
        rules = build.sandbox(folder, world, data, data / "npm-cache", [], (), store)
        rules = rules["filesystem"]
        rules["allowRead"].append(str(tarball.resolve()))
        build.PNPM_LOCKS.mkdir(mode=0o700, exist_ok=True)
        command = f"env {env} pnpm install --offline 2>&1"
        args = json.dumps([rules, str(folder.resolve()), command])
        node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
        done = subprocess.run(node, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr
        files.append(folder / "node_modules/dep/index.js")
    a, b = (f.stat() for f in files)
    assert (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
    assert files[0].resolve().is_relative_to(store.resolve())


@pytest.mark.skipif(
    not (SANDBOX and shutil.which("node") and shutil.which("uv")), reason="no sandbox or uv"
)
def test_a_script_runs_with_its_dependencies_from_the_sessions_uv_cache(tmp_path: Path) -> None:
    """`uv run --with <a dependency>` in the session's sandbox: uv writes the dependency and the
    script's environment to the session's own cache, the one folder it is given for that."""
    data = tmp_path / "data"
    world = data / "worlds/w"
    folder, cache = world / "runs/r/video/build", data / "sandbox/cache/uv-builds"
    folder.mkdir(parents=True)
    cache.mkdir(parents=True)
    (data / "npm-cache").mkdir()
    wheel = tmp_path / "dep-1.0.0-py3-none-any.whl"  # a local wheel: no network
    with zipfile.ZipFile(wheel, "w") as made:
        made.writestr("dep.py", "ANSWER = 42\n")
        made.writestr(
            "dep-1.0.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: dep\nVersion: 1.0.0\n"
        )
        made.writestr(
            "dep-1.0.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        made.writestr("dep-1.0.0.dist-info/RECORD", "")
    (folder / "script.py").write_text("import dep\nprint(dep.ANSWER)\n")
    rules = build.sandbox(folder, world, data, data / "npm-cache", [], uv=cache)["filesystem"]
    rules["allowRead"].append(str(wheel.resolve()))
    command = f"UV_CACHE_DIR={cache} uv run --offline --no-project --with {wheel} script.py 2>&1"
    args = json.dumps([rules, str(folder.resolve()), command])
    node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
    done = subprocess.run(node, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and done.stdout.endswith("42\n"), done.stdout + done.stderr
    assert any(cache.iterdir())


@pytest.mark.skipif(
    not (SANDBOX and shutil.which("node") and shutil.which("bun")), reason="no sandbox or bun"
)
def test_the_build_sessions_bun_installs_into_its_own_cache_and_runs_a_script(
    tmp_path: Path,
) -> None:
    """`bun install` then `bun` in the session's sandbox: Bun's cache is the sessions' own
    (`BUN_INSTALL_CACHE_DIR`), writable as the npm cache is, and a dependency from a local
    tarball needs no network."""
    data = tmp_path / "data"
    world = data / "worlds/w"
    folder, cache = world / "runs/r/video/build", data / "sandbox/cache/bun-builds"
    folder.mkdir(parents=True)
    cache.mkdir(parents=True)
    (data / "npm-cache").mkdir()
    dep = tmp_path / "dep"
    dep.mkdir()
    (dep / "package.json").write_text('{"name": "dep", "version": "1.0.0", "module": "index.ts"}')
    (dep / "index.ts").write_text("export const answer = 42;\n")
    tarball = tmp_path / "dep-1.0.0.tgz"
    with tarfile.open(tarball, "w:gz") as tar:
        tar.add(dep, "package")
    (folder / "package.json").write_text(
        json.dumps({"name": "b", "private": True, "dependencies": {"dep": f"file:{tarball}"}})
    )
    (folder / "main.ts").write_text('import { answer } from "dep";\nconsole.log(answer);\n')
    rules = build.sandbox(folder, world, data, data / "npm-cache", [], bun=cache)["filesystem"]
    rules["allowRead"].append(str(tarball.resolve()))
    command = f"export BUN_INSTALL_CACHE_DIR={cache}; bun install 2>&1 && bun main.ts"
    args = json.dumps([rules, str(folder.resolve()), command])
    node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
    done = subprocess.run(node, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and done.stdout.endswith("42\n"), done.stdout + done.stderr
    assert any(cache.iterdir())


@pytest.mark.skipif(
    not (SANDBOX and shutil.which("node") and shutil.which("ffmpeg")), reason="no sandbox or ffmpeg"
)
def test_the_build_sessions_bash_cuts_and_measures_video_with_ffmpeg(tmp_path: Path) -> None:
    """The image's ffmpeg and ffprobe at work in the session's sandbox: an H.264 and AAC file
    written to the build folder through overlay, loudnorm and alimiter, then read with ebur128."""
    data = tmp_path / "data"
    world = data / "worlds/w"
    folder = world / "runs/r/video/build"
    folder.mkdir(parents=True)
    (data / "npm-cache").mkdir()
    rules = build.sandbox(folder, world, data, data / "npm-cache", [])["filesystem"]
    graph = "[0:v]split[a][b];[a][b]overlay[v];[1:a]loudnorm,alimiter[s]"
    command = (
        "ffmpeg -v error -f lavfi -i testsrc=d=1:s=64x64:r=10 -f lavfi -i sine=d=1"
        f" -filter_complex '{graph}' -map '[v]' -map '[s]' -c:v libx264 -c:a aac out.mp4 2>&1"
        " && ffprobe -v error -show_entries stream=codec_name -of csv=p=0 out.mp4"
        " && ffmpeg -v error -i out.mp4 -af ebur128 -f null - 2>&1"
    )
    args = json.dumps([rules, str(folder.resolve()), command])
    node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
    done = subprocess.run(node, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    assert sorted(done.stdout.split()) == ["aac", "h264"], done.stdout


PROOF = {
    "proof/index.ts": 'import {registerRoot} from "remotion";\nimport {Root} from "./Root";\n'
    "registerRoot(Root);\n",
    "proof/Root.tsx": 'import {AbsoluteFill, Composition} from "remotion";\n'
    "const Card = () => <AbsoluteFill style={{background: 'teal'}} />;\n"
    'export const Root = () => <Composition id="Proof" component={Card}'
    " durationInFrames={1} fps={30} width={64} height={64} />;\n",
}


@pytest.mark.skipif(
    not (
        shutil.which("bwrap")
        and shutil.which("node")
        and os.environ.get("KRIFLOW_REMOTION_PROJECT")
    ),
    reason="opt-in, on Linux (bubblewrap, as the box; Seatbelt denies Chrome its Mach ports):"
    " KRIFLOW_REMOTION_PROJECT, a Remotion project with node_modules and a browser",
)
def test_the_build_sessions_remotion_cli_renders_a_still_with_the_render_packages_browser(
    tmp_path: Path,
) -> None:
    """Issue 638, on the OS sandbox with no network: the Remotion CLI a build installed tries to
    download Chrome Headless Shell and is refused; given the browser the render package's
    install holds (readable, read-only: `installs`), it renders a still. The project is
    KRIFLOW_REMOTION_PROJECT's, with the browser its `remotion browser ensure` downloaded."""
    source = Path(os.environ["KRIFLOW_REMOTION_PROJECT"])
    data = tmp_path / "data"
    world = data / "worlds/w"
    folder = world / "runs/r/video/build"
    install = data / "packages/remotion_render/1.2.0"
    browsers = install / "node_modules/.remotion"
    folder.parent.mkdir(parents=True)
    browsers.parent.mkdir(parents=True)
    clone = ["cp", "-cR"] if sys.platform == "darwin" else ["cp", "-R"]  # APFS clones, fast
    subprocess.run([*clone, str(source / "node_modules/.remotion"), str(browsers)], check=True)
    folder.mkdir()
    subprocess.run([*clone, str(source / "node_modules"), str(folder / "node_modules")], check=True)
    shutil.rmtree(folder / "node_modules/.remotion")  # the build has none of its own
    for name, text in PROOF.items():
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_text(text)
    (data / "npm-cache").mkdir()
    rules = build.lend(build.sandbox(folder, world, data, data / "npm-cache", []), [install])
    names = ("chrome-headless-shell", "headless_shell")
    shell = next(p for p in browsers.resolve().rglob("*") if p.name in names and p.is_file())
    # The sandbox's TMPDIR, writable in it, which Claude Code makes before a session's first
    # command and this harness must make itself: Chrome's profile goes there.
    Path("/tmp/claude").mkdir(exist_ok=True)
    still = "node_modules/.bin/remotion still proof/index.ts Proof out.png --frame=0"

    def bash(command: str) -> subprocess.CompletedProcess[str]:
        args = json.dumps([rules["filesystem"], str(folder.resolve()), command])
        node = ["node", "--input-type=module", "-e", RUN % RUNTIME, args]
        return subprocess.run(node, capture_output=True, text=True, timeout=300)

    alone = bash(f"{still} 2>&1")  # the CLI's own lookup: a download, which is refused
    assert alone.returncode != 0 and not (folder / "out.png").exists(), alone.stdout[-2000:]
    assert "Downloading Chrome Headless Shell" in alone.stdout, alone.stdout[-2000:]
    given = bash(f"{still} --browser-executable={shell} 2>&1")
    assert given.returncode == 0, given.stdout[-3000:]
    assert (folder / "out.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert not any(browsers.resolve().is_relative_to(p) for p in rules["filesystem"]["allowWrite"])
