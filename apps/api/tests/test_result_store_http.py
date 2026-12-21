"""The Result Store panel over HTTP and its upkeep sweep (kriflow#701, ADR 0038): size, count,
the biggest results, "Clear results older than", and each world's cap from its settings."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from kriflow_api import upkeep
from kriflow_api.main import create_app, migrated_db, world_service
from kriflow_runs import Results, SqliteStorage, StageResult

OLD = "2026-01-01T00:00:00+00:00"


def seed(root: Path, world_id: str, key: str, data: bytes) -> Path:
    """A result no run links, last used long ago, with one blob."""
    results = Results(SqliteStorage(migrated_db(root)), root)
    blob = results.blobs(world_id) / key
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(data)
    files = {"artifacts/take.wav": {"blob": key, "size": len(data), "raw": True}}
    row = StageResult(
        world_id, key, "connector", "eleven", "1.0.0", files, key, "run_gone", "stage_x", 0.0,
        OLD, OLD, {},
    )  # fmt: skip
    results.storage.add_result(row)
    return blob


def test_the_panel_shows_the_store_and_clear_older_than_drops_unlinked_results(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path, retro=False)) as client:
        world = client.post("/api/worlds", json={"name": "Shorts"}).json()["id"]
        empty = client.get(f"/api/worlds/{world}/results").json()
        assert empty == {"size_bytes": 0, "results": 0, "biggest": [], "cleared": None}
        blob = seed(tmp_path, world, "a" * 64, b"take" * 100)

        shown = client.get(f"/api/worlds/{world}/results").json()
        assert (shown["size_bytes"], shown["results"]) == (400, 1)
        assert shown["biggest"][0]["package"] == "eleven"

        kept = client.post(f"/api/worlds/{world}/results/clear", json={"older_than_days": 3650})
        assert kept.json()["cleared"] == 0
        cleared = client.post(f"/api/worlds/{world}/results/clear", json={"older_than_days": 30})
        assert (cleared.json()["cleared"], cleared.json()["results"]) == (1, 0)
        assert blob.exists()  # still inside its grace; the next sweep deletes it
        assert client.get("/api/worlds/nope/results").status_code == 404

        capped = client.patch(f"/api/worlds/{world}", json={"result_store_gb": 2})
        assert capped.json()["result_store_gb"] == 2
        assert client.patch(f"/api/worlds/{world}", json={"result_store_gb": 0}).status_code == 422


def test_upkeep_sweeps_every_world_under_its_cap(tmp_path: Path) -> None:
    worlds = world_service(tmp_path)
    world = worlds.create("Shorts").id
    blob = seed(tmp_path, world, "b" * 64, b"x")
    results = Results(SqliteStorage(migrated_db(tmp_path)), tmp_path)
    later = datetime.now(UTC) + timedelta(hours=2)
    assert upkeep.sweep_results(worlds, results, later) == []  # far under 50 GB
    results.storage.drop_result(world, "b" * 64)
    upkeep.sweep_results(worlds, results, later)
    assert not blob.exists()  # no row names it
