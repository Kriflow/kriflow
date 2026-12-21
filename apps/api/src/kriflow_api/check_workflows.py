"""Check Workflows (ADR 0038): start them over HTTP at `/api/checks`, and the `kriflow-check`
console script that calls it from inside the api container, which tools/deploy.py runs after
the new api answers. A Default List release starts the checks that call the released packages
when the api launches. Signed in as the drain is: the script sends `KRIFLOW_API_TOKEN`, else
`SWARMIFY_API_TOKEN`."""

import logging
import sys
import urllib.error
import urllib.request
from collections.abc import Collection

from fastapi import APIRouter
from pydantic import BaseModel

from kriflow_api import runs
from kriflow_kernel.settings import setting
from kriflow_runs import Runner
from kriflow_workflows import Workflows
from kriflow_worlds import Worlds

PATH = "/api/checks"
log = logging.getLogger(__name__)


class StartChecks(BaseModel):
    packages: list[str] | None = None
    """Only the checks whose current version calls one of these packages; every check when
    left out."""


class Started(BaseModel):
    runs: list[str]


def start_checks(
    runner: Runner,
    worlds: Worlds,
    workflows: Workflows,
    packages: Collection[str] | None = None,
) -> list[str]:
    """Start a run of the current version of every Check Workflow of every world (those
    calling one of `packages`, when given), but one a run of it is still live. One that does
    not start is logged; the others still do. Answers the runs started."""
    started: list[str] = []
    pin = runs.pinner(workflows)
    for world in worlds.list_all():
        live = {
            r.workflow_id for i in runner.storage.active_run_ids(world.id) if (r := runner.get(i))
        }
        for workflow in workflows.list_all(world.id, archived=False):
            version = workflows.version(workflow.id, workflow.current_version)
            if version is None or not version.model.check or workflow.id in live:
                continue
            if packages is not None and not set(version.packages) & set(packages):
                continue
            try:
                started.append(runs.start_pinned(runner, pin(workflow.id)).id)
            except Exception:
                log.exception("the check %s of %s did not start", workflow.name, world.id)
    return started


def router(runner: Runner, worlds: Worlds, workflows: Workflows) -> APIRouter:
    api = APIRouter(prefix="/api", tags=["runs"])

    @api.post("/checks")
    def start(body: StartChecks | None = None) -> Started:
        """Start the Check Workflows, as a deploy does once the new api answers."""
        packages = body.packages if body else None
        return Started(runs=start_checks(runner, worlds, workflows, packages))

    return api


def main(argv: list[str] | None = None) -> None:
    """`kriflow-check`: starts every world's Check Workflows, printing the runs as JSON."""
    del argv
    request = urllib.request.Request(
        setting("DRAIN_URL", "http://127.0.0.1:8000") + PATH,
        data=b"{}",
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if token := setting("API_TOKEN"):
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            print(response.read().decode())
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f"kriflow-check: {exc}")
