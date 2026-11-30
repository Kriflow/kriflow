"""HTTP face of Skill Packs (Learning) and the `kriflow-skill-packs` console script that calls
it from inside the api container, so the operator needs nothing on the box but docker.

A Skill Pack is installed once from a git repo at a tag, and a World pins one version of it;
uninstalling a version, a World's request table and the list of upstream suggestions go with
them. All are operator acts with no page in the skin, so a session or an API token of the whole
server (Tokens page) signs these paths in (auth.py). The script sends `KRIFLOW_API_TOKEN`, and
for a private repo `KRIFLOW_SKILL_PACK_TOKEN`, which travels in the install request's body to
git's environment and is stored nowhere."""

import argparse
import json
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, SecretStr

from kriflow_kernel.settings import setting
from kriflow_learning import Learning, PackError, SkillPack
from kriflow_worlds import World, Worlds

PATH = "/api/skill-packs"
INSTALL_SECONDS = 600


class Install(BaseModel):
    source: str = Field(min_length=1, max_length=2_000)
    """An https git URL with no credentials in it, or the absolute path of a local repo."""
    tag: str = Field(min_length=1, max_length=64)
    """The release's tag, which becomes the version. A branch is refused."""
    name: str | None = Field(default=None, max_length=64)
    """The pack's name; the repo's name when left out."""
    token: SecretStr | None = None
    """A private repo's access token: handed to git for this clone only, never stored."""


class Pin(BaseModel):
    version: str = Field(min_length=1, max_length=64)


class RequestTable(BaseModel):
    file: str = Field(min_length=1, max_length=200)
    """The pack's machine-readable list of the requests its skills make: a JSON or YAML file,
    as a path in the install, with `#<key>` after it when the list is the document's top-level
    `<key>` and not its `requests`."""
    fills: dict[str, str] = Field(default_factory=dict, max_length=200)
    """Request id to the name of the connector that fills it in this World, or `session` when
    the session fills it itself with the pack's own skills, replaced whole."""


@dataclass(frozen=True)
class WorldPins:
    """Which version of each Skill Pack a World is on, the World's own skills those packs set
    aside (kept on disk, not loaded, back on unpin; a `<name>.<n>` among them is a second copy
    someone made by hand, kept and never restored), and its request table: for each pack,
    where its list of requests is and which connector fills which here."""

    world_id: str
    name: str
    pins: dict[str, str]
    set_aside: list[str]
    requests: dict[str, Any]


@dataclass(frozen=True)
class Suggestion:
    """An upstream suggestion: a Retro's proposal against a Skill Pack's skill, pending or
    approved, to be taken to the pack's own repo."""

    pack: str
    version: str
    world_id: str
    world: str
    skill: str
    action: str
    summary: str
    status: str
    proposal_id: str
    path: str
    """The proposal with its evidence, a file relative to the data dir."""
    created_at: str


@dataclass(frozen=True)
class Listing:
    installed: list[SkillPack]
    """Every installed version, with the skills found in it."""
    worlds: list[WorldPins]


def router(learning: Learning, worlds: Worlds) -> APIRouter:
    api = APIRouter(prefix=PATH, tags=["skill packs"])

    def pins_of(world: World) -> WorldPins:
        aside = [s.name for s in learning.set_aside(world.id)] + learning.spare_skills(world.id)
        table = dict(world.skill_pack_requests)
        return WorldPins(world.id, world.name, dict(world.skill_packs), aside, table)

    def world_or_404(world_id: str) -> World:
        world = worlds.get(world_id)
        if world is None:
            raise HTTPException(404, "world not found")
        return world

    @api.get("")
    def list_packs() -> Listing:
        """Which versions are installed, and which World is on which."""
        return Listing(learning.packs.installed(), [pins_of(w) for w in worlds.list_all()])

    @api.post("", status_code=201, responses={409: {}, 422: {}})
    def install(body: Install) -> SkillPack:
        """Install the pack at a tag into its own folder under the data dir, the release's tree
        unchanged, beside any other version. 409 for a version installed already; 422, with
        nothing left behind, for a tag the repo lacks, two skills with one name or a link out
        of the pack."""
        token = body.token.get_secret_value() if body.token else None
        try:
            return learning.packs.install(body.source, body.tag, body.name, token)
        except PackError as exc:
            raise HTTPException(409 if "already installed" in str(exc) else 422, str(exc)) from exc

    @api.delete("/{pack}/versions/{version}", responses={404: {}, 409: {}})
    def uninstall(pack: str, version: str) -> SkillPack:
        """Remove one installed version from the box. 409, removing nothing, while any World
        pins it."""
        try:
            return learning.uninstall_pack(pack, version)
        except KeyError as exc:
            raise HTTPException(404, f"{pack} {version} is not installed") from exc
        except ValueError as exc:
            on = [w.name for w in worlds.list_all() if w.skill_packs.get(pack) == version]
            raise HTTPException(409, f"{exc} (Worlds: {', '.join(on)})") from exc

    @api.get("/suggestions")
    def suggestions() -> list[Suggestion]:
        """Every World's upstream suggestions, pending or approved, oldest first."""
        names = {w.id: w.name for w in worlds.list_all()}
        out = []
        for p in learning.suggestions():
            pack, _, version = (p.pack or "").partition("@")
            if p.skill is not None:
                out.append(
                    Suggestion(
                        pack,
                        version,
                        p.world_id,
                        names.get(p.world_id, ""),
                        p.skill.name,
                        p.skill.action,
                        p.skill.summary,
                        p.status,
                        p.id,
                        f"worlds/{p.world_id}/{p.path}",
                        p.created_at,
                    )  # fmt: skip
                )
        return out

    @api.put("/{pack}/requests/{world_id}", responses={404: {}, 422: {}})
    def set_requests(pack: str, world_id: str, body: RequestTable) -> WorldPins:
        """Set the World's request table for a pack it pins. A Build Session's brief is told,
        for each request whose connector is lent to its stage, which connector fills it, and
        for each one filled by `session`, that the session fills it itself. 422
        when the World does not pin the pack, the pinned version has no such list, or the list
        names no such request."""
        world_or_404(world_id)
        try:
            learning.set_requests(world_id, pack, body.file, body.fills)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return pins_of(world_or_404(world_id))

    @api.put("/{pack}/pins/{world_id}", responses={404: {}, 422: {}})
    def pin(pack: str, world_id: str, body: Pin) -> WorldPins:
        """Pin the World to one installed version of the pack (an upgrade is this, with the new
        version): its skills load from the next stage on, and a World skill of the same name
        is set aside. 422 for a version that is not installed."""
        world_or_404(world_id)
        try:
            learning.pin_pack(world_id, pack, body.version)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return pins_of(world_or_404(world_id))

    @api.delete("/{pack}/pins/{world_id}", responses={404: {}})
    def unpin(pack: str, world_id: str) -> WorldPins:
        """Remove the World's pin: the pack's skills leave it and what they set aside is back."""
        world_or_404(world_id)
        try:
            learning.unpin_pack(world_id, pack)
        except KeyError as exc:
            raise HTTPException(404, f"the world does not pin {pack}") from exc
        return pins_of(world_or_404(world_id))

    return api


def main(argv: list[str] | None = None) -> None:
    """`kriflow-skill-packs install <source> <tag> [--name N] | uninstall <pack> <version> |
    list | pin <world> <pack> <version> | unpin <world> <pack> | requests <world> <pack> <file>
    [<request>=<connector> ...] | suggestions`: prints the answer as JSON."""
    parser = argparse.ArgumentParser(prog="kriflow-skill-packs")
    actions = parser.add_subparsers(dest="action", required=True)
    install = actions.add_parser("install", help="install a pack from a git repo at a tag")
    install.add_argument("source", help="an https git URL or a local repo's absolute path")
    install.add_argument("tag")
    install.add_argument("--name", help="the pack's name (default: the repo's)")
    actions.add_parser("list", help="installed versions, and which World is on which")
    actions.add_parser("suggestions", help="every World's upstream suggestions for the packs")
    uninstall = actions.add_parser("uninstall", help="remove one version no World pins")
    uninstall.add_argument("pack")
    uninstall.add_argument("version")
    table = actions.add_parser("requests", help="which connector fills which request in a World")
    table.add_argument("world", help="the World's id (see list)")
    table.add_argument("pack")
    table.add_argument(
        "file",
        help="the pack's list of requests, a path in the install; path#key when the list is"
        " under that top-level key",
    )
    table.add_argument(
        "fills",
        nargs="*",
        metavar="request=connector",
        help="the connector that fills the request, or session: the session fills it itself",
    )
    for name in ("pin", "unpin"):
        action = actions.add_parser(name)
        action.add_argument("world", help="the World's id (see list)")
        action.add_argument("pack")
        if name == "pin":
            action.add_argument("version")
    args = parser.parse_args(argv)
    method, path, body = "GET", PATH, None
    if args.action == "install":
        body = {"source": args.source, "tag": args.tag, "name": args.name}
        body["token"] = setting("SKILL_PACK_TOKEN") or None
        method = "POST"
    elif args.action == "uninstall":
        method, path = "DELETE", f"{PATH}/{args.pack}/versions/{args.version}"
    elif args.action == "suggestions":
        path = f"{PATH}/suggestions"
    elif args.action == "requests":
        if bad := [f for f in args.fills if "=" not in f]:
            parser.error(f"not <request>=<connector or session>: {' '.join(bad)}")
        fills = dict(f.split("=", 1) for f in args.fills)
        method, path = "PUT", f"{PATH}/{args.pack}/requests/{args.world}"
        body = {"file": args.file, "fills": fills}
    elif args.action in ("pin", "unpin"):
        path = f"{PATH}/{args.pack}/pins/{args.world}"
        method = "PUT" if args.action == "pin" else "DELETE"
        body = {"version": args.version} if args.action == "pin" else None
    request = urllib.request.Request(
        setting("API_URL", "http://127.0.0.1:8000") + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    if token := setting("API_TOKEN"):
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=INSTALL_SECONDS) as response:
            print(response.read().decode())
    except urllib.error.HTTPError as exc:
        sys.exit(f"kriflow-skill-packs: {exc.code} {exc.read().decode()[:1000]}")
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f"kriflow-skill-packs: {exc}")
