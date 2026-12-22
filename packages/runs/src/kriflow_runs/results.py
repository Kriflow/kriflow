"""Result Keys, the Result Store and Standing Answers (Disposable Runs, ADR 0038).

A stage's Result Key hashes everything its result depends on: its type and config (minus the
fields that only gate or show it, `KEY_EXCLUDED`), the identities of what it reads, what the
composition root knows of it (`Facts`: a connector's package and version, an agent stage's
models), the Skill Packs the run recorded for an agent stage, and the note that started this
visit. A connector stage reads its declared inputs; an agent stage, a retro and a gate read
everything before them, so they key on every earlier finished stage's identity.

Files are stored normalized: a text file's run id, stage ids, run folder and frontmatter
`created:` become placeholders, so the same artifact made by two runs is one blob, and filled in
again when a result is laid into another run (the rewrite a Fork does, #672). Files above
`REWRITE_BYTES`, and other binaries, are stored byte for byte; the large ones are hard links.

Phase 1 records only: every finished stage and every person's gate answer. Nothing reads them
back into a run yet. Everything here works from stored rows and files alone, so a backfill can
key old runs.
"""

import hashlib
import json
import os
import re
import shutil
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kriflow_kernel import new_id, scrub
from kriflow_kernel.hashing import canonical, content_hash, file_digest
from kriflow_runs.model import AGAIN, Decision, Run, StageDef, StageResult, StandingAnswer
from kriflow_runs.ports import Storage

KEY_EXCLUDED = frozenset(
    {
        "unattended",
        "labels",
        "budget_usd",
        "budget_warn_usd",
        "max_send_backs",
        "approve",
        "entry",
        "reuse",
        "check",
    }
)
"""Stage config fields that change only how a stage is gated or shown, never what it makes: left
out of every Result Key and gate Content Hash."""

KEEP_PAID = timedelta(days=90)
"""How long a paid result stays after its last use, whatever the cap (decision 8)."""
GRACE = timedelta(hours=1)
"""How old a blob no row names must be before the sweep deletes it: a result being recorded
writes its blobs before its row."""
BIGGEST = 10
"""How many of the biggest results the panel lists."""

# ponytail: files over this size are left as copied (renders, audio); text that names a run
# folder is far smaller. Raise it if a large text file ever needs its paths moved.
REWRITE_BYTES = 4 * 1024 * 1024
HASHES_KEPT = 200_000
"""How many file hashes a process keeps in memory, about 40 MB."""

Assumed = dict[int, StageResult] | None
"""Stages taken as Reused from these results before they are laid in, by index."""

Facts = Callable[[Run, StageDef], dict[str, Any]]
"""(run, stage) to what the composition root knows that a stage's key depends on, read from
other contexts: for a connector stage the package `name`, `version` (its `[cache] epoch` when
it declares one) and its non-secret `settings` listed in `[cache] settings`, plus `cache`, the
called tool's Cache Policy (`pure` or `never`), which is not keyed; for a swarm stage the
`models` it resolves to. Never a Credential or a secret Setup value."""


def no_facts(_run: Run, _stage: StageDef) -> dict[str, Any]:
    return {}


def run_folder(data_dir: Path, run: Run) -> Path:
    return data_dir / "worlds" / run.world_id / "runs" / run.id


def stage_folder(data_dir: Path, run: Run, index: int) -> Path:
    """`<data>/worlds/<world>/runs/<run>/<stage id>`, the folder Memory keeps the stage's notes
    and artifacts in, so the run's record sits together (ADR 0001)."""
    return run_folder(data_dir, run) / run.stages[index].id


def rewrite(data: bytes, pairs: list[tuple[bytes, bytes]]) -> bytes:
    """`data` with each old value replaced by its new one, in order."""
    for old, new in pairs:
        data = data.replace(old, new)
    return data


_FRONT = re.compile(rb"\A---\r?\n.*?^---", re.S | re.M)
_CREATED = re.compile(rb"^(created:[ \t]*[\"']?)[^\"'\r\n]*", re.M)
CREATED = b"{kriflow:created}"


def _placeholders(data_dir: Path, run: Run) -> list[tuple[bytes, bytes]]:
    """The run's own values, each to its placeholder: its folder first (it holds the run id)."""
    pairs = [
        (str(run_folder(data_dir, run)).encode(), b"{kriflow:run_folder}"),
        (run.id.encode(), b"{kriflow:run}"),
    ]
    return pairs + [(s.id.encode(), f"{{kriflow:stage:{s.index}}}".encode()) for s in run.stages]


def normalize(data: bytes, data_dir: Path, run: Run) -> bytes:
    """A text file as the Result Store keeps it: the run's ids, folder and frontmatter
    `created:` as placeholders."""
    data = rewrite(data, _placeholders(data_dir, run))
    front = _FRONT.match(data)
    if front is None:
        return data
    head = _CREATED.sub(lambda m: m.group(1) + CREATED, front.group(0), count=1)
    return head + data[front.end() :]


def denormalize(data: bytes, data_dir: Path, run: Run) -> bytes:
    """A stored text file laid into `run`: its placeholders filled with `run`'s values, and
    `created:` with now."""
    back = [(new, old) for old, new in _placeholders(data_dir, run)]
    return rewrite(data, back).replace(CREATED, datetime.now(UTC).isoformat().encode())


def _text(data: bytes) -> bool:
    try:
        data.decode()
    except UnicodeDecodeError:
        return False
    return True


def keyed(config: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in config.items() if k not in KEY_EXCLUDED}


def answer_of(decision: Decision, data_dir: Path, run: Run) -> dict[str, Any]:
    """A gate answer's fields minus who, when and ids, its paths' run and stage ids as
    placeholders: what a Standing Answer keeps and an answer's hash covers."""
    fields = {
        "kind": decision.kind,
        "choice": decision.choice,
        "note": decision.note,
        "send_back_to": decision.send_back_to,
        "artifact": decision.artifact,
        "publish": decision.publish,
        "artifacts": decision.artifacts,
        "parked": decision.parked,
        "rejected": decision.rejected,
    }
    return json.loads(normalize(canonical(fields), data_dir, run))


def _skip(path: Path) -> bool:
    return any(p in ("node_modules", ".git") for p in path.parts)


class Results:
    """The Result Store of every world under `data_dir`, and its Standing Answers."""

    def __init__(self, storage: Storage, data_dir: Path, facts: Facts = no_facts) -> None:
        self.storage = storage
        self.data_dir = data_dir
        self.facts = facts
        """Set by the composition root."""
        self.paid: Callable[[StageResult], bool] = lambda _result: False
        """Whether a result was made by a tool its package's Manifest marks `paid`; set by the
        composition root. A result that spent money counts as paid either way."""
        self.packs: Callable[[str], dict[str, str]] = lambda _world_id: {}
        """A world's pinned Skill Packs as a swarm stage starting now would load them; set by
        the composition root. A reuse lookup keys a swarm stage with them, as its record will."""
        self._hashes: dict[tuple[str, int, int], str] = {}
        """Blob hashes this process worked out, by path, size and mtime: a stage's key reads
        every earlier stage's files, so without it a run's frames were hashed once per later
        stage (the backfill took an hour)."""

    def blobs(self, world_id: str) -> Path:
        return self.data_dir / "worlds" / world_id / "results" / "blobs"

    # Identities

    def _file(self, file: Path, run: Run) -> tuple[str, bool, bytes | None]:
        """A file's blob hash, whether it is stored raw, and its normalized bytes when not."""
        stat = file.stat()
        if stat.st_size <= REWRITE_BYTES:
            data = file.read_bytes()
            if _text(data):
                data = normalize(data, self.data_dir, run)
                return hashlib.sha256(data).hexdigest(), False, data
            return hashlib.sha256(data).hexdigest(), True, None
        known = self.storage.blob_hash(str(file), stat.st_size, stat.st_mtime_ns)
        if known is None:
            known = file_digest(file).hex()
            self.storage.set_blob_hash(str(file), stat.st_size, stat.st_mtime_ns, known)
        return known, True, None

    def _hash(self, file: Path, run: Run) -> str:
        """`_file`'s blob hash, worked out once per version of the file. A path names one run,
        so its normalized bytes, and the hash, change only when the file does."""
        stat = file.stat()
        seen = (str(file), stat.st_size, stat.st_mtime_ns)
        if (known := self._hashes.get(seen)) is None:
            if len(self._hashes) >= HASHES_KEPT:  # ponytail: drop all, an LRU if it ever matters
                self._hashes.clear()
            known = self._hashes[seen] = self._file(file, run)[0]
        return known

    def _files(self, run: Run, index: int, sub: str = "") -> list[tuple[str, Path]]:
        folder = stage_folder(self.data_dir, run, index) / sub
        if not folder.is_dir():
            return []
        found = [
            (f.relative_to(folder).as_posix(), f)
            for f in folder.rglob("*")
            if f.is_file() and not f.is_symlink() and not _skip(f.relative_to(folder))
        ]
        return sorted(found)

    def result_hash(self, run: Run, index: int, sub: str = "") -> str:
        """The identity of what a stage left in its folder (or its subfolder `sub`): its
        files' paths to blob hashes."""
        found = self._files(run, index, sub)
        return content_hash({rel: self._hash(f, run) for rel, f in found})

    def _answer_hash(self, run: Run, index: int) -> str:
        decided = [d for d in run.decisions if d.stage_index == index]
        if not decided:  # settled with no answer (a closure)
            return content_hash({"settled": index})
        return content_hash(answer_of(decided[-1], self.data_dir, run))

    def _identity(self, run: Run, index: int, assumed: Assumed = None) -> str | None:
        """An earlier finished stage as a later agent stage or gate reads it: a gate by its
        answer, a made and reusable stage (swarm, workflow, a `pure` tool) by its result, a
        stage that always runs (any other tool) by its key, what it was asked. None for one
        that did not finish, or a retro (about the run itself)."""
        if assumed and index in assumed:
            return assumed[index].result_hash
        stage = run.stages[index]
        if stage.status != "done" or stage.type == "retro":
            return None
        if stage.type == "gate":
            return self._answer_hash(run, index)
        if stage.type == "connector":
            definition = StageDef(stage.name, stage.type, stage.config)
            if self.facts(run, definition).get("cache") != "pure":
                return self.stage_key(run, index)[0]
        return self.result_hash(run, index)

    def _earlier(self, run: Run, index: int, assumed: Assumed = None) -> list[Any]:
        given = run_folder(self.data_dir, run) / "given"
        files = sorted(f for f in given.rglob("*") if f.is_file()) if given.is_dir() else []
        ids: list[Any] = [
            {"given": f.relative_to(given).as_posix(), "id": self._hash(f, run)} for f in files
        ]
        for j in range(index):
            if (found := self._identity(run, j, assumed)) is not None:
                ids.append(found)
        return ids

    def _input(self, run: Run, index: int, name: str, assumed: Assumed = None) -> str | None:
        """A declared input's identity: the newest file of that name the run was given or an
        earlier stage left, by its normalized content; a gate's decision.md by its answer. A
        stage `assumed` Reused left its result's files, the newest of all."""
        laid = [
            f["blob"]
            for _, result in sorted((assumed or {}).items())
            for rel, f in result.files.items()
            if Path(rel).name == name
        ]
        if laid:
            return laid[-1]
        folders = [(None, run_folder(self.data_dir, run) / "given")]
        folders += [(j, stage_folder(self.data_dir, run, j)) for j in range(index)]
        found: list[tuple[float, int | None, Path]] = []
        for j, folder in folders:
            if not folder.is_dir():
                continue
            for f in folder.rglob("*"):
                again = name == "decision.md" and re.fullmatch(r"decision-\d+\.md", f.name)
                if f.is_file() and (f.name == name or again):
                    found.append((f.stat().st_mtime, j, f))
        if not found:
            return None
        _, j, file = max(found, key=lambda x: x[0])
        if j is not None and run.stages[j].type == "gate" and file.name.startswith("decision"):
            return self._answer_hash(run, j)
        return self._hash(file, run)

    # Keys

    def key_input(self, run: Run, index: int, assumed: Assumed = None) -> dict[str, Any]:
        """Everything the stage at `index` makes its result from, as its key hashes it,
        scrubbed of every secret the stage or its run holds. `assumed` are stages taken as
        Reused from these results, not yet laid in (a confirm gate looking ahead)."""
        stage = run.stages[index]
        definition = StageDef(stage.name, stage.type, stage.config)
        facts = {k: v for k, v in self.facts(run, definition).items() if k != "cache"}
        made: dict[str, Any] = {
            "type": stage.type,
            "config": keyed(stage.config),
            "facts": facts,
        }
        if stage.type == "connector":
            names = [stage.config.get("input"), *(stage.config.get("inputs") or [])]
            made["inputs"] = {str(n): self._input(run, index, str(n), assumed) for n in names if n}
            source = (stage.config.get("params") or {}).get("from")
            if source:
                origin = next((s.index for s in run.stages[:index] if s.name == source), None)
                made["from"] = (
                    None
                    if origin is None
                    else assumed[origin].result_hash
                    if assumed and origin in assumed
                    else self.result_hash(run, origin)
                )
        else:
            made["earlier"] = self._earlier(run, index, assumed)
        if stage.type == "swarm":
            made["skill_packs"] = run.skill_packs
        cause = run.visit_cause(stage.name)
        made["cause"] = None
        if cause:
            made["cause"] = {"kind": cause.kind, "note": cause.note}
            if cause.kind in ("rerun", AGAIN) and not cause.note:
                made["cause"]["salt"] = cause.at  # Make again: a forced fresh make (ADR 0038)
        return scrub.value(made, stage.id, run.id, run.world_id)

    def stage_key(self, run: Run, index: int) -> tuple[str, dict[str, Any]]:
        """The stage's Result Key and the key input it hashes."""
        made = self.key_input(run, index)
        return content_hash(made), made

    def part_key(self, run: Run, index: int, part: str, **made: Any) -> tuple[str, dict[str, Any]]:
        """The key of one part of a stage, apart from its whole (a build stage's `session` and
        `render`, ADR 0038), and its key input: `made`, scrubbed, its run values placeholders."""
        stage = run.stages[index]
        made = {"part": part, **json.loads(normalize(canonical(made), self.data_dir, run))}
        made = scrub.value(made, stage.id, run.id, run.world_id)
        return content_hash(made), made

    def effect_key(
        self, run: Run, index: int, connector: str, tool: str, sent: dict[str, Any]
    ) -> str:
        """The content-derived Idempotency Key of an outward-effect call (ADR 0038): the world,
        connector, tool, what it sends (a publish's confirmed fields, another tool's params, run
        values as placeholders) and the identities of the stage's declared inputs. The same
        post asked for again, by any run of the world, has the same key, unless a person asked
        for it to be made again (a Rerun with no note, the forced fresh make)."""
        stage = run.stages[index]
        names = [stage.config.get("input"), *(stage.config.get("inputs") or [])]
        cause = run.visit_cause(stage.name)
        made = {
            "world": run.world_id,
            "connector": connector,
            "tool": tool,
            "sent": json.loads(normalize(canonical(sent), self.data_dir, run)),
            "inputs": {str(n): self._input(run, index, str(n)) for n in names if n},
            "again": cause.at if cause and cause.kind == "rerun" and not cause.note else None,
        }
        return content_hash(scrub.value(made, stage.id, run.id, run.world_id))

    def gate_hash(
        self, run: Run, index: int, preview: dict[str, Any] | None = None
    ) -> tuple[str, str]:
        """The gate at `index`'s key and the Content Hash of what it shows: its own config,
        every earlier stage's identity (the files it offers come from them) and, before a
        publish stage, the preview's field values as resolved and the bytes of the files the
        publish stage posts (its declared inputs), whichever stage made them: a render by a
        `never` tool is identified by its ask, and the person saw the video, not the ask."""
        config = keyed(run.stages[index].config)
        shown = {"gate": config, "earlier": self._earlier(run, index), "preview": preview}
        if preview is not None and index + 1 < len(run.stages):
            after = run.stages[index + 1].config
            names = [after.get("input"), *(after.get("inputs") or [])]
            shown["posts"] = {str(n): self._input(run, index + 1, str(n)) for n in names if n}
        content = content_hash(shown)
        return content_hash({"type": "gate", "config": config, "content": content}), content

    # The Result Store

    def record(
        self,
        run: Run,
        index: int,
        spend_usd: float = 0.0,
        keyed: tuple[str, dict[str, Any]] | None = None,
        sub: str = "",
    ) -> StageResult:
        """Store what the finished stage at `index` made under its key: its files as blobs,
        normalized text once, a large file as a hard link to the run's own. `keyed` and `sub`
        store one part of it, its subfolder `sub`, under a key of its own (a build stage's
        session and render, `part_key`)."""
        stage = run.stages[index]
        key, made = keyed or self.stage_key(run, index)
        blobs = self.blobs(run.world_id)
        blobs.mkdir(parents=True, exist_ok=True)
        files: dict[str, dict[str, Any]] = {}
        for rel, file in self._files(run, index, sub):
            blob, raw, data = self._file(file, run)
            size = file.stat().st_size
            files[rel] = {"blob": blob, "size": size, "raw": raw}
            target = blobs / blob
            if target.exists():
                continue
            part = blobs / f".{blob}.{new_id('part')}"
            if data is not None:
                part.write_bytes(data)
            elif size > REWRITE_BYTES:
                _link(file, part)
            else:
                shutil.copyfile(file, part)
            os.replace(part, target)
        now = datetime.now(UTC).isoformat()
        facts = made["facts"]
        result = StageResult(
            run.world_id,
            key,
            stage.type,
            facts.get("name"),
            facts.get("version"),
            files,
            content_hash({rel: f["blob"] for rel, f in files.items()}),
            run.id,
            stage.id,
            spend_usd,
            now,
            now,
            made,
        )
        self.storage.add_result(result)
        return result

    def lookup(self, world_id: str, key: str) -> StageResult | None:
        """The world's result of `key`, only when every blob of it is still there: a missing
        blob makes it a miss, and its row is dropped."""
        found = self.storage.result(world_id, key)
        if found is None:
            return None
        blobs = self.blobs(world_id)
        if all((blobs / f["blob"]).is_file() for f in found.files.values()):
            return found
        self.storage.drop_result(world_id, key)
        return None

    def materialize(self, result: StageResult, run: Run, index: int, sub: str = "") -> None:
        """Lay `result`'s files into the stage folder at `index` of `run` (its subfolder `sub`
        for a part's result): normalized text filled in with `run`'s own values, a large file
        hard-linked, another binary copied."""
        folder = stage_folder(self.data_dir, run, index) / sub
        blobs = self.blobs(result.world_id)
        for rel, f in result.files.items():
            target = folder / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            blob = blobs / f["blob"]
            if not f["raw"]:
                target.write_bytes(denormalize(blob.read_bytes(), self.data_dir, run))
            elif f["size"] > REWRITE_BYTES:
                _link(blob, target)
            else:
                shutil.copyfile(blob, target)
        self.storage.use_result(result.world_id, result.key, datetime.now(UTC).isoformat())

    def _found(self, run: Run, index: int, assumed: Assumed = None) -> StageResult | None:
        """The stored result the stage at `index` would be Reused from: only a stage that opts
        in, a swarm stage or a connector stage whose tool is `pure`. None when it may not be
        Reused or its key has no whole result."""
        stage = run.stages[index]
        if stage.config.get("reuse") is not True:
            return None
        if stage.type == "connector":
            definition = StageDef(stage.name, stage.type, stage.config)
            if self.facts(run, definition).get("cache") != "pure":
                return None
        elif stage.type == "swarm":  # keyed with the packs its record will see once loaded
            run = replace(run, skill_packs={**run.skill_packs, **self.packs(run.world_id)})
        else:
            return None
        return self.lookup(run.world_id, content_hash(self.key_input(run, index, assumed)))

    def reuse(self, run: Run, index: int) -> dict[str, Any] | None:
        """Lay in the stored result of the stage at `index`, when its key has one with every
        blob, and mark the stage Reused: the marker (who made it, its key, when, what it
        spent), else None and nothing is written. The caller rules out a publish."""
        stage = run.stages[index]
        found = self._found(run, index)
        if found is None:
            return None
        self.materialize(found, run, index)
        maker = self.storage.get_run(found.run_id)
        made = next((s for s in maker.stages if s.id == found.stage_id), None) if maker else None
        marker = {
            "run_id": found.run_id,
            "stage_id": found.stage_id,
            "stage_name": made.name if made else stage.name,
            "stage_index": made.index if made else index,
            "key": found.key,
            "made_at": found.created_at,
            "saved_usd": found.spend_usd,
        }
        self.storage.set_reused(run.id, index, marker)
        return marker

    def all_reused(self, run: Run, index: int, plain: Decision) -> bool:
        """Whether every stage after the gate at `index`, up to the next gate, would be Reused
        were the gate answered `plain`: each in turn keyed as if the ones before it were laid
        in. False when there is no such stage."""
        stages = list(run.stages)
        stages[index] = replace(stages[index], status="done")
        run = replace(run, stages=stages, decisions=[*run.decisions, plain])
        assumed: dict[int, StageResult] = {}
        for j in range(index + 1, len(run.stages)):
            if run.stages[j].type == "gate":
                break
            found = self._found(run, j, assumed)
            if found is None:
                return False
            assumed[j] = found
        return bool(assumed)

    # The panel and the sweep (never Standing Answers: they are the owner's record)

    def _sizes(self, world_id: str) -> dict[str, int]:
        """Each stored blob's size by its name."""
        blobs = self.blobs(world_id)
        if not blobs.is_dir():
            return {}
        return {b.name: b.stat().st_size for b in blobs.iterdir() if not b.name.startswith(".")}

    def stats(self, world_id: str) -> dict[str, Any]:
        """The world's Result Store as its settings panel shows it: bytes on disk, how many
        results, and the biggest (a blob shared by results counts in each)."""
        sizes, rows = self._sizes(world_id), self.storage.results(world_id)

        def size(r: StageResult) -> int:
            return sum(sizes.get(b, 0) for b in {f["blob"] for f in r.files.values()})

        biggest = []
        for r in sorted(rows, key=size, reverse=True)[:BIGGEST]:
            made = self.storage.get_run(r.run_id)
            stage = next((s for s in made.stages if s.id == r.stage_id), None) if made else None
            biggest.append(
                {
                    "key": r.key,
                    "stage": stage.name if stage else None,
                    "run_id": r.run_id,
                    "run": made.name if made else None,
                    "package": r.package,
                    "size_bytes": size(r),
                    "spend_usd": r.spend_usd,
                    "created_at": r.created_at,
                    "last_used_at": r.last_used_at,
                }
            )
        return {"size_bytes": sum(sizes.values()), "results": len(rows), "biggest": biggest}

    def clear(self, world_id: str, before: datetime) -> int:
        """Drop the world's results last used before `before` that no unarchived run links,
        then their blobs; answers how many went."""
        linked = self.storage.linked_keys(world_id)
        gone = [
            r.key
            for r in self.storage.results(world_id)
            if r.key not in linked and _at(r.last_used_at) < before
        ]
        for key in gone:
            self.storage.drop_result(world_id, key)
        self._orphans(world_id, datetime.now(UTC))
        return len(gone)

    def sweep(self, world_id: str, now: datetime, cap_bytes: int) -> list[str]:
        """The nightly sweep: keep every result an unarchived run links and every paid one
        used in the last 90 days; drop the least recently used of the rest while the store is
        above `cap_bytes`; delete blobs no row names. Answers the dropped keys."""
        rows, sizes = self.storage.results(world_id), self._sizes(world_id)
        named = Counter(b for r in rows for b in {f["blob"] for f in r.files.values()})
        total = sum(sizes.get(b, 0) for b in named)
        linked = self.storage.linked_keys(world_id)

        def kept(r: StageResult) -> bool:
            paid = r.spend_usd > 0 or self.paid(r)
            return r.key in linked or (paid and now - _at(r.last_used_at) < KEEP_PAID)

        gone = []
        # ponytail: a blob hard-linked to a run's own file frees nothing until that run's file
        # goes too (retention); the cap counts it anyway, so the sweep errs on dropping more.
        for r in sorted((r for r in rows if not kept(r)), key=lambda r: r.last_used_at):
            if total <= cap_bytes:
                break
            self.storage.drop_result(world_id, r.key)
            gone.append(r.key)
            for blob in {f["blob"] for f in r.files.values()}:
                named[blob] -= 1
                if not named[blob]:
                    total -= sizes.get(blob, 0)
        self._orphans(world_id, now)
        return gone

    def _orphans(self, world_id: str, now: datetime) -> None:
        """Delete the blobs no row names, past their GRACE."""
        named = {f["blob"] for r in self.storage.results(world_id) for f in r.files.values()}
        blobs = self.blobs(world_id)
        for blob in blobs.iterdir() if blobs.is_dir() else []:
            if blob.name.startswith(".") or blob.name in named:
                continue
            # ctime: a hard link keeps its source's mtime, but linking or renaming stamps ctime
            if now - datetime.fromtimestamp(blob.stat().st_ctime, UTC) > GRACE:
                blob.unlink(missing_ok=True)

    # Standing Answers

    def record_answer(
        self,
        run: Run,
        index: int,
        decision: Decision,
        preview: dict[str, Any] | None = None,
    ) -> StandingAnswer:
        """Store a person's answer at the gate at `index` of `run` (as it stood while it
        waited) as a Standing Answer of the gate's key and Content Hash. `preview` is what the
        gate showed of the publish stage after it, before any edit."""
        gate_key, content = self.gate_hash(run, index, preview)
        answer = StandingAnswer(
            new_id("sta"),
            run.world_id,
            gate_key,
            content,
            answer_of(decision, self.data_dir, run),
            decision.by,
            decision.decided_at,
            run.id,
            run.stages[index].id,
        )
        self.storage.add_standing_answer(answer)
        return answer

    def standing_answer(self, world_id: str, gate_key: str) -> StandingAnswer | None:
        """The world's latest Standing Answer of the gate key."""
        return self.storage.standing_answer(world_id, gate_key)

    def answer_for(self, answer: StandingAnswer, run: Run) -> dict[str, Any]:
        """A Standing Answer's fields with its placeholders filled in for `run`."""
        back = [(new, old) for old, new in _placeholders(self.data_dir, run)]
        return json.loads(rewrite(canonical(answer.answer), back))


def _at(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _link(source: Path, target: Path) -> None:
    """A hard link, or a copy where the two are on different disks."""
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)
