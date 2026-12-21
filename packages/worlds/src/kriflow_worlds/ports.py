"""Storage port of the Worlds context (ADR 0012). SQLite is the adapter; Postgres is the seam."""

from collections.abc import Iterator, Sequence
from typing import Any, Protocol

from kriflow_kernel import Event
from kriflow_worlds.model import CastEdit, World


class Storage(Protocol):
    def add_world(self, world: World, event: Event) -> Event:
        """Insert the world and its `world.created` event in one transaction."""
        ...

    def list_worlds(self) -> list[World]: ...

    def get_world(self, world_id: str) -> World | None: ...

    def delete_world(self, world_id: str, event: Event) -> bool:
        """Delete the row and record `event` in one transaction. False if it did not exist."""
        ...

    def update_settings(self, world_id: str, changes: dict[str, Any], event: Event) -> World | None:
        """Write the given setting columns and record `event` in one transaction. None if the
        world does not exist."""
        ...

    def cast_edits(self, world_id: str, name: str | None = None) -> list[CastEdit]:
        """Every stored edit of the world's cast (or of one agent), oldest first."""
        ...

    def add_cast_edit(self, world_id: str, edit: CastEdit, event: Event) -> CastEdit:
        """Append the edit and record `event` in one transaction."""
        ...

    def events_after(self, world_id: str | None, after_seq: int) -> list[Event]:
        """One world's events after `after_seq`, or every world's when `world_id` is None."""
        ...

    def events_of(self, world_id: str, types: Sequence[str] = ()) -> Iterator[Event]:
        """One world's whole stream, only of `types` when given, read as it is iterated."""
        ...

    def last_seq(self) -> int:
        """The newest event's `seq` across every world, 0 when there are none."""
        ...
