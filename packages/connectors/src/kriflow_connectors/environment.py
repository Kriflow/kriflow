"""What a package's process is given for a (package version, world, run, stage): its environment,
the files params its call takes and its sandbox grants (spec Disposable Runs, section 15). One
builder, `Connectors.environment`, makes all three for every path: a connector stage's call, a
Build Session's lent tools and its render, `health` and Preflight. This module holds the parts
that need no registry: the run-owned files params."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kriflow_connectors.model import ConnectorError
from kriflow_connectors.sandbox import Grants

FILES = ("input_path", "input_paths", "output_path", "frontmatter", "assets_path")
"""The params the run sets on a call, never the workflow."""


@dataclass
class Environment:
    env: dict[str, str]
    """The process environment: its Setup values, and for a process the box starts, where the
    world's assets are (`SWARMIFY_ASSETS`)."""
    params: dict[str, Any]
    """The run-owned files params (`FILES`) its call takes."""
    grants: Grants
    """What its sandbox lets it use (`Connectors.grants`)."""


def run_file(world: Path, run_id: str, name: str) -> Path:
    """The newest file called `name` any stage of the run left, for a stage's `input`."""
    if Path(name).name != name or name in ("", ".", ".."):
        raise ConnectorError(f"input must be a bare file name, got '{name}'")
    found = [p for p in (world / "runs" / run_id).rglob(name) if p.is_file()]
    if name == "decision.md":  # a gate answered again writes decision-<n>.md beside it
        again = (world / "runs" / run_id).rglob("decision-*.md")
        found += [p for p in again if p.is_file() and p.stem.removeprefix("decision-").isdigit()]
    if not found:
        raise ConnectorError(f"no earlier stage of this run left a file named '{name}'")
    return max(found, key=lambda p: p.stat().st_mtime)


def files(
    world: Path,
    world_id: str,
    stage: tuple[str, str] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A call's params with the run-owned files params added. `output` lands in the stage's
    `artifacts/` (created for it), `input` is the newest run file of that name (`run_file`), as
    is each of `inputs` (`input_paths`, in order), `assets_path` is the world's read-only assets
    folder, and the frontmatter a sidecar needs rides along. Without a stage (`health`,
    Preflight) only `assets_path`. Workflow YAML is Planner-authored, so a path in `output` or a
    run-owned key in `params` is refused."""
    config = config or {}
    params = dict(config.get("params") or {})
    for key in FILES:
        if key in params:
            raise ConnectorError(f"params.{key} is set by the run, not the workflow")
    if stage is not None:
        run_id, stage_id = stage
        output = str(config.get("output") or "")
        if output and (Path(output).name != output or output in (".", "..")):
            raise ConnectorError(f"output must be a bare file name, got '{output}'")
        if config.get("input"):
            params["input_path"] = str(run_file(world, run_id, str(config["input"])))
        if config.get("inputs"):
            params["input_paths"] = [str(run_file(world, run_id, str(n))) for n in config["inputs"]]
        if output:
            out = world / "runs" / run_id / stage_id / "artifacts" / output
            out.parent.mkdir(parents=True, exist_ok=True)
            params["output_path"] = str(out)
        params["frontmatter"] = {"world": world_id, "run": run_id, "stage": stage_id}
    assets = world / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    params["assets_path"] = str(assets)
    return params
