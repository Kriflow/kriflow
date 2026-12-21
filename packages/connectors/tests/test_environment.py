"""One environment builder per package (#696, spec Disposable Runs section 15) and Preflight
(section 14): every path a package's process starts on gets the same env keys, files params and
sandbox grants, and Preflight fails a run only on an explicit failed check."""

import threading
from pathlib import Path
from typing import Any

import pytest
from test_enable import FIXTURES

import kriflow_connectors
from kriflow_connectors import ConnectorError, Connectors, FakeTransport, Packages
from kriflow_connectors.sandbox import Grants

W, RUN, STAGE = "w1", "run_1", "stage_1"


@pytest.fixture
def echo(
    connectors: Connectors, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> list[Grants]:
    """The echo fixture package enabled in W, and the grants each process it starts is given."""
    Packages(connectors.packages.root, FIXTURES).install("packages/echo")
    connectors.enable(W, "echo", "1.0.0")
    connectors.save_setup(W, "echo", {"api_key": "k"}, {}, "1.0.0")
    transport.calls.clear()  # its Setup test
    seen: list[Grants] = []
    wrap = connectors.packages.sandbox.wrap

    def spy(argv: list[str], cwd: Path | None, grants: Grants, *a: Any, **k: Any) -> Any:
        seen.append(grants)
        return wrap(argv, cwd, grants, *a, **k)

    monkeypatch.setattr(connectors.packages.sandbox, "wrap", spy)
    return seen


def _same(grants: Grants) -> tuple[Any, ...]:
    return (sorted(grants.reads), sorted(grants.writes), sorted(grants.domains), grants.env)


def test_every_path_gets_the_same_env_params_and_grants(
    connectors: Connectors, transport: FakeTransport, echo: list[Grants]
) -> None:
    world = connectors.data_dir / "worlds" / W
    (world / "runs" / RUN / "stage_0").mkdir(parents=True)
    (world / "runs" / RUN / "stage_0" / "line.md").write_text("hi")
    connector = connectors.find(W, "echo")
    assert connector is not None
    config = {"calls": "echo", "input": "line.md", "output": "said.wav", "params": {"loud": True}}
    made = connectors.environment(connector, (RUN, STAGE), config)
    assert made.params == {
        "loud": True,
        "input_path": str(world / "runs" / RUN / "stage_0" / "line.md"),
        "output_path": str(world / "runs" / RUN / STAGE / "artifacts" / "said.wav"),
        "frontmatter": {"world": W, "run": RUN, "stage": STAGE},
        "assets_path": str(world / "assets"),
    }
    # the package asked for these, and gets them on every path
    assert world / "assets" in made.grants.reads and world / "assets/echoes" in made.grants.writes

    # a connector stage's call
    connectors.run_stage(W, RUN, STAGE, {**config, "params": made.params})
    stage_call = transport.calls[-1]
    assert {k: stage_call[2][k] for k in made.params} == made.params
    # a Build Session's lent tools, confined to its stage
    lent = connectors.agent_servers(W, ["echo"], stage=(RUN, STAGE))["echo"]
    assert set(lent["env"]) == set(stage_call[3]) == set(made.env)
    assert _same(echo[0]) == _same(echo[1]) == _same(made.grants)

    # health and Preflight: the world's, with no stage
    connectors.health(connector)
    connectors.preflight(connector)
    health, preflight = transport.calls[-2:]
    assert set(health[3]) == set(preflight[3]) == set(made.env)
    assert health[2] == {}  # the Connectors page check is asked as before
    assert preflight[2] == {"assets_path": str(world / "assets"), "preflight": True}
    alone = connectors.environment(connector).grants
    assert _same(echo[2]) == _same(echo[3]) == _same(alone)
    # the world-wide grants are the stage's less the run's folders
    run = world / "runs" / RUN
    assert sorted(made.grants.reads) == sorted([*alone.reads, run])
    assert sorted(made.grants.writes) == sorted([*alone.writes, run / STAGE])


def test_a_package_asks_its_preflight_tool_and_only_ok_false_fails(
    connectors: Connectors, transport: FakeTransport, echo: list[Grants]
) -> None:
    connector = connectors.find(W, "echo")
    assert connector is not None
    transport.outputs["echo_health"] = [
        {"checks": [{"name": "store", "ok": False, "message": "no soundlib.db"}, {"ok": True}]}
    ]
    failed = connectors.preflight(connector)
    assert [(c.name, c.ok, c.message) for c in failed] == [("store", False, "no soundlib.db")]
    assert transport.calls[-1][1] == "echo_health"  # no `preflight` tool: its health

    named = connector.manifest | {"contract": 5, "preflight": "ready"}
    ready = type(connector)(**{**connector.__dict__, "manifest": named})
    transport.outputs["ready"] = [{"checks": [{"name": "key", "ok": True}]}]
    assert connectors.preflight(ready) == []
    assert transport.calls[-1][1] == "ready"


@pytest.mark.parametrize(
    "answer",
    [
        ConnectorError("unknown tool"),  # erroring
        {"status": "fine"},  # another shape
        {"checks": "nope"},
        {"checks": [{"name": "x"}, {"name": "y", "ok": None}, "z"]},  # no explicit failure
    ],
)
def test_preflight_fails_nothing_unless_a_check_says_ok_false(
    connectors: Connectors, transport: FakeTransport, echo: list[Grants], answer: Any
) -> None:
    connector = connectors.find(W, "echo")
    assert connector is not None
    transport.outputs["echo_health"] = [answer]
    assert connectors.preflight(connector) == []


def test_a_package_without_a_preflight_or_health_tool_is_not_called(
    connectors: Connectors, transport: FakeTransport, echo: list[Grants]
) -> None:
    connector = connectors.find(W, "echo")
    assert connector is not None
    bare = type(connector)(**{**connector.__dict__, "health": None})
    assert connectors.preflight(bare) == []
    assert transport.calls == []


def test_a_passing_preflight_is_kept_per_setup_revision(
    connectors: Connectors, transport: FakeTransport, echo: list[Grants]
) -> None:
    connector = connectors.find(W, "echo")
    assert connector is not None

    def asked() -> int:
        return sum(1 for c in transport.calls if c[1] == "echo_health")

    transport.outputs["echo_health"] = [{"checks": [{"name": "a", "ok": True}]}]

    for _ in range(3):  # a fan-out of Items preflights once
        assert connectors.preflight(connector) == []
    assert asked() == 1
    connectors.save_setup(W, "echo", {"api_key": "other"}, {}, "1.0.0")  # a new revision
    connectors.preflight(connector)
    assert asked() == 2
    # a failing answer is never kept: a fix outside Setup counts at once
    transport.outputs["echo_health"] = [{"checks": [{"name": "a", "ok": False}]}]
    connectors.save_setup(W, "echo", {"api_key": "third"}, {}, "1.0.0")
    connectors.preflight(connector)
    connectors.preflight(connector)
    assert asked() == 4


def test_a_preflight_that_outlasts_its_time_fails_nothing(
    connectors: Connectors,
    transport: FakeTransport,
    echo: list[Grants],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kriflow_connectors, "PREFLIGHT_SECONDS", 0.05)
    hung = threading.Event()

    def slow(_args: dict[str, Any]) -> dict[str, Any]:
        hung.wait(5)
        return {}

    transport.outputs["echo_health"] = [slow]
    connector = connectors.find(W, "echo")
    assert connector is not None
    assert connectors.preflight(connector) == []
    hung.set()
