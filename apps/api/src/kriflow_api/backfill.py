"""The backfill of the Result Store (ADR 0038, decision 5) over HTTP at `/api/results/backfill`,
and the `kriflow-backfill` console script that calls it from inside the api container, by hand,
once on the deploy that brings reuse (docs/deployment.md):

    docker compose exec -T -e KRIFLOW_API_TOKEN api kriflow-backfill [--days 30]

It keys the finished stages and the gate answers of every world's runs from the last `days`
days whose files still exist (RunControl.backfill). It never changes a run and is safe to run
again. Signed in as the drain is: the script sends `KRIFLOW_API_TOKEN`, else
`SWARMIFY_API_TOKEN`."""

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter
from pydantic import BaseModel, Field

from kriflow_kernel.settings import setting
from kriflow_runs import Runner
from kriflow_worlds import Worlds

PATH = "/api/results/backfill"
DAYS = 30


class Backfill(BaseModel):
    days: int = Field(default=DAYS, ge=1, le=3650)
    """How far back the runs it keys were started."""


class Backfilled(BaseModel):
    runs: int
    stages: int
    """Stage Results stored."""
    answers: int
    """Standing Answers kept."""


def router(runner: Runner, worlds: Worlds) -> APIRouter:
    api = APIRouter(prefix="/api", tags=["results"])

    @api.post("/results/backfill")
    def backfill(body: Backfill | None = None) -> Backfilled:
        """Key every world's runs from the last `days` days into its Result Store."""
        days = body.days if body else DAYS
        since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        total = {"runs": 0, "stages": 0, "answers": 0}
        for world in worlds.list_all():
            for k, n in runner.backfill(world.id, since).items():
                total[k] += n
        return Backfilled(**total)

    return api


def main(argv: list[str] | None = None) -> None:
    """`kriflow-backfill [--days N]`: prints what it stored as JSON."""
    parser = argparse.ArgumentParser(prog="kriflow-backfill")
    parser.add_argument("--days", type=int, default=DAYS)
    args = parser.parse_args(argv)
    request = urllib.request.Request(
        setting("DRAIN_URL", "http://127.0.0.1:8000") + PATH,
        data=json.dumps({"days": args.days}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if token := setting("API_TOKEN"):
        request.add_header("Authorization", f"Bearer {token}")
    try:
        # ponytail: one request for every world; a store of many months could outlast it
        with urllib.request.urlopen(request, timeout=3600) as response:
            print(response.read().decode())
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f"kriflow-backfill: {exc}")
