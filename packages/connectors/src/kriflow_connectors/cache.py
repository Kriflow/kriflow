"""What a package's Manifest says about reusing its tools' results (package contract 5, ADR 0038):
each tool's Cache Policy, the identity its Result Keys use, its outward-effect and paid tools,
the world folders and Settings that join a key, and its Preflight tool. A package below
contract 5 declares none of it: every tool is `never`, its keys use its version."""

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from kriflow_connectors import safefile

CONTRACT = 5
"""The Package Contract that added all of this."""
FIELDS = ("reads", "settings", "epoch", "session_epoch", "effect", "paid")
"""The keys of `[cache]` that are not a tool's Cache Policy."""


def _cache(manifest: dict[str, Any]) -> dict[str, Any]:
    return manifest.get("cache", {}) if manifest.get("contract", 1) >= CONTRACT else {}


def policy(manifest: dict[str, Any], tool: str) -> Literal["pure", "never"]:
    """`pure` when the tool's result may be Reused, else `never` (the default)."""
    if tool in FIELDS or effect(manifest, tool):
        return "never"
    return "pure" if _cache(manifest).get(tool) == "pure" else "never"


def key_identity(manifest: dict[str, Any]) -> str:
    """The version a Result Key names the package by: its `epoch`, else its version."""
    return str(_cache(manifest).get("epoch", manifest["version"]))


def session_identity(manifest: dict[str, Any]) -> str:
    """The version a Build Session's key names the package by: its `session_epoch`, else
    key_identity."""
    return str(_cache(manifest).get("session_epoch", key_identity(manifest)))


def effect(manifest: dict[str, Any], tool: str) -> bool:
    """Whether the tool has an outward effect: never Reused, run under a content-derived
    Idempotency Key."""
    return tool in _cache(manifest).get("effect", [])


def paid(manifest: dict[str, Any], tool: str) -> bool:
    """Whether the tool spends money: its results are kept longer."""
    return tool in _cache(manifest).get("paid", [])


def reads(manifest: dict[str, Any]) -> list[str]:
    """The world asset folders its pure tools read; their fingerprints join the key."""
    return list(_cache(manifest).get("reads", []))


def settings(manifest: dict[str, Any]) -> list[str]:
    """The non-secret Setup keys that change its output; their values join the key."""
    return list(_cache(manifest).get("settings", []))


def preflight(manifest: dict[str, Any]) -> str | None:
    """The tool the core calls at run start, or None (its `health` is called then)."""
    return manifest.get("preflight") if manifest.get("contract", 1) >= CONTRACT else None


def pure_writes(world: Path, output: Path, call: Callable[[], object]) -> list[str]:
    """The package test kit's check of a `pure` tool: runs `call` and answers every file under
    `world` (the world's folder: its runs, assets and Owned Folders) it wrote, changed or
    removed outside the stage's own folder (the folder holding `artifacts/<output>`, whose
    files the Result Store records whole), relative to `world` and sorted. Empty when the tool
    kept the rules of a pure tool."""
    stage = output.parent.parent.relative_to(world)

    def snapshot() -> dict[Path, tuple[int, int]]:
        found = {}
        for rel in safefile.files(world):
            if not rel.is_relative_to(stage):
                info = (world / rel).stat()
                found[rel] = (info.st_mtime_ns, info.st_size)
        return found

    before = snapshot()
    call()
    after = snapshot()
    return sorted(str(p) for p in before.keys() | after.keys() if before.get(p) != after.get(p))
