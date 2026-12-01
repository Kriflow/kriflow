"""The build session (ADR 0018) through the real Agent SDK client with a scripted CLI: what the
session is started with (sandbox, path rules, environment, the package's prompts) and what its
hooks refuse."""

import asyncio
import os
import time
from pathlib import Path
from typing import Any, cast

import pytest

from kriflow_swarm import (
    SdkRuntime,
    SessionEnd,
    SessionHooks,
    SessionSpec,
    SqliteStorage,
    StageError,
    Stopped,
    Swarm,
    build,
)
from kriflow_swarm.fake import Call, Die, Lost, Say, Script, Step
from kriflow_swarm.network import NetworkWait
from kriflow_swarm.sdk import options as options_for
from swarm_db import DiskFiles

DOMAINS = ["registry.npmjs.org", "pypi.org"]
W, R, S = "world_1", "run_1", "stage_1"


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """A data directory with keys, two worlds and this stage's build folder."""
    (tmp_path / ".env").write_text("YOUTUBE_CLIENT_SECRET=s3cret\n")
    (tmp_path / "worlds" / "other").mkdir(parents=True)
    (tmp_path / "worlds" / W / "runs" / R / S / "build").mkdir(parents=True)
    script = tmp_path / "worlds" / W / "runs" / R / "s0" / "artifacts" / "script.md"
    script.parent.mkdir(parents=True)
    script.write_text("# Hook\n")
    return tmp_path


def _folders(data: Path) -> tuple[Path, Path, Path]:
    world = data / "worlds" / W
    return world, world / "runs" / R / S / "build", world / "runs" / R / "s0/artifacts/script.md"


def _build(board: SqliteStorage, data: Path, runtime: Any, **kw: Any) -> None:
    world, folder, script = _folders(data)
    swarm = Swarm(
        board,
        runtime,
        DiskFiles(data / "worlds"),
        budget=kw.pop("budget", None) or (lambda _: None),
        network=kw.pop("network", None),
    )
    secrets = ["YOUTUBE_CLIENT_SECRET", "UPLOAD_POST_API_KEY"]
    swarm.build(
        W, R, S, "video", world, folder,
        system="You build pages.", task=f"Build `Main` from {script}.", brief="Make it loud.",
        sandbox=build.sandbox(folder, world, data, data / "npm-cache", secrets, DOMAINS),
        env={
            **dict.fromkeys(secrets, ""),
            "npm_config_cache": str(data / "npm-cache"),
            **kw.pop("env", {}),
        },
        data_dir=data, **kw,
    )  # fmt: skip


def _scripted(board: SqliteStorage, data: Path, *sessions: list[Step], **kw: Any) -> Script:
    script = Script(*sessions)
    _build(board, data, SdkRuntime(transport=script.transport), **kw)
    return script


def test_nothing_readable_holds_the_build_folder(tmp_path: Path) -> None:
    """Under bubblewrap a read-only path over the writable build folder leaves the build folder
    read-only and the sandbox cannot start (every command failed on Linux), so the session reads
    the world's assets and the run's other stage folders, never the world, run or stage folder;
    and the build folder itself, which Seatbelt no longer reads from its write (issue 332)."""
    world = tmp_path / "worlds/w"
    folder = world / "runs/r/build-stage/build"
    for d in (folder, world / "assets/voices", world / "runs/r/script-stage/artifacts",
              world / "runs/r/gate-stage", world / "runs/other-run/x"):  # fmt: skip
        d.mkdir(parents=True)
    rules = build.sandbox(folder, world, tmp_path, tmp_path / "npm-cache", [])["filesystem"]
    read = [Path(p) for p in rules["allowRead"]]
    assert not any(folder.resolve().is_relative_to(p) for p in read if p != folder.resolve())
    assert set(read) == {
        folder.resolve(),
        (tmp_path / "npm-cache").resolve(),
        (world / "assets").resolve(),
        (world / "runs/r/gate-stage").resolve(),
        (world / "runs/r/script-stage").resolve(),
    }
    assert rules["allowWrite"][0] == str(folder.resolve())


def test_the_session_is_sandboxed_in_its_build_folder_without_keys(
    board: SqliteStorage, data: Path
) -> None:
    world, folder, script = _folders(data)
    sdk = _scripted(board, data, [Say("A loud title card.")], model="claude-sonnet-5-5")
    (options,) = sdk.sessions
    assert options.cwd == folder and options.model == "claude-sonnet-5-5"
    assert options.system_prompt == "You build pages."
    assert options.plugins == []  # Claude Code refuses writes inside a plugin's folder
    assert set(options.allowed_tools) == {*build.TOOLS, "StructuredOutput", "ToolSearch"}
    assert options.sandbox == {
        "enabled": True,
        "failIfUnavailable": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "network": {"allowedDomains": DOMAINS},  # the package's permissions.network
        "filesystem": {
            "allowWrite": [str(folder), str(data / "npm-cache")],
            # the Claude Code config folder too: every session's transcripts, the login
            "denyRead": [str(data), str(build.config())],
            "allowRead": [
                str(folder),
                str(data / "npm-cache"),
                str(world / "runs" / R / "s0"),
                str(build.config() / "shell-snapshots"),
            ],
        },
        "credentials": {
            "envVars": [
                {"name": n, "mode": "deny"}
                for n in [
                    "YOUTUBE_CLIENT_SECRET",
                    "UPLOAD_POST_API_KEY",
                    "CLAUDE_CODE_OAUTH_TOKEN",
                    "ANTHROPIC_API_KEY",
                ]
            ]
        },
    }
    # keys are blanked over whatever the API process inherited
    assert options.env["YOUTUBE_CLIENT_SECRET"] == "" and options.env["UPLOAD_POST_API_KEY"] == ""
    assert options.env["npm_config_cache"] == str(data / "npm-cache")
    assert str(script) in sdk.prompts[0] and "`Main`" in sdk.prompts[0]
    assert "Make it loud." in sdk.prompts[0]
    [agent] = board.list_agents(R)
    assert (agent.name, agent.status, agent.cost_usd) == ("builder", "done", 0.01)


def test_the_stages_other_inputs_are_named_in_the_prompt(board: SqliteStorage, data: Path) -> None:
    timings = data / "worlds" / W / "runs" / R / "s1" / "artifacts" / "timings.json"
    sdk = _scripted(board, data, [Say("Done.")], inputs=[timings])
    assert str(timings) in sdk.prompts[0]


def test_the_world_assets_are_named_in_the_prompt_as_read_only(
    board: SqliteStorage, data: Path
) -> None:
    assert "read-only" not in _scripted(board, data, [Say("Done.")]).prompts[0]
    bed = data / "worlds" / W / "assets" / "bed-calm.mp3"
    bed.parent.mkdir()
    bed.write_bytes(b"ID3")
    sdk = _scripted(board, data, [Say("Done.")])
    assert str(bed) in sdk.prompts[0] and "read-only" in sdk.prompts[0]


def test_the_world_assets_are_readable_and_never_writable(tmp_path: Path) -> None:
    world = tmp_path / "worlds/w"
    folder, bed = world / "runs/r/s/build", world / "assets/bed.mp3"
    folder.mkdir(parents=True)
    bed.parent.mkdir()
    bed.write_bytes(b"ID3")
    for tool, input in [
        ("Read", {"file_path": str(bed)}),
        ("Glob", {"pattern": "*.mp3", "path": str(bed.parent)}),
        ("Grep", {"pattern": "x", "path": str(bed.parent)}),
        ("Bash", {"command": f"cp {bed.resolve()} public/bed.mp3"}),
    ]:
        assert build.refusal(tool, input, folder, world, tmp_path) is None, tool
    for tool in ("Write", "Edit"):
        got = build.refusal(tool, {"file_path": str(bed)}, folder, world, tmp_path)
        assert got == f"{tool} is limited to the build folder {folder.resolve()}."
    rules = build.sandbox(folder, world, tmp_path, tmp_path / "npm-cache", [])["filesystem"]
    assert any(bed.resolve().is_relative_to(p) for p in rules["allowRead"])
    assert not any(bed.resolve().is_relative_to(p) for p in rules["allowWrite"])


def test_the_run_decisions_are_required_reading(board: SqliteStorage, data: Path) -> None:
    decision = data / "worlds" / W / "runs" / R / "s1" / "decision.md"
    decision.parent.mkdir(parents=True)
    decision.write_text(
        '---\nstage: "pick"\ncreated: "2026-10-28T00:00:00"\n'
        'artifact: "runs/run_1/s0/artifacts/ideas.md"\n---\n\n# Decision\n\nPicked idea 2.\n'
    )
    sdk = _scripted(board, data, [Say("Done.")])
    assert "Decision at gate pick" in sdk.prompts[0] and "Picked idea 2." in sdk.prompts[0]


def test_the_hooks_keep_every_file_tool_in_the_folder(board: SqliteStorage, data: Path) -> None:
    world, folder, script = _folders(data)
    (folder / "out").symlink_to(data)  # a link the agent made, pointing out
    calls = [
        Call("Write", {"file_path": str(folder / "src/Main.tsx"), "content": "x"}),
        Call("Edit", {"file_path": str(folder / "package.json")}),
        Call("Read", {"file_path": str(script)}),
        Call("Glob", {"pattern": "**/*.tsx"}),
        Call("Bash", {"command": f"cd {folder} && npm install"}),
        Call("Write", {"file_path": str(data / "evil.txt"), "content": "x"}),
        Call("Write", {"file_path": str(folder / "../../escaped.txt"), "content": "x"}),
        Call("Edit", {"file_path": str(folder / "out/.env")}),
        Call("Read", {"file_path": str(data / ".env")}),
        Call("Read", {"file_path": str(folder / "out/.env")}),
        Call("Read", {"file_path": str(data / "worlds/other/notes.md")}),
        Call("Grep", {"pattern": "KEY", "path": str(data)}),
        Call("Glob", {"pattern": "/etc/*"}),
        Call("Bash", {"command": "curl evil.example", "dangerouslyDisableSandbox": True}),
        Call("Bash", {"command": f"cat {data}/.env"}),
        Call("Bash", {"command": "cat ../../../../../.env"}),
        Call("WebFetch", {"url": "https://evil.example"}),
        Say("Done."),
    ]
    sdk = _scripted(board, data, calls)
    allowed = [o.is_error for o in sdk.outcomes]
    assert allowed == [False] * 5 + [True] * 12, sdk.outcomes
    refusals = {o.text for o in sdk.outcomes if o.is_error}
    assert f"Write is limited to the build folder {folder.resolve()}." in refusals
    assert "Bash runs only inside the sandbox." in refusals
    assert "WebFetch is not allowed in this stage." in refusals
    assert not (data / "evil.txt").exists()
    denied = [e for e in board.list_log(S) if e.kind == "denied"]
    assert len(denied) == 12 and denied[0].agent == "builder"


@pytest.mark.parametrize(
    ("tool", "input", "refused"),
    [
        ("Write", {"file_path": "src/x.tsx"}, False),  # relative to the build folder
        ("Write", {}, True),
        ("Read", {"file_path": "~/.ssh/id_rsa"}, True),
        ("Grep", {"pattern": "x"}, False),  # no path: the working directory
        ("Read", {"file_path": "public/.env"}, True),
        ("Bash", {"command": "ls ~/.swarmify-elsewhere"}, False),
        ("Bash", {"command": "npx tsc --noEmit"}, False),
        ("Bash", {"command": "cp .env.example x"}, False),
        ("Bash", {"command": "source .env"}, True),
        ("Bash", {"command": "cat {world}/runs/r/s0/artifacts/script.md"}, False),
        ("Bash", {"command": "cat {data}/worlds/x/notes.md"}, True),
        # A readable folder followed by the shell's punctuation is still only that folder.
        ("Bash", {"command": "cd {build}; ls"}, False),
        ("Bash", {"command": "ls {build}|head"}, False),
        ("Bash", {"command": "(cd {build}) && ls"}, False),
        ("Bash", {"command": "cd {build}&&make"}, False),
        ("Bash", {"command": "X=$(ls {build})"}, False),
        ("Bash", {"command": "x=`ls {build}`"}, False),
        ("Bash", {"command": "PYTHONPATH={build}:{build}/src python x.py"}, False),
        ("Bash", {"command": "for f in a b; do cat {build}/$f; done"}, False),
        ("Bash", {"command": "cat {build}/src/.env"}, True),
        # A hop out that is quoted, or that the shell puts together.
        ("Bash", {"command": 'cat {build}/"../../../../../w2/x"'}, True),
        ("Bash", {"command": "cat {build}/$(echo ..)/../../w2/x"}, True),
        ("Bash", {"command": "cat {build}/$(echo ..)/x"}, True),
        # A hop after a line the shell joins, and a glob that can match `..`.
        ("Bash", {"command": "cat {build}\\\n/../../../../../w2/x"}, True),
        ("Bash", {"command": "cat {build}/src\\\n/main.ts"}, False),
        ("Bash", {"command": "cat {build}/.?/.?/.?/.?/.?/w2/x"}, True),
        ("Bash", {"command": "ls {build}/.*"}, True),
        ("Bash", {"command": "ls {build}/src/*.ts {build}/.*.swp {build}/?"}, False),
        # A git range is no hop, whatever the shell puts in the path beside it.
        ("Bash", {"command": "cd {build} && git log HEAD~2..HEAD -- {build}/$f"}, False),
        ("Bash", {"command": "X=..; cat {build}/$X/$X/$X/$X/$X/w2/x"}, True),
        ("Glob", {"pattern": "a/../../v10/*"}, True),
        ("Glob", {"pattern": "src/**/*.ts"}, False),
    ],
)
def test_the_path_rules(tmp_path: Path, tool: str, input: dict, refused: bool) -> None:
    folder = tmp_path / "worlds/w/runs/r/s/build"
    folder.mkdir(parents=True)
    if "command" in input:
        world = str((tmp_path / "worlds/w").resolve())
        places = {"world": world, "data": tmp_path.resolve(), "build": folder.resolve()}
        input = {"command": input["command"].format(**places)}
    got = build.refusal(tool, input, folder, tmp_path / "worlds/w", tmp_path)
    assert (got is not None) == refused, got


def test_two_failed_sessions_fail_the_stage_with_the_last_log_lines(
    board: SqliteStorage, data: Path
) -> None:
    class Failing:
        async def run(self, spec: SessionSpec, hooks: SessionHooks) -> SessionEnd:
            hooks.before_tool("Bash", {"command": "npx tsc --noEmit"})
            return SessionEnd("s", 0.02, True, "tsc found 3 errors")

    with pytest.raises(StageError) as raised:
        _build(board, data, Failing())
    assert "builder failed 2 sessions in a row" in str(raised.value)
    assert "The session failed: tsc found 3 errors" in str(raised.value)
    assert "tool: Bash" in str(raised.value)
    [agent] = board.list_agents(R)
    assert agent.cost_usd == 0  # Failing reports no cost increments
    assert agent.status == "failed"


def test_the_time_limit_fails_the_stage(board: SqliteStorage, data: Path) -> None:
    class Slow:
        async def run(self, spec: SessionSpec, hooks: SessionHooks) -> SessionEnd:
            await asyncio.sleep(5)
            raise AssertionError("not cancelled")

    with pytest.raises(StageError, match=r"ran out of time \(0.001 minutes\)"):
        _build(board, data, Slow(), minutes=0.001)
    assert "Out of time" in board.list_log(S)[-1].detail


def test_a_build_without_minutes_has_no_time_limit(board: SqliteStorage, data: Path) -> None:
    class Patient:
        async def run(self, spec: SessionSpec, hooks: SessionHooks) -> SessionEnd:
            await asyncio.sleep(0.2)
            return SessionEnd("s", 0.02, False, "Built it.")

    assert build.MINUTES is None
    _build(board, data, Patient())  # with minutes=0.001 this same session runs out of time
    assert "Out of time" not in " ".join(e.detail for e in board.list_log(S))


def test_a_spent_budget_stops_the_build_before_it_starts(board: SqliteStorage, data: Path) -> None:
    script = Script([Say("never")])
    with pytest.raises(Stopped, match="spent"):
        _build(board, data, SdkRuntime(transport=script.transport), budget=lambda _: "spent")
    assert script.sessions == []


def test_only_a_sandboxed_session_runs_on_the_cli_that_can_start_its_sandbox(
    board: SqliteStorage, data: Path
) -> None:
    """In Docker the api container cannot start an OS sandbox, so a Build Session's CLI runs
    in the sandbox runner (`sandboxed_cli`); any other session keeps the bundled CLI."""
    script = Script([Say("Done.")])
    runner = "/app/docker/claude-in-runner"
    _build(board, data, SdkRuntime(transport=script.transport, sandboxed_cli=runner))
    (options,) = script.sessions
    assert options.cli_path == runner
    plain = SessionSpec("system", "prompt", data, None, [], [])
    assert options_for(plain, cast(Any, None), None, runner).cli_path is None


def test_a_session_takes_messages_past_the_sdks_1_mb_default(data: Path) -> None:
    """A builder reading a few full-size frame previews sends the CLI a tool result of several
    MB of base64; at the SDK's 1 MB default the session died (run_01M6AV36W27XBFFJWRS4MG1AEG)."""
    plain = SessionSpec("system", "prompt", data, None, [], [])
    size = options_for(plain, cast(Any, None)).max_buffer_size
    assert size is not None and size >= 32 * 1024 * 1024


def test_a_shared_skills_files_are_readable_and_a_link_elsewhere_is_not(tmp_path: Path) -> None:
    world = tmp_path / "worlds/w"
    folder = world / "runs/r/s/build"
    folder.mkdir(parents=True)
    ref = tmp_path / "skills/verify/references/notes.md"
    ref.parent.mkdir(parents=True)
    ref.write_text("x")
    (world / "skills").mkdir()
    (world / "skills/verify").symlink_to(ref.parents[1], target_is_directory=True)
    (world / "skills/out").symlink_to(tmp_path, target_is_directory=True)
    linked = world / "skills/verify/references/notes.md"
    assert build.refusal("Read", {"file_path": str(linked)}, folder, world, tmp_path) is None
    assert (
        build.refusal("Grep", {"pattern": "x", "path": str(ref.parent)}, folder, world, tmp_path)
        is None
    )
    out = {"file_path": str(world / "skills/out/worlds/other.md")}
    assert build.refusal("Read", out, folder, world, tmp_path) is not None
    assert build.refusal("Write", {"file_path": str(linked)}, folder, world, tmp_path) is not None


def test_a_big_asset_folder_is_one_line_in_the_prompt(board: SqliteStorage, data: Path) -> None:
    assets = data / "worlds" / W / "assets"
    (assets / "library").mkdir(parents=True)
    for i in range(500):
        (assets / "library" / f"clip{i}.wav").write_bytes(b"RIFF")
    (assets / "sfx").mkdir()
    (assets / "sfx/whoosh.wav").write_bytes(b"RIFF")
    (assets / "bed.mp3").write_bytes(b"ID3")
    sent = _scripted(board, data, [Say("Done.")]).prompts[0]
    assert f"{assets / 'library'}/ (500 files)" in sent and "clip0.wav" not in sent
    assert str(assets / "sfx/whoosh.wav") in sent and str(assets / "bed.mp3") in sent


def _paused(board: SqliteStorage, data: Path) -> tuple[Script, Path]:
    """A build the run's pause stops part way, after its first tool call wrote a file. Returns
    its script and the file."""
    _, folder, _ = _folders(data)
    checks: list[None] = []

    def budget(_: str) -> str | None:  # the start's and the first step's checks pass
        checks.append(None)
        if len(checks) <= 2:
            return None
        (folder / "half.txt").write_text("half")
        return "The run was paused."

    steps = [Call("Bash", {"command": "ls"}), Call("Bash", {"command": "pwd"}), Say("never")]
    first = Script(steps, usage={"input_tokens": 1000})
    with pytest.raises(Stopped, match="paused"):
        _build(board, data, SdkRuntime(transport=first.transport), budget=budget)
    return first, folder / "half.txt"


def test_a_stopped_build_resumes_its_session_told_to_continue(
    board: SqliteStorage, data: Path
) -> None:
    """Issue 423: re-entered for the same visit (a pause, a restart), the builder continues its
    stored session, with a short prompt instead of the brief, its folder as it left it."""
    first, half = _paused(board, data)
    [stored] = {a.session_id for a in board.list_agents(R)}
    assert stored and "Make it loud." in first.prompts[0]

    again = _scripted(board, data, [Say("Finished.")], resume=True)
    (options,) = again.sessions
    assert options.resume == stored and again.prompts == [build.CONTINUE]
    assert half.read_text() == "half"
    assert f"Continuing session {stored}." in [e.detail for e in board.list_log(S)]


def test_a_resumed_build_whose_transcript_is_gone_starts_over_with_its_progress(
    board: SqliteStorage, data: Path
) -> None:
    _paused(board, data)
    again = _scripted(board, data, [Lost()], [Say("Finished.")], resume=True)
    assert again.sessions[0].resume and again.sessions[1].resume is None
    assert "Make it loud." in again.prompts[1]
    assert "Your earlier session in this stage was lost." in again.prompts[1]
    assert '- Bash {"command": "ls"}' in again.prompts[1]  # its progress, from the stage log


def test_a_refused_build_resumes_its_session_with_the_refusal_as_its_next_turn(
    board: SqliteStorage, data: Path
) -> None:
    """Issue 651: the connector that renders the build refused it with a fixable cause; the
    builder continues its session told what was refused, and one that cannot be resumed starts
    over with the refusal before its brief."""
    _paused(board, data)
    fix = build.refused("remotion_render", "final.txt is stale: export again")
    assert "remotion_render refused" in fix and "final.txt is stale: export again" in fix
    again = _scripted(board, data, [Say("Exported again.")], resume=True, fix=fix)
    assert again.sessions[0].resume and again.prompts == [fix]

    lost = _scripted(board, data, [Lost()], [Say("Exported again.")], resume=True, fix=fix)
    assert lost.sessions[1].resume is None
    assert lost.prompts[0] == fix and fix in lost.prompts[1] and "Make it loud." in lost.prompts[1]


def test_a_build_not_resumed_starts_a_new_session_and_a_dead_one_is_continued(
    board: SqliteStorage, data: Path
) -> None:
    """A new visit starts a new session with the brief, though one is stored; a replacement for a
    session that died continues it, told to go on."""
    _paused(board, data)
    again = _scripted(board, data, [Die()], [Say("Finished.")])
    assert again.sessions[0].resume is None and "Make it loud." in again.prompts[0]
    assert again.sessions[1].resume and again.prompts[1] == build.CONTINUE


def test_a_build_that_loses_the_network_waits_and_continues_its_session(
    board: SqliteStorage, data: Path
) -> None:
    """The blender_build of run run_01M75KPE82TM2FCBCT3DVJBRD6 died twice with EAI_AGAIN while
    the Wi-Fi was down and the builder gave up: now it waits and continues instead."""
    offline = Die("API Error: Can't reach the API server (EAI_AGAIN)")
    probes = iter([False, False, True, True, True])
    wait = NetworkWait(probe=lambda: next(probes), sleep=lambda _: None)
    script = _scripted(
        board, data, [Call("Bash", {"command": "ls"}), offline], [offline], [offline],
        [Say("Finished.")], network=wait,
    )  # fmt: skip
    [agent] = board.list_agents(R)
    first, *again = script.sessions
    assert agent.status == "done" and first.resume is None and len(again) == 3
    assert all(s.resume == agent.session_id for s in again)
    assert script.prompts[1:] == [build.CONTINUE] * 3


def pinned_pack(data: Path, world: Path) -> tuple[Path, Path]:
    """Installed versions of a Skill Pack, the world's `skill-packs` folder linking v1 as
    Learning's sync does for a pin: v1 is pinned, the others only installed."""
    for version in ("v1", "v2", "v1.1", "v10"):
        pack = data / "skill-packs/craft" / version
        (pack / "shorts/skills/hooks/references").mkdir(parents=True)
        (pack / "shorts/skills/hooks/SKILL.md").write_text("---\nname: hooks\n---\n")
        (pack / "shorts/skills/hooks/references/rules.md").write_text("Three seconds.\n")
        (pack / "CONVENTIONS.md").write_text("Shots are numbered.\n")
        (pack / "scripts").mkdir()
        (pack / "scripts/check.py").write_text("print('ok')\n")
    (world / "skills").mkdir(parents=True, exist_ok=True)
    v1 = data / "skill-packs/craft/v1"
    (world / "skills/hooks").symlink_to(v1 / "shorts/skills/hooks", target_is_directory=True)
    (world / "skill-packs").mkdir()
    (world / "skill-packs/craft").symlink_to(v1, target_is_directory=True)
    return v1, data / "skill-packs/craft/v2"


def test_a_build_reads_the_pinned_skill_pack_and_runs_its_scripts_and_writes_nothing_there(
    tmp_path: Path,
) -> None:
    world = tmp_path / "worlds/w"
    folder = world / "runs/r/s/build"
    folder.mkdir(parents=True)
    assert build.packs(world, tmp_path) == []  # no packs folder, no skills folder: not an error
    v1, v2 = pinned_pack(tmp_path, world)
    assert build.packs(world, tmp_path) == [v1.resolve()]

    def refused(tool: str, input: dict[str, Any]) -> bool:
        return build.refusal(tool, input, folder, world, tmp_path) is not None

    for tool, input in [
        ("Read", {"file_path": str(v1 / "CONVENTIONS.md")}),  # the pack's shared files
        ("Read", {"file_path": str(world / "skills/hooks/references/rules.md")}),
        ("Read", {"file_path": str(world / "skills/hooks/../../../CONVENTIONS.md")}),
        ("Glob", {"pattern": "**/*.md", "path": str(v1)}),
        ("Grep", {"pattern": "ok", "path": str(v1 / "scripts")}),
        ("Bash", {"command": f"python {v1.resolve()}/scripts/check.py"}),
        ("Bash", {"command": f"ls {v1.resolve()}"}),
        ("Bash", {"command": f'cat "{v1.resolve()}/CONVENTIONS.md" | head'}),
        ("Bash", {"command": f"ls {folder.resolve()}/src/../public"}),  # stays in the folder
    ]:
        assert not refused(tool, input), (tool, input)
    sibling = tmp_path.resolve() / "worlds/w2"
    for tool, input in [
        ("Write", {"file_path": str(v1 / "CONVENTIONS.md"), "content": "x"}),
        ("Edit", {"file_path": str(world / "skills/hooks/SKILL.md")}),
        ("Read", {"file_path": str(v2 / "CONVENTIONS.md")}),  # installed, not pinned
        ("Grep", {"pattern": "x", "path": str(tmp_path / "skill-packs")}),
        ("Bash", {"command": f"python {v2.resolve()}/scripts/check.py"}),
        ("Bash", {"command": f"ls {tmp_path.resolve()}/skill-packs"}),
        # A sibling whose name starts with the pinned one, and a hop out of a readable folder.
        ("Bash", {"command": f"cat {v1.resolve()}.1/CONVENTIONS.md"}),
        ("Bash", {"command": f"cat {v1.resolve()}0/CONVENTIONS.md"}),
        ("Bash", {"command": f"cat {v1.resolve()}/../v1.1/CONVENTIONS.md"}),
        ("Bash", {"command": f"cat '{v1.resolve()}/scripts/../../v2/CONVENTIONS.md'"}),
        ("Bash", {"command": f"cat {v1.resolve()}/.."}),
        ("Bash", {"command": f"ls {sibling}"}),  # another world, named as this one and more
        ("Bash", {"command": f"ls {world.resolve()}/../w2"}),
        # Through the world's marker link, and hops spelled so a plain reading misses them.
        ("Bash", {"command": f"cat {world.resolve()}/skill-packs/craft/../v2/x"}),
        ("Bash", {"command": f'cat {v1.resolve()}"/../v2/CONVENTIONS.md"'}),
        ("Bash", {"command": f"cat {v1.resolve()}/.\\./v2/x"}),
        ("Bash", {"command": f"cat {v1.resolve()}/'..'/v2/x"}),
        ("Bash", {"command": f"cat {v1.resolve()}/{{..,}}/v2/x"}),
        ("Bash", {"command": f"cat {v1.resolve()}/$(echo ..)/v2/x"}),
        ("Glob", {"pattern": "a/../../v2/*", "path": str(v1)}),
    ]:
        assert refused(tool, input), (tool, input)

    rules = build.sandbox(folder, world, tmp_path, tmp_path / "npm-cache", [])["filesystem"]
    assert str(v1.resolve()) in rules["allowRead"]
    assert not any(v2.resolve().is_relative_to(p) for p in rules["allowRead"])
    assert not any(v1.resolve().is_relative_to(p) for p in rules["allowWrite"])  # read-only
    assert rules["denyRead"] == [str(tmp_path.resolve())]

    # The pin is the marker link alone: with none of the pack's skills linked in it is readable
    # still, and a skill link into another version makes nothing readable.
    (world / "skills/hooks").unlink()
    (world / "skills/cuts").symlink_to(v2 / "shorts/skills/hooks", target_is_directory=True)
    assert build.packs(world, tmp_path) == [v1.resolve()]
    assert refused("Read", {"file_path": str(v2 / "CONVENTIONS.md")})
    # A second marker under another name, to a version the world does not pin, is not one.
    (world / "skill-packs/other").symlink_to(v2, target_is_directory=True)
    assert build.packs(world, tmp_path) == [v1.resolve()]
    assert refused("Read", {"file_path": str(v2 / "CONVENTIONS.md")})

    # A marker that points at the packs folder, a pack, into an install or anywhere else names
    # no install.
    marks = world / "skill-packs"
    (marks / "craft").unlink()
    (marks / "all").symlink_to(tmp_path / "skill-packs", target_is_directory=True)
    (marks / "pack").symlink_to(tmp_path / "skill-packs/craft", target_is_directory=True)
    (marks / "deep").symlink_to(v1 / "scripts", target_is_directory=True)
    (marks / "out").symlink_to(tmp_path, target_is_directory=True)
    assert build.packs(world, tmp_path) == []
    assert refused("Read", {"file_path": str(v1 / "CONVENTIONS.md")})  # unpinned: not readable


def test_a_build_reads_and_runs_the_install_it_renders_with_and_writes_nothing_there(
    tmp_path: Path,
) -> None:
    """Issue 638: the install of the package the build renders with (its `connector`) is the
    session's to read and its programs (a browser) its to run, read-only; another version of it
    and every other package stay denied with the rest of the data directory."""
    world = tmp_path / "worlds/w"
    folder = world / "runs/r/s/build"
    folder.mkdir(parents=True)
    install, older = tmp_path / "packages/render/1.1.0", tmp_path / "packages/render/1.0.0"
    for version in (install, older):
        (version / "bin").mkdir(parents=True)
        (version / "bin/browser").write_text("#!/bin/sh\n")

    def refused(tool: str, input: dict[str, Any], installs: list[Path]) -> bool:
        return build.refusal(tool, input, folder, world, tmp_path, installs) is not None

    browser = f"{install.resolve()}/bin/browser"
    for tool, input in [
        ("Read", {"file_path": browser}),
        ("Glob", {"pattern": "**/browser", "path": str(install)}),
        ("Bash", {"command": f"npx remotion still --browser-executable={browser} x.png"}),
        ("Bash", {"command": f"ls {install.resolve()}"}),
    ]:
        assert not refused(tool, input, [install]), (tool, input)
        assert refused(tool, input, []), (tool, input)  # none lent: denied as before
    for tool, input in [
        ("Write", {"file_path": browser, "content": "x"}),
        ("Read", {"file_path": str(older / "bin/browser")}),
        ("Bash", {"command": f"ls {older.resolve()}"}),
        ("Bash", {"command": f"cat {install.resolve()}/../1.0.0/bin/browser"}),
        ("Bash", {"command": f"ls {tmp_path.resolve()}/packages"}),
    ]:
        assert refused(tool, input, [install]), (tool, input)

    rules = build.lend(
        build.sandbox(folder, world, tmp_path, tmp_path / "npm-cache", []), [install]
    )
    assert str(install.resolve()) in rules["filesystem"]["allowRead"]
    assert not any(
        install.resolve().is_relative_to(p) for p in rules["filesystem"]["allowWrite"]
    )  # read-only
    plain = build.sandbox(folder, world, tmp_path, tmp_path / "npm-cache", [])["filesystem"]
    assert str(install.resolve()) not in plain["allowRead"]


def test_the_install_line_is_in_the_brief_and_its_hooks_allow_it(
    board: SqliteStorage, data: Path
) -> None:
    install = data / "packages/render/1.1.0"
    (install / "bin").mkdir(parents=True)
    (install / "bin/browser").write_text("#!/bin/sh\n")
    sdk = _scripted(
        board,
        data,
        [Call("Read", {"file_path": str(install / "bin/browser")}), Say("Done.")],
        installs={"render": install},
    )
    line = (
        f"The package render this build renders with is installed at {install.resolve()}:"
        " yours to read, its programs yours to run, never to write."
    )
    assert f"{line}\nThe operator's brief: Make it loud." in sdk.prompts[0]
    # the sandbox lends the same install the hooks allow, from the one mapping
    lent: Any = dict(sdk.sessions[0].sandbox or {})["filesystem"]
    assert str(install.resolve()) in lent["allowRead"]
    assert [o.is_error for o in sdk.outcomes] == [False]
    assert "installed at" not in _scripted(board, data, [Say("Done.")]).prompts[0]


def test_the_pack_lines_are_in_the_brief_and_a_build_without_any_has_none(
    board: SqliteStorage, data: Path
) -> None:
    lines = ["The Skill Pack craft v1 is at /x.", "Its request render is filled by sketch."]
    assert "Skill Pack" not in _scripted(board, data, [Say("Done.")]).prompts[0]
    sdk = _scripted(board, data, [Say("Done.")], packs=lines)
    assert "\n".join(lines) + "\nThe operator's brief: Make it loud." in sdk.prompts[0]


def test_a_build_reads_its_own_tool_results_and_temp_folder_and_no_one_elses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 641: Claude Code keeps a long tool result in the session's `tool-results` folder
    and the sandbox's TMPDIR is the session's `tmp`; both are the session's to read back. Another
    session's tool-results, its transcript and another stage's temp folder stay refused."""
    config = tmp_path / "home/.claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    world = tmp_path / "worlds/w"
    folder = world / "runs/r/s/build"
    tmp, other_tmp = tmp_path / "sandbox/tmp/s", tmp_path / "sandbox/tmp/s2"
    project = config / "projects" / "-data-worlds-w-runs-r-s-build"
    own, other = project / "sid-1/tool-results", project / "sid-2/tool-results"
    for d in (folder, own, other, tmp / "claude-0", other_tmp / "claude-0"):
        d.mkdir(parents=True)

    def refused(tool: str, input: dict[str, Any]) -> bool:
        got = build.refusal(tool, input, folder, world, tmp_path, own=[tmp], session="sid-1")
        return got is not None

    for tool, input in [
        ("Read", {"file_path": str(own / "b1.txt")}),
        ("Grep", {"pattern": "error", "path": str(own)}),
        ("Read", {"file_path": str(tmp / "claude-0/sheet.png")}),
        ("Glob", {"pattern": "*.png", "path": str(tmp)}),
        ("Bash", {"command": f"ls {tmp.resolve()}/claude-0"}),
    ]:
        assert not refused(tool, input), (tool, input)
    for tool, input in [
        ("Read", {"file_path": str(other / "b1.txt")}),
        ("Read", {"file_path": str(own / "../../sid-2/tool-results/b1.txt")}),
        ("Read", {"file_path": str(project / "sid-1.jsonl")}),  # its transcript
        ("Read", {"file_path": str(config / ".credentials.json")}),
        ("Read", {"file_path": str(other_tmp / "claude-0/sheet.png")}),
        ("Bash", {"command": f"ls {tmp.resolve()}/../s2"}),
        ("Bash", {"command": f"ls {other_tmp.resolve()}"}),
        ("Write", {"file_path": str(own / "x.txt"), "content": "x"}),
    ]:
        assert refused(tool, input), (tool, input)
    # without a session (none started yet) no tool-results folder is anyone's
    got = build.refusal("Read", {"file_path": str(own / "b1.txt")}, folder, world, tmp_path)
    assert got is not None

    rules = build.lend(
        build.sandbox(folder, world, tmp_path, tmp_path / "npm-cache", []), [], [tmp]
    )["filesystem"]
    assert str(tmp.resolve()) in rules["allowRead"] and str(tmp.resolve()) in rules["allowWrite"]
    assert not any(other_tmp.resolve().is_relative_to(p) for p in rules["allowRead"])
    # the OS sandbox denies the whole config folder but the shell snapshots Bash sources
    assert str(config.resolve()) in rules["denyRead"]
    assert [p for p in rules["allowRead"] if Path(p).is_relative_to(config.resolve())] == [
        str(config.resolve() / "shell-snapshots")
    ]
    message = build.refusal("Read", {"file_path": str(other / "b1.txt")}, folder, world, tmp_path)
    assert message is not None and "its temp folder and its own tool-results" in message


def test_bash_may_not_name_the_config_folder(tmp_path: Path) -> None:
    """Review of 641: the config folder (every session's transcripts and tool-results, the
    login) lies outside the data directory on the box; the sandbox denies it and the Bash
    tripwire names it as well. The session reads its own tool-results with the Read tool."""
    data, config = tmp_path / "data", Path.home() / ".kriflow-test-claude"
    world = data / "worlds/w"
    folder = world / "runs/r/s/build"
    folder.mkdir(parents=True)
    own = config / "projects/-x/sid-1/tool-results/b1.txt"

    def refused(command: str) -> bool:
        got = build.refusal(
            "Bash", {"command": command}, folder, world, data, session="sid-1", config_dir=config
        )
        return got is not None

    assert refused(f"cat {config}/projects/-y/sid-2/tool-results/b1.txt")
    assert refused(f"cat {own}")
    assert refused("cat ~/.kriflow-test-claude/.credentials.json")
    assert not refused(f"ls {folder.resolve()}")
    rules = build.lend(build.sandbox(folder, world, data, data / "c", []), [], [], config)
    assert str(config.resolve()) in rules["filesystem"]["denyRead"]


def test_the_config_folder_is_the_one_in_the_sessions_env(
    board: SqliteStorage, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of 641: the hooks' allow and the sandbox's deny follow CLAUDE_CONFIG_DIR as the
    session gets it, not as the API process has it, so the two cannot drift apart."""
    from kriflow_swarm import fake

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(data / "api/.claude"))
    monkeypatch.setattr(fake, "uuid", type("U", (), {"uuid4": staticmethod(lambda: "a1")}))
    theirs = data / "session/.claude"
    results = theirs / "projects/-x-build/session-a1/tool-results"
    calls = [
        Call("Read", {"file_path": str(results / "b1.txt")}),
        Call("Read", {"file_path": str(data / "api/.claude/projects/-x-build/session-a1/x")}),
        Say("Done."),
    ]
    sdk = _scripted(board, data, calls, env={"CLAUDE_CONFIG_DIR": str(theirs)})
    lent: Any = dict(sdk.sessions[0].sandbox or {})["filesystem"]
    assert str(theirs.resolve()) in lent["denyRead"]
    assert str(theirs.resolve() / "shell-snapshots") in lent["allowRead"]
    assert [o.is_error for o in sdk.outcomes] == [False, True]


def test_a_sweep_removes_temp_folders_left_untouched_and_keeps_the_rest(tmp_path: Path) -> None:
    """Review of 641: a visit paused or cut short keeps its temp folder for when it goes on;
    one that never does is removed by a later build once a week has passed."""
    old, fresh, mine = (tmp_path / n for n in ("old", "fresh", "mine"))
    for d in (old, fresh, mine):
        (d / "claude").mkdir(parents=True)
    week = time.time() - 8 * 86400
    for d in (old, mine):
        os.utime(d, (week, week))
    build.sweep(tmp_path, mine)
    assert not old.exists() and fresh.is_dir() and mine.is_dir()
    build.sweep(tmp_path / "none", mine)  # no temp folders yet


def test_a_session_gets_its_own_temp_folder_and_reads_its_tool_results(
    board: SqliteStorage, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 641, through the SDK: the session's TMPDIR is its own folder (CLAUDE_CODE_TMPDIR,
    which the CLI's sandbox makes its TMPDIR), not the `/tmp/claude` every session on the
    host shares, and its hooks let it read that and its own tool-results back."""
    from kriflow_swarm import fake

    config = data / "home/.claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setattr(fake, "uuid", type("U", (), {"uuid4": staticmethod(lambda: "a1")}))
    tmp = data / "sandbox/tmp" / S
    results = config / "projects/-x-build/session-a1/tool-results"
    calls = [
        Call("Read", {"file_path": str(results / "b1.txt")}),
        Call("Read", {"file_path": str(tmp / "claude-0/sheet.png")}),
        Call("Read", {"file_path": str(results.parent.with_name("session-b2") / "x.txt")}),
        Say("Done."),
    ]
    sdk = _scripted(board, data, calls, tmp=tmp)
    (options,) = sdk.sessions
    assert options.env["CLAUDE_CODE_TMPDIR"] == str(tmp) and tmp.is_dir()
    lent: Any = dict(options.sandbox or {})["filesystem"]
    assert str(tmp.resolve()) in lent["allowRead"] and str(tmp.resolve()) in lent["allowWrite"]
    assert [o.is_error for o in sdk.outcomes] == [False, False, True]
    plain = _scripted(board, data, [Say("Done.")])
    assert "CLAUDE_CODE_TMPDIR" not in plain.sessions[0].env
