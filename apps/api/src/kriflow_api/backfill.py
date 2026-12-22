"""The backfill of the Result Store (ADR 0038, decision 5) over HTTP at `/api/results/backfill`,
and the `kriflow-backfill` console script that calls it from inside the api container, by hand,
once on the deploy that brings reuse (docs/deployment.md):

    docker compose exec -T -e KRIFLOW_API_TOKEN api kriflow-backfill [--days 30]

It keys the finished stages and the gate answers of every world's runs from the last `days`
days whose files still exist (RunControl.backfill). It never changes a run and is safe to run
again. A POST starts it in the api, or answers the one under way, and a GET reads it, as the
drain does: on a big store it takes longer than a request should wait. The script starts it,
polls until it is done and prints its summary; stopped, it picks the same job up when run
again. Signed in as the drain is: the script sends `KRIFLOW_API_TOKEN`, else
`SWARMIFY_API_TOKEN`."""

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from kriflow_kernel.settings import setting
from kriflow_runs import Runner
from kriflow_worlds import Worlds

PATH = "/api/results/backfill"
DAYS = 30
POLL_SECONDS = 5.0


class Backfill(BaseModel):
    days: int = Field(default=DAYS, ge=1, le=3650)
    """How far back the runs it keys were started."""


class Backfilled(BaseModel):
    state: Literal["idle", "running", "done", "failed"] = "idle"
    """idle: none since the api started."""
    days: int = DAYS
    worlds: int = 0
    """Worlds keyed so far."""
    runs: int = 0
    stages: int = 0
    """Stage Results stored."""
    answers: int = 0
    """Standing Answers kept."""
    started_at: str | None = None
    ended_at: str | None = None
    error: str | None = None


def router(runner: Runner, worlds: Worlds) -> APIRouter:
    api = APIRouter(prefix="/api", tags=["results"])
    job = Backfilled()
    lock = threading.Lock()

    def work(days: int) -> None:
        nonlocal job
        since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        try:
            for world in worlds.list_all():
                counts = runner.backfill(world.id, since)
                with lock:
                    job = job.model_copy(
                        update={
                            "worlds": job.worlds + 1,
                            **{k: getattr(job, k) + n for k, n in counts.items()},
                        }
                    )
            done: dict[str, str | None] = {"state": "done"}
        except Exception as exc:  # the summary says why; a rerun keys what is left
            done = {"state": "failed", "error": f"{type(exc).__name__}: {exc}"}
        with lock:
            job = job.model_copy(update={**done, "ended_at": datetime.now(UTC).isoformat()})

    @api.get("/results/backfill")
    def read() -> Backfilled:
        """The backfill under way, or the last one since the api started."""
        return job

    @api.post("/results/backfill")
    def start(body: Backfill | None = None) -> Backfilled:
        """Key every world's runs from the last `days` days into its Result Store, in the
        background. A backfill under way is answered as it is, whatever `days`."""
        nonlocal job
        days = body.days if body else DAYS
        with lock:
            if job.state == "running":
                return job
            now = datetime.now(UTC).isoformat()
            job = Backfilled(state="running", days=days, started_at=now)
            threading.Thread(target=work, args=(days,), name="backfill", daemon=True).start()
            return job

    return api


def _call(method: str, body: dict[str, int] | None = None) -> Backfilled:
    request = urllib.request.Request(
        setting("DRAIN_URL", "http://127.0.0.1:8000") + PATH,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    if token := setting("API_TOKEN"):
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=60) as response:
        return Backfilled.model_validate_json(response.read())


def main(argv: list[str] | None = None, poll: float = POLL_SECONDS) -> None:
    """`kriflow-backfill [--days N]`: starts the backfill (or joins the one under way), shows
    its progress on stderr and prints its summary as JSON when it is done."""
    parser = argparse.ArgumentParser(prog="kriflow-backfill")
    parser.add_argument("--days", type=int, default=DAYS)
    args = parser.parse_args(argv)
    try:
        job = _call("POST", {"days": args.days})
        while job.state == "running":
            print(
                f"kriflow-backfill: {job.worlds} worlds, {job.runs} runs, {job.stages} stages,"
                f" {job.answers} answers so far",
                file=sys.stderr,
            )
            time.sleep(poll)
            job = _call("GET")
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f"kriflow-backfill: {exc} (a backfill under way goes on; run again to follow it)")
    print(job.model_dump_json())
    if job.state != "done":
        sys.exit(f"kriflow-backfill: {job.state}: {job.error or 'the api restarted; run it again'}")
