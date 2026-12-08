"""World Lists (issue 539): named, world-wide lists of Entries that any workflow of a world adds
to, reads and moves through the statuses the world declares.

Core knows no meaning beyond the rules here: a key is unique per list (adding it again returns
the existing Entry unchanged), a status must be declared, fields stay small. Every add and change
is an event in the world stream, which is also the Entry's history. One class serves the HTTP
API, MCP and the `lists` Agent Tool alike.
"""

import builtins
import dataclasses
import json
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from kriflow_kernel import Event
from kriflow_kernel.events import append
from kriflow_kernel.sqlite import connect

MAX_FIELDS = 4000
"""The most an Entry's fields may take as JSON, in characters: small facts, not content (the
content is the Entry's file)."""
MAX_TITLE, MAX_KEY = 300, 500
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
"""A list's or a status's name."""
FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
"""A field name a filter or an order may use."""
COST = "cost_usd"
"""The field holding what the runs that worked an Entry spent, added as each one ends."""
ORDERS = ("score", "time")
"""What an order may name besides a numeric field; a leading `-` makes it descending."""
FAILURES, FAILURE, UNFINISHED = "failures", "failure", "unfinished"
"""The fields a run that ended without finishing leaves on an Entry it worked (issue 652): how
many such runs failed it, the last one's reason, and which fields an unfinished run wrote."""
POSTED = "posted"
"""Where a run's posts went (issue 656): `links` (platform to URL) and `public` (platform to
whether the post went out for everyone, None when its connector does not say)."""
PARKED = "parked"
"""The status a list parks a failing Entry in when it declares one and names no other."""
SHOWN = "coalesce(working, status)"
"""An Entry's status as it shows: the working status of the run holding it, else its own."""


class Held(ValueError):
    """Refused: a run that has not ended holds the Entry."""


@dataclass(frozen=True)
class WorldList:
    """A list as the world declared it. `statuses` keeps its order: the first is where an added
    Entry starts unless the adder names another."""

    world_id: str
    name: str
    statuses: list[str]
    done: list[str]
    rejected: list[str]
    review: list[str]
    """Statuses whose Entries wait for a person: while any do, Needs you says so."""
    created_at: str
    updated_at: str
    published: str | None = None
    """Where an Entry goes when the run holding it publishes; None leaves it where it is."""
    working: list[str] = dataclasses.field(default_factory=list)
    """Statuses that only say a run works on the Entry: shown while a live run holds it, never
    stored (issue 652)."""
    parked: str | None = None
    """Where an Entry goes once `max_failures` runs failed it; None leaves it in its queue,
    where no claim takes it any more."""
    max_failures: int = 2
    """How many failed runs an Entry takes before it is parked."""


@dataclass(frozen=True)
class Entry:
    list: str
    key: str
    title: str
    status: str
    score: float | None
    fields: dict[str, Any]
    file: str | None
    """The Entry's content, a path in the world folder."""
    claimed_by: str | None
    """The run holding it now, None when free."""
    runs: builtins.list[str]  # `list` is the field above
    """Every run that held it, oldest first."""
    created_at: str
    updated_at: str
    real_status: str = ""
    """The status it keeps, shown again once no run holds it; `status` is what shows now."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _names(kind: str, values: list[str]) -> list[str]:
    for v in values:
        if not NAME.match(v):
            raise ValueError(f"{kind} {v!r}: use lowercase letters, digits, - and _ (up to 64)")
    if len(set(values)) != len(values):
        raise ValueError(f"{kind}s repeat a name")
    return values


def _field(name: str) -> str:
    if not FIELD.match(name):
        raise ValueError(f"field {name!r}: use letters, digits and _")
    return name


def _fields(fields: dict[str, Any]) -> str:
    for name in fields:
        _field(name)
    text = json.dumps(fields, sort_keys=True)
    if len(text) > MAX_FIELDS:
        raise ValueError(
            f"fields take {len(text)} characters as JSON, over {MAX_FIELDS}: keep them small"
            " and put the rest in the Entry's file"
        )
    return text


def _score(score: Any) -> float | None:
    """A score as a finite number, or None. Refuses text and bools, which SQLite would store
    as they are and rank above every number."""
    if score is None:
        return None
    if isinstance(score, bool):
        raise ValueError("a score is a number")
    try:
        value = float(score)
    except (TypeError, ValueError):
        raise ValueError(f"a score is a number, not {score!r}") from None
    if not math.isfinite(value):
        raise ValueError("a score is a finite number")
    return value


def _file(file: str | None) -> str | None:
    if not file:
        return None
    path = PurePosixPath(file)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"file {file!r} must be a path inside the world folder")
    return str(path)


def _entry(row: sqlite3.Row) -> Entry:
    return Entry(
        row["list"],
        row["key"],
        row["title"],
        row["working"] or row["status"],
        row["score"],
        json.loads(row["fields"]),
        row["file"],
        row["claimed_by"],
        json.loads(row["runs"]),
        row["created_at"],
        row["updated_at"],
        row["status"],
    )


def _list(row: sqlite3.Row) -> WorldList:
    return WorldList(
        row["world_id"],
        row["name"],
        json.loads(row["statuses"]),
        json.loads(row["done"]),
        json.loads(row["rejected"]),
        json.loads(row["review"]),
        row["created_at"],
        row["updated_at"],
        row["published"],
        json.loads(row["working"]),
        row["parked"],
        row["max_failures"],
    )


def order_by(order: str) -> tuple[str, tuple[Any, ...]]:
    """The SQL ORDER BY of `order`: score, time (when added) or a numeric field, descending with
    a leading `-`. Entries without the value, or whose field is not a number, come last; ties go
    oldest first."""
    desc = order.startswith("-")
    name = order.removeprefix("-")
    if name == "score":
        column, args = "score", ()
    elif name == "time":
        column, args = "created_at", ()
    elif FIELD.match(name):
        column = (
            "CASE WHEN json_type(fields, ?) IN ('integer', 'real') THEN json_extract(fields, ?) END"
        )
        args = (f"$.{name}",) * 2
    else:
        raise ValueError(f"order {order!r}: name score, time or a field, with - for descending")
    way = "DESC" if desc else "ASC"
    return f"({column}) IS NULL, ({column}) {way}, created_at, key", args * 2


class WorldLists:
    """The World Lists of every world, on SQLite. Raises KeyError for an unknown list or Entry
    and ValueError for anything the rules refuse. `by` is who acted (a person, an agent or a
    run) and `run_id` the run an agent acted in, both recorded on the event."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _conn(self) -> closing[sqlite3.Connection]:
        return closing(connect(self.path))

    def declare(
        self,
        world_id: str,
        name: str,
        statuses: list[str],
        done: list[str] | None = None,
        rejected: list[str] | None = None,
        by: str = "operator",
        review: list[str] | None = None,
        published: str | None = None,
        working: list[str] | None = None,
        parked: str | None = None,
        max_failures: int = 2,
    ) -> WorldList:
        """Declare a list, or declare it again with new statuses. Refused when `done`,
        `rejected`, `review`, `published`, `working` or `parked` names an undeclared status, a
        working status is also one an Entry keeps, or a status some Entry is in would go.
        `parked` defaults to a declared `parked` status."""
        _names("list", [name])
        statuses, done, rejected = _names("status", statuses), done or [], rejected or []
        review, working = review or [], working or []
        if parked is None and PARKED in statuses and PARKED not in working:
            parked = PARKED
        if not statuses:
            raise ValueError("a list declares at least one status")
        named = [*done, *rejected, *review, *working, *filter(None, [published, parked])]
        if stray := [s for s in named if s not in statuses]:
            raise ValueError(
                "done, rejected, review, working, parked and published must be declared"
                " statuses: " + ", ".join(stray)
            )
        kept = [*done, *rejected, *review, *filter(None, [published, parked])]
        if both := sorted(set(working) & set(kept)):
            raise ValueError(
                f"{', '.join(both)}: a working status only shows while a run works on an Entry,"
                " so it cannot be one an Entry keeps"
            )
        if isinstance(max_failures, bool) or not 1 <= max_failures <= 100:
            raise ValueError("max_failures is a whole number from 1 to 100")
        now = _now()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            used = {
                r[0]
                for r in conn.execute(
                    "SELECT status FROM list_entries WHERE world_id = ? AND list = ?"
                    " UNION SELECT working FROM list_entries WHERE world_id = ? AND list = ?"
                    " AND working IS NOT NULL",
                    (world_id, name) * 2,
                )
            }
            if gone := sorted(used - set(statuses)):
                conn.execute("ROLLBACK")
                raise ValueError(f"Entries of {name} are in {', '.join(gone)}: keep those statuses")
            conn.execute(
                "INSERT INTO world_lists (world_id, name, statuses, done, rejected, review,"
                " created_at, updated_at, published, working, parked, max_failures)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (world_id, name) DO UPDATE SET statuses = excluded.statuses,"
                " done = excluded.done, rejected = excluded.rejected, review = excluded.review,"
                " published = excluded.published, working = excluded.working,"
                " parked = excluded.parked, max_failures = excluded.max_failures,"
                " updated_at = excluded.updated_at",
                (
                    world_id,
                    name,
                    *map(json.dumps, (statuses, done, rejected, review)),
                    now,
                    now,
                    published,
                    json.dumps(working),
                    parked,
                    max_failures,
                ),
            )
            payload = {
                "list": name,
                "statuses": statuses,
                "done": done,
                "rejected": rejected,
                "review": review,
                "published": published,
                "working": working,
                "parked": parked,
                "max_failures": max_failures,
            }
            append(
                conn, Event.new("list.declared", world_id=world_id, payload={**payload, "by": by})
            )
            conn.execute("COMMIT")
        return self.get_list(world_id, name)

    def lists(self, world_id: str) -> list[WorldList]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM world_lists WHERE world_id = ? ORDER BY name", (world_id,)
            ).fetchall()
        return [_list(r) for r in rows]

    def get_list(self, world_id: str, name: str) -> WorldList:
        with self._conn() as conn:
            return self._declared(conn, world_id, name)

    @staticmethod
    def _declared(conn: sqlite3.Connection, world_id: str, name: str) -> WorldList:
        row = conn.execute(
            "SELECT * FROM world_lists WHERE world_id = ? AND name = ?", (world_id, name)
        ).fetchone()
        if row is None:
            raise KeyError(f"no list {name!r} in this world")
        return _list(row)

    @staticmethod
    def _status(declared: WorldList, status: str) -> str:
        if status not in declared.statuses:
            raise ValueError(
                f"{status!r} is not a status of {declared.name}: {', '.join(declared.statuses)}"
            )
        return status

    @staticmethod
    def _kept(declared: WorldList, status: str) -> None:
        """Refuse storing a working status: it shows only while a run holds the Entry."""
        if status in declared.working:
            raise ValueError(
                f"{status!r} shows only while a run works on it: the run holding the Entry"
                f" shows it, nobody stores it"
            )

    def add(
        self,
        world_id: str,
        name: str,
        key: str,
        title: str,
        *,
        status: str | None = None,
        score: float | None = None,
        fields: dict[str, Any] | None = None,
        file: str | None = None,
        by: str = "operator",
        run_id: str | None = None,
    ) -> tuple[Entry, bool]:
        """Add an Entry, in `status` or else the list's first. A key already in the list returns
        that Entry unchanged and False: re-running a stage is safe."""
        key, title = key.strip(), " ".join(title.split())
        if not key or len(key) > MAX_KEY:
            raise ValueError(f"a key is 1 to {MAX_KEY} characters")
        if not title or len(title) > MAX_TITLE:
            raise ValueError(f"a title is 1 to {MAX_TITLE} characters")
        text, file, score = _fields(fields or {}), _file(file), _score(score)
        now = _now()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                declared = self._declared(conn, world_id, name)
                status = self._status(declared, status or declared.statuses[0])
                self._kept(declared, status)
            except (KeyError, ValueError):
                conn.execute("ROLLBACK")
                raise
            if (found := self._row(conn, world_id, name, key)) is not None:
                conn.execute("ROLLBACK")
                return found, False
            conn.execute(
                "INSERT INTO list_entries (world_id, list, key, title, status, score, fields,"
                " file, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (world_id, name, key, title, status, score, text, file, now, now),
            )
            payload = {"list": name, "key": key, "title": title, "status": status, "by": by}
            append(
                conn, Event.new("entry.added", world_id=world_id, payload=payload, run_id=run_id)
            )
            entry = self._row(conn, world_id, name, key)
            conn.execute("COMMIT")
        assert entry is not None
        return entry, True

    @staticmethod
    def _row(conn: sqlite3.Connection, world_id: str, name: str, key: str) -> Entry | None:
        row = conn.execute(
            "SELECT * FROM list_entries WHERE world_id = ? AND list = ? AND key = ?",
            (world_id, name, key),
        ).fetchone()
        return _entry(row) if row else None

    def get(self, world_id: str, name: str, key: str) -> Entry:
        with self._conn() as conn:
            self._declared(conn, world_id, name)
            entry = self._row(conn, world_id, name, key)
        if entry is None:
            raise KeyError(f"no Entry {key!r} in {name}")
        return entry

    def read(
        self,
        world_id: str,
        name: str,
        *,
        status: list[str] | None = None,
        where: dict[str, Any] | None = None,
        order: str = "-score",
        limit: int | None = None,
    ) -> list[Entry]:
        """The list's Entries in any of `status` (all when None) whose fields equal `where`, by
        `order` (best score first by default), at most `limit`."""
        with self._conn() as conn:
            return self._query(conn, world_id, name, status, where, order, limit)

    def _query(
        self,
        conn: sqlite3.Connection,
        world_id: str,
        name: str,
        status: list[str] | None,
        where: dict[str, Any] | None,
        order: str,
        limit: int | None,
        free_for: str | None = None,
    ) -> list[Entry]:
        """`read` on an open connection. With `free_for`, only the Entries no run holds or that
        run does, the ones it holds first."""
        sql, args = "world_id = ? AND list = ?", [world_id, name]
        declared = self._declared(conn, world_id, name)
        if status:
            for s in status:
                self._status(declared, s)
            sql += f" AND {SHOWN} IN ({', '.join('?' * len(status))})"
            args += status
        for field, value in (where or {}).items():
            _field(field)
            if value is not None and not isinstance(value, str | int | float):
                raise ValueError(f"field {field!r}: filter on a text, number or true/false")
            sql += " AND json_extract(fields, ?) = ?"
            args += [f"$.{field}", value]
        ordering, more = order_by(order)
        if free_for is not None:  # an Entry failed as often as its list allows waits for a person
            sql += (
                " AND (claimed_by = ? OR (claimed_by IS NULL AND"
                " coalesce(json_extract(fields, '$.failures'), 0) < ?))"
            )
            args += [free_for, declared.max_failures]
            ordering, more = f"claimed_by IS NULL, {ordering}", more
        limited = " LIMIT ?" if limit is not None else ""
        rows = conn.execute(
            f"SELECT * FROM list_entries WHERE {sql} ORDER BY {ordering}{limited}",
            [*args, *more, *([max(0, limit)] if limit is not None else [])],
        ).fetchall()
        return [_entry(r) for r in rows]

    def claim(
        self,
        world_id: str,
        name: str,
        run_id: str,
        *,
        status: list[str] | None = None,
        where: dict[str, Any] | None = None,
        order: str = "-score",
        take: int = 1,
    ) -> list[Entry]:
        """Hold for `run_id` the first `take` Entries of the query that no other run holds, in
        one transaction: two runs claiming at once never get the same Entry. Entries the run
        already holds there come first, so a claim made again takes the same ones."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._parks(conn, self._declared(conn, world_id, name))
                found = self._query(conn, world_id, name, status, where, order, take, run_id)
            except (KeyError, ValueError):
                conn.execute("ROLLBACK")
                raise
            for entry in found:
                if entry.claimed_by is None:
                    self._hold(conn, world_id, name, entry.key, run_id, None)
            out = [self._row(conn, world_id, name, e.key) for e in found]
            conn.execute("COMMIT")
        return [e for e in out if e is not None]

    @staticmethod
    def _parks(conn: sqlite3.Connection, declared: WorldList) -> None:
        """Give a list a fan-out claims from a `parked` status when it has none (ADR 0036), so
        an Entry that reached `max_failures` moves there instead of sitting in its queue."""
        if declared.parked is not None or PARKED in declared.statuses:
            return  # ponytail: a list showing `parked` as a working status keeps it in its queue
        statuses = [*declared.statuses, PARKED]
        conn.execute(
            "UPDATE world_lists SET statuses = ?, parked = ?, updated_at = ?"
            " WHERE world_id = ? AND name = ?",
            (json.dumps(statuses), PARKED, _now(), declared.world_id, declared.name),
        )
        payload = {
            **dataclasses.asdict(declared),
            "list": declared.name,
            "statuses": statuses,
            "parked": PARKED,
            "by": "kriflow",
        }
        for k in ("world_id", "name", "created_at", "updated_at"):
            payload.pop(k)
        append(conn, Event.new("list.declared", world_id=declared.world_id, payload=payload))

    def hand(
        self,
        world_id: str,
        name: str,
        key: str,
        holder: str,
        run_id: str,
        status: str | None = None,
    ) -> Entry:
        """Pass the Entry `holder` holds (or nobody does) to `run_id`, showing `status` while
        `run_id` holds it when given: a working status, never stored (issue 652). Refused when
        another run holds it."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if status is not None:
                    self._status(self._declared(conn, world_id, name), status)
                entry = self._row(conn, world_id, name, key)
                if entry is None:
                    raise KeyError(f"no Entry {key!r} in {name}")
                if entry.claimed_by not in (None, holder, run_id):
                    raise ValueError(f"Entry {key!r} of {name} is held by run {entry.claimed_by}")
            except (KeyError, ValueError):
                conn.execute("ROLLBACK")
                raise
            if entry.claimed_by != run_id:
                self._hold(conn, world_id, name, key, run_id, holder)
            if status is not None and entry.status != status:
                conn.execute(
                    "UPDATE list_entries SET working = ?"
                    " WHERE world_id = ? AND list = ? AND key = ?",
                    (status, world_id, name, key),
                )
                change = {"from": entry.status, "to": status}
                note = f"shown while run {run_id} works on it"
                self._changed(conn, world_id, name, key, change, note, "run", run_id)
            handed = self._row(conn, world_id, name, key)
            conn.execute("COMMIT")
        assert handed is not None
        return handed

    def _hold(
        self,
        conn: sqlite3.Connection,
        world_id: str,
        name: str,
        key: str,
        run_id: str,
        holder: str | None,
    ) -> None:
        conn.execute(
            "UPDATE list_entries SET claimed_by = ?, runs = json_insert(runs, '$[#]', ?),"
            " updated_at = ? WHERE world_id = ? AND list = ? AND key = ?",
            (run_id, run_id, _now(), world_id, name, key),
        )
        note = f"from run {holder}" if holder else ""
        self._changed(conn, world_id, name, key, {"claimed_by": run_id}, note, "run", run_id)

    def spent(self, world_id: str, name: str, key: str) -> bool:
        """Whether runs failed the Entry as often as its list allows: none takes it again until
        a person moves it."""
        failures = self.get(world_id, name, key).fields.get(FAILURES)
        limit = self.get_list(world_id, name).max_failures
        return isinstance(failures, int) and not isinstance(failures, bool) and failures >= limit

    def held(self, world_id: str, run_id: str) -> list[Entry]:
        """The Entries `run_id` holds, in every list of the world."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM list_entries WHERE claimed_by = ? AND world_id = ?"
                " ORDER BY list, key",
                (run_id, world_id),
            ).fetchall()
        return [_entry(r) for r in rows]

    def move_held(
        self,
        world_id: str,
        run_id: str,
        status: str,
        *,
        by: str,
        note: str = "",
        check: bool = False,
    ) -> None:
        """Move every Entry `run_id` holds to `status`. Refused, with nothing moved, when one's
        list does not declare it; with `check` nothing moves either way."""
        held = self.held(world_id, run_id)
        for entry in held:
            self._status(self.get_list(world_id, entry.list), status)
        if check:
            return
        for entry in held:
            self.set_status(
                world_id, entry.list, [entry.key], status, note=note, by=by, run_id=run_id
            )

    def published(
        self, world_id: str, run_id: str, links: dict[str, str], public: bool | None = None
    ) -> list[Entry]:
        """The run posted: each Entry it holds whose list declares a published status moves
        there, a private upload too (issue 656), and the post's `links` (platform to URL) and
        whether it went out `public` merge into its `posted` field. An Entry whose fields
        cannot take them still moves: what went out is recorded, never undone."""
        out = []
        for entry in self.held(world_id, run_id):
            declared = self.get_list(world_id, entry.list)
            if declared.published is None:
                continue
            had = entry.fields.get(POSTED)
            had = had if isinstance(had, dict) else {}
            posted = {
                key: {**(had[key] if isinstance(had.get(key), dict) else {}), **new}
                for key, new in (("links", links), ("public", dict.fromkeys(links, public)))
            }
            try:
                self.set_fields(
                    world_id, entry.list, entry.key, {POSTED: posted}, by="run", run_id=run_id
                )
            except ValueError:
                pass  # its fields are at their cap: the move below still stands
            out += self.set_status(
                world_id, entry.list, [entry.key], declared.published, by="run", run_id=run_id
            )
        return out

    def set_status(
        self,
        world_id: str,
        name: str,
        keys: list[str],
        status: str,
        *,
        note: str = "",
        by: str = "operator",
        run_id: str | None = None,
    ) -> list[Entry]:
        """Move every Entry of `keys` to `status` at once, or none when one is unknown. An Entry
        already there is left as it is, with no event. A working status is shown only for the
        run holding the Entry, never stored; any other status is stored and shows at once.
        Moved by a person (no `run_id`), an Entry's failure count starts again (issue 652). A run
        that held an Entry never moves it out of its list's published status (issue 656): the
        posting run and its fan-out leave it published. A run that never held it (a later
        Verdict, say) moves it like a person would."""
        if not keys:
            raise ValueError("name at least one Entry")
        now, out = _now(), []
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                declared = self._declared(conn, world_id, name)
                self._status(declared, status)
                for key in dict.fromkeys(keys):
                    entry = self._row(conn, world_id, name, key)
                    if entry is None:
                        raise KeyError(f"no Entry {key!r} in {name}")
                    if run_id is None or entry.claimed_by != run_id:
                        self._kept(declared, status)
                    if (
                        run_id is not None
                        and run_id in entry.runs
                        and entry.status == declared.published
                    ):
                        out.append(entry)  # what went out is recorded, never undone (656)
                        continue
                    payload: dict[str, Any] = {}
                    if entry.status != status:
                        working = status in declared.working  # else stored, shown at once
                        conn.execute(
                            "UPDATE list_entries SET working = ?, status = ?, updated_at = ?"
                            " WHERE world_id = ? AND list = ? AND key = ?",
                            (
                                status if working else None,
                                entry.real_status if working else status,
                                now,
                                world_id,
                                name,
                                key,
                            ),  # fmt: skip
                        )
                        payload = {"from": entry.status, "to": status}
                    if run_id is None and (reset := {FAILURES, FAILURE} & set(entry.fields)):
                        kept = {k: v for k, v in entry.fields.items() if k not in reset}
                        conn.execute(
                            "UPDATE list_entries SET fields = ? WHERE world_id = ? AND list = ?"
                            " AND key = ?",
                            (_fields(kept), world_id, name, key),
                        )
                        payload["fields"] = dict.fromkeys(sorted(reset))
                    if payload:
                        self._changed(conn, world_id, name, key, payload, note, by, run_id)
                    out.append(self._row(conn, world_id, name, key))
            except (KeyError, ValueError):
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        return [e for e in out if e is not None]

    def set_fields(
        self,
        world_id: str,
        name: str,
        key: str,
        fields: dict[str, Any],
        *,
        score: float | None = None,
        note: str = "",
        by: str = "operator",
        run_id: str | None = None,
    ) -> Entry:
        """Merge `fields` into the Entry's (a None value removes that field) and set `score`
        when given. A run's agents cannot write the fields a run's end keeps (issue 652): only
        `release` and a person do, so no agent resets the failure bound."""
        score = _score(score)
        if run_id is not None and (reserved := sorted({FAILURES, FAILURE, UNFINISHED} & {*fields})):
            raise ValueError(f"{', '.join(reserved)}: written only when a run ends, or by a person")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._declared(conn, world_id, name)
                entry = self._row(conn, world_id, name, key)
                if entry is None:
                    raise KeyError(f"no Entry {key!r} in {name}")
                merged = {**entry.fields, **fields}
                merged = {k: v for k, v in merged.items() if v is not None}
                text = _fields(merged)
            except (KeyError, ValueError):
                conn.execute("ROLLBACK")
                raise
            conn.execute(
                "UPDATE list_entries SET fields = ?, score = COALESCE(?, score), updated_at = ?"
                " WHERE world_id = ? AND list = ? AND key = ?",
                (text, score, _now(), world_id, name, key),
            )
            payload: dict[str, Any] = {"fields": fields}
            if score is not None:
                payload["score"] = score
            self._changed(conn, world_id, name, key, payload, note, by, run_id)
            changed = self._row(conn, world_id, name, key)
            conn.execute("COMMIT")
        assert changed is not None
        return changed

    @staticmethod
    def _changed(
        conn: sqlite3.Connection,
        world_id: str,
        name: str,
        key: str,
        change: dict[str, Any],
        note: str,
        by: str,
        run_id: str | None,
    ) -> None:
        payload = {"list": name, "key": key, **change, "by": by, "note": note}
        append(conn, Event.new("entry.changed", world_id=world_id, payload=payload, run_id=run_id))

    def history(self, world_id: str, name: str, key: str) -> list[Event]:
        """The Entry's events, oldest first: added, then every change with who and why."""
        self.get(world_id, name, key)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE world_id = ? AND type IN ('entry.added',"
                " 'entry.changed') AND json_extract(payload, '$.list') = ?"
                " AND json_extract(payload, '$.key') = ? ORDER BY seq",
                (world_id, name, key),
            ).fetchall()
        return [
            Event(
                r["id"],
                r["world_id"],
                r["type"],
                json.loads(r["payload"]),
                r["ts"],
                r["run_id"],
                r["seq"],
            )  # fmt: skip
            for r in rows
        ]

    def waiting(self, world_id: str) -> list[tuple[WorldList, int]]:
        """Each list of the world with Entries in one of its `review` statuses, and how many."""
        out = []
        with self._conn() as conn:
            for row in conn.execute(
                "SELECT * FROM world_lists WHERE world_id = ? ORDER BY name", (world_id,)
            ).fetchall():
                declared = _list(row)
                if not declared.review:
                    continue
                (n,) = conn.execute(
                    "SELECT COUNT(*) FROM list_entries WHERE world_id = ? AND list = ?"
                    f" AND {SHOWN} IN ({', '.join('?' * len(declared.review))})",
                    (world_id, declared.name, *declared.review),
                ).fetchone()
                if n:
                    out.append((declared, n))
        return out

    @staticmethod
    def _unheld(conn: sqlite3.Connection, world_id: str, name: str, key: str | None) -> None:
        """Raise Held when a run that has not ended holds the Entry `key`, or any of the list's
        when None. A holder with no run row, or one that ended, holds nothing."""
        row = conn.execute(
            "SELECT e.key, r.id FROM list_entries e JOIN runs r ON r.id = e.claimed_by"
            " WHERE e.world_id = ? AND e.list = ? AND (? IS NULL OR e.key = ?)"
            " AND r.status NOT IN ('done', 'failed', 'aborted') LIMIT 1",
            (world_id, name, key, key),
        ).fetchone()
        if row is not None:
            raise Held(f"Entry {row[0]!r} of {name} is held by run {row[1]}, which has not ended")

    def delete_entry(self, world_id: str, name: str, key: str, *, by: str = "operator") -> None:
        """Delete an Entry. Refused (Held) while a run that has not ended holds it."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._declared(conn, world_id, name)
                entry = self._row(conn, world_id, name, key)
                if entry is None:
                    raise KeyError(f"no Entry {key!r} in {name}")
                self._unheld(conn, world_id, name, key)
            except (KeyError, ValueError):
                conn.execute("ROLLBACK")
                raise
            conn.execute(
                "DELETE FROM list_entries WHERE world_id = ? AND list = ? AND key = ?",
                (world_id, name, key),
            )
            payload = {"list": name, "key": key, "title": entry.title, "by": by}
            append(conn, Event.new("entry.deleted", world_id=world_id, payload=payload))
            conn.execute("COMMIT")

    def delete_list(self, world_id: str, name: str, *, by: str = "operator") -> int:
        """Delete a list and its Entries; how many Entries went. Refused (Held) while a run
        that has not ended holds one of them."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._declared(conn, world_id, name)
                self._unheld(conn, world_id, name, None)
            except (KeyError, ValueError):
                conn.execute("ROLLBACK")
                raise
            gone = conn.execute(
                "DELETE FROM list_entries WHERE world_id = ? AND list = ?", (world_id, name)
            ).rowcount
            conn.execute(
                "DELETE FROM world_lists WHERE world_id = ? AND name = ?", (world_id, name)
            )
            payload = {"list": name, "entries": gone, "by": by}
            append(conn, Event.new("list.deleted", world_id=world_id, payload=payload))
            conn.execute("COMMIT")
        return gone

    def delete_world(self, world_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM world_lists WHERE world_id = ?", (world_id,))


def release(conn: sqlite3.Connection, run_id: str, status: str = "done") -> None:
    """Free every Entry `run_id` holds, on the connection of the transaction that ends it as
    `status`. Each shows its own status again: the working status its run showed goes with the
    hold (issue 652). Each adds the run's spend (its family's, ADR 0013) to its `cost_usd` field:
    the cost of an Entry comes from the runs that worked it.

    A fan-out child that ended `done` first moves its Entry to the query's `on_finish`, so no
    other run can claim it in the status it worked in, and drops an unfinished run's label.
    One that worked an Entry and ended otherwise leaves it as its List says (ADR 0036): what it
    wrote stays, labelled `unfinished` with the run and how it ended; a failure counts in
    `failures` with its reason in `failure` and parks the Entry at the list's `max_failures`; an
    abort, a person's call, moves it to the list's first review status. An Entry already in a
    done, rejected or published status stays there: what went out is recorded, never undone."""
    if status == "done":
        _finish(conn, run_id)
    rows = conn.execute("SELECT * FROM list_entries WHERE claimed_by = ?", (run_id,)).fetchall()
    spent = conn.execute("SELECT spent_usd FROM runs WHERE id = ?", (run_id,)).fetchone()
    for r in rows:
        world_id, name, key, kept = r["world_id"], r["list"], r["key"], r["status"]
        fields = json.loads(r["fields"])
        before = dict(fields)
        if spent is not None:
            had = fields.get(COST)
            had = had if isinstance(had, int | float) and not isinstance(had, bool) else 0
            fields[COST] = round(had + float(spent[0] or 0), 4)
        note, to = "the run ended", kept
        if status == "done":
            fields.pop(UNFINISHED, None)
        elif wrote := _wrote(conn, run_id, world_id, name, key):
            fields[UNFINISHED] = {"run": run_id, "ended": status, "fields": wrote}
        if status != "done" and _worked(conn, run_id, key):
            declared = WorldLists._declared(conn, world_id, name)
            note, to = _ended(conn, declared, run_id, status, kept, fields)
        try:
            text = _fields(fields)
        except ValueError:  # fields at their cap: the run still ends
            text, fields = r["fields"], before
        conn.execute(
            "UPDATE list_entries SET claimed_by = NULL, working = NULL, status = ?, fields = ?,"
            " updated_at = ? WHERE world_id = ? AND list = ? AND key = ?",
            (to, text, _now(), world_id, name, key),
        )
        change: dict[str, Any] = {"claimed_by": None}
        if (shown := r["working"] or kept) != to:
            change |= {"from": shown, "to": to}
        if moved := {
            k: fields.get(k) for k in {*fields, *before} if fields.get(k) != before.get(k)
        }:
            change["fields"] = moved
        WorldLists._changed(conn, world_id, name, key, change, note, "run", run_id)


def _ended(
    conn: sqlite3.Connection,
    declared: WorldList,
    run_id: str,
    status: str,
    kept: str,
    fields: dict[str, Any],
) -> tuple[str, str]:
    """The note and the status for an Entry whose working run ended `status` (failed or
    aborted), counting a failure in `fields`."""
    went = declared.published if kept == declared.published else None
    out = kept in [*declared.done, *declared.rejected] or went is not None
    stays = f"; it was {'published' if went else kept} before it {status}, so it stays {kept}"
    if status != "failed":
        note = f"run {run_id} was aborted"
        if out:
            return note + stays, kept
        if declared.review:
            return f"{note}, so it waits in {declared.review[0]} for a person", declared.review[0]
        return note, kept
    row = conn.execute(
        "SELECT error FROM run_stages WHERE run_id = ? AND status = 'failed' AND error IS NOT NULL"
        " ORDER BY idx LIMIT 1",
        (run_id,),
    ).fetchone()
    why = (row[0] if row else "") or "the run failed"
    had = fields.get(FAILURES)
    count = (had if isinstance(had, int) and not isinstance(had, bool) else 0) + 1
    fields[FAILURES] = count
    fields[FAILURE] = f"run {run_id} failed: {why.splitlines()[0][:300]}"
    note = fields[FAILURE]
    if count < declared.max_failures:
        return note + f"; back in {kept} ({count} of {declared.max_failures} failures)", kept
    if out:
        return note + stays, kept
    if declared.parked:
        return note + f"; parked after {count} failures", declared.parked
    return note + f"; after {count} failures no run claims it until a person moves it", kept


def _worked(conn: sqlite3.Connection, run_id: str, key: str) -> bool:
    """Whether `run_id` is the fan-out child that worked the Entry `key`, not a parent that
    claimed it and never handed it on."""
    return (
        conn.execute(
            "SELECT 1 FROM fanout_items WHERE child_run_id = ? AND json_extract(source, '$.entry')"
            " = ? LIMIT 1",
            (run_id, key),
        ).fetchone()
        is not None
    )


def _wrote(conn: sqlite3.Connection, run_id: str, world_id: str, name: str, key: str) -> list[str]:
    """The fields of the Entry the agents of `run_id` set, by name."""
    rows = conn.execute(
        "SELECT DISTINCT j.key FROM events e, json_each(e.payload, '$.fields') j"
        " WHERE e.run_id = ? AND e.type = 'entry.changed' AND e.world_id = ?"
        " AND json_extract(e.payload, '$.list') = ? AND json_extract(e.payload, '$.key') = ?"
        " AND json_extract(e.payload, '$.by') != 'run' ORDER BY j.key",
        (run_id, world_id, name, key),
    ).fetchall()
    return [r[0] for r in rows if r[0] not in (COST, UNFINISHED)]


def _finish(conn: sqlite3.Connection, run_id: str) -> None:
    row = conn.execute(
        "SELECT r.world_id, f.run_id, json_extract(f.source, '$.entry'), s.config"
        " FROM fanout_items f JOIN runs r ON r.id = f.run_id"
        " JOIN run_stages s ON s.run_id = f.run_id AND s.idx = f.stage_index"
        " WHERE f.child_run_id = ? ORDER BY f.visit DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if row is None or row[2] is None:
        return
    world_id, parent, key = row[0], row[1], row[2]
    query = json.loads(row[3]).get("from_list") or {}
    status, name = query.get("on_finish"), str(query.get("list") or "")
    declared = conn.execute(
        "SELECT statuses, published FROM world_lists WHERE world_id = ? AND name = ?",
        (world_id, name),
    ).fetchone()
    entry = conn.execute(
        f"SELECT {SHOWN}, claimed_by FROM list_entries WHERE world_id = ? AND list = ? AND key = ?",
        (world_id, name, key),
    ).fetchone()
    if not status or declared is None or status not in json.loads(declared[0]):
        return  # an undeclared on_finish fails the Item when the parent settles it
    if entry is None or entry[1] != run_id or entry[0] in (status, declared[1]):
        return  # a published Entry stays published (issue 656)
    conn.execute(
        "UPDATE list_entries SET status = ?, working = NULL, updated_at = ? WHERE world_id = ?"
        " AND list = ? AND key = ?",
        (status, _now(), world_id, name, key),
    )
    change = {"from": entry[0], "to": status}
    WorldLists._changed(conn, world_id, name, key, change, "", "run", parent)
