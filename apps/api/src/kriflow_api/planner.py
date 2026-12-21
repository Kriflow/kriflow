"""The planner chat of the workflow editor: a Planner session on the AgentRuntime that drafts
and edits a workflow through the Kriflow MCP tools, called in-process.

One message in, one structured answer out: a reply for the operator and, when the planner
changed something, the whole workflow YAML, which becomes the editor's text (the stage list,
the YAML and the chat are projections of that one text). The session id comes back so the next
message resumes the conversation. The planner saves only when asked to; the editor otherwise
keeps the draft unsaved until the operator saves it."""

import json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError
from mcp.types import CallToolResult
from pydantic import BaseModel, Field

from kriflow_api.library import owned_folders, templates
from kriflow_connectors import Connector, Connectors
from kriflow_kernel import AGENT_TOOLS
from kriflow_swarm import (
    AgentRuntime,
    AgentTool,
    SessionEnd,
    SessionInit,
    SessionSpec,
    ToolError,
    tool_id,
)
from kriflow_workflows import WorkflowVersion
from kriflow_worlds import Worlds

log = logging.getLogger(__name__)
PLANNER = "planner"
TOOLS = ("check_workflow", "save_workflow", "get_workflow", "list_workflows", "start_run")
"""The Kriflow MCP tools the planner may call; the rest of the server stays out of reach."""
MAX_TURNS = 30
ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "reply": {"type": "string", "description": "What you tell the operator, in plain words"},
        "yaml": {
            "type": ["string", "null"],
            "description": "The whole workflow YAML after your changes, or null if unchanged",
        },
        "question": {
            "type": ["object", "null"],
            "description": "One question to ask, with 2 to 4 short choices; null if none",
            "properties": {
                "text": {"type": "string"},
                "choices": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string", "description": "The answer, as said"},
                            "hint": {
                                "type": "string",
                                "description": "A few words of what it means",
                            },
                        },
                        "required": ["label"],
                    },
                },
            },
            "required": ["text", "choices"],
        },
    },
    "required": ["reply"],
}
SYSTEM = """You are the planner of Kriflow. You turn what an operator describes into a workflow
and edit the one they have. Answer only with the JSON the schema asks for.

A workflow is YAML: `name`, optional `schedule` (cron, UTC), `skip_when_live` (true: a schedule
tick starts nothing while a run of it is working; one waiting at a gate does not count),
`budget_usd`, `agents` (the
default for swarm stages), `given` (the files a run of it is handed before its first stage, when
a fan-out stage runs it per item: its stages may name them as inputs), and `stages`, a list where
each stage is `- <type>: <stage name>` plus its fields:
- swarm: goal, done_when; optional tools (Agent Tools, below, or the world's tool connectors),
  graphs, output_type (idea or list[idea], or a type a connector declares, below), produces
  (artifact file names), agents (how many workers, 1 by default; leave it at 1 unless asked).
- gate: ask; optional kind: pick | approve | confirm (approve by default); an approve gate may set
  max_send_backs, how often it may send the run back (2 by default). A pick gate offers the
  items of the swarm stage before it, so give that stage a list output_type (list[idea]): a
  single one (idea) keeps only its best item, leaving one card to pick. A pick gate may set
  picks (1 to 10, 1 by default), how many cards it takes in one answer; a fan-out stage whose
  for_each names it runs the picked cards in pick order.
- connector: calls (connector name, defaults to the stage name); optional input, output, params;
  inputs (a list of artifact names, each produced by an earlier stage) instead of input when
  the connector takes several files.
- workflow: runs (a workflow id); optional take (artifact names to copy from the child). With
  for_each it is a fan-out stage: one child run per item, at most max_parallel (1 to 8, default
  2) at once, each given its item as file `as` (default item.md, or item.json for a JSON
  source; the child workflow lists it under `given`). for_each names an earlier stage (its
  cards; a pick gate's picked cards) or a .json list file an earlier stage produces. Each
  child's take lands in <stage>/artifacts/<item key>/, and items.json indexes every item with
  its status (a later stage may name items.json as an input). Use it when the same work
  repeats per item (each picked idea, each needed asset). With approve: true the stage ends at
  one gate where a person approves or sends back each item with a note (only that item's
  child runs again); it finishes once every item is approved.
  Instead of for_each, from_list takes the items from a World List: list, optional status (one
  or a list), where (Entry fields equal), order (score, time or a numeric field, - for
  descending; -score by default), take (how many, 1 by default), on_start (the status an Entry
  shows while its child works on it, never stored) and on_finish (the status it moves to when
  its child finishes). Each Entry is claimed for its child, which is given the Entry's file; no
  match finishes the stage at once. A child that fails returns its Entry to the list, which
  parks it after the list's max_failures; the stage reruns a failed item once by itself.
  runs_by: {field, map} then picks each child's workflow from an Entry field instead of runs.
  A gate may set entry: {approve, send_back, reject}, the status the run's Entry moves to when
  a person answers so (reject: the run aborted at the gate).
Any swarm, connector or workflow stage may set not_before, a local time and an IANA timezone
(`17:00 America/Toronto`): it waits for the next such time once its turn comes, the next day's
when its turn comes later. Use it only when asked for a set time.
Rules: a publish connector must come right after a gate, or after publish stages that do,
unless the stage posts privately (the check names the params); a connector's input must be produced
by an earlier stage; connectors must exist in the world. Swarm agents write text only, so a swarm
stage produces text files (script.md, ideas.json), never video, audio or an image: such a file
comes from a connector stage whose output has that media type (the world's connectors, below).

The Agent Tools the core gives a swarm stage's agents; they are not connectors, so never a
connector stage:
{agent_tools}

How you work: draft the whole YAML, call check_workflow with it and fix what it reports before
you answer, then return the full YAML in `yaml` with a short reply. Ask about a detail only when
it changes the shape of the workflow, one question a turn: put it in `question` with 2 to 4
choices the operator can tap (they can always type something else), not in the reply.
Call save_workflow only when the operator asks you to
save; pass workflow_id when editing an existing workflow. Call start_run only when the operator
asks you to run a saved workflow.""".replace(
    "{agent_tools}", "\n".join(f"- {name}: {about}." for name, about in AGENT_TOOLS.items())
)


class Message(BaseModel):
    message: str = Field(min_length=1, max_length=20_000)
    yaml: str | None = Field(default=None, max_length=100_000)
    """The editor's current text, so the planner edits what the operator sees."""
    workflow_id: str | None = None
    session_id: str | None = None
    """Continues an earlier exchange; left out, the conversation starts fresh."""


class Choice(BaseModel):
    label: str
    hint: str = ""


class Question(BaseModel):
    """A question the planner asks, with choices the operator can tap instead of typing."""

    text: str
    choices: list[Choice]


class Reply(BaseModel):
    reply: str
    question: Question | None = None
    yaml: str | None
    session_id: str
    saved: WorkflowVersion | None = None
    """The version the planner saved during this exchange, when the operator asked it to."""


class _Hooks:
    """Allow only the planner's tools; remember the session."""

    def __init__(self, allowed: list[str]) -> None:
        self.allowed = allowed
        self.session_id: str | None = None

    def started(self, init: SessionInit) -> None:
        self.session_id = init.session_id

    def said(self, text: str) -> None: ...

    def tool_result(self, ref: str, text: str, is_error: bool) -> None: ...

    def inbox(self) -> list[tuple[str, bool]]:
        return []

    def before_tool(self, tool: str, input: dict[str, Any], ref: str | None = None) -> str | None:
        return None if tool in self.allowed else f"{tool} is not allowed in the planner chat."

    def cost(self, usd: float, tokens: dict[str, int] | None = None) -> str | None:
        return None


def _text(result: CallToolResult) -> str:
    if result.structured_content is not None:
        return json.dumps(result.structured_content)
    return "".join(getattr(c, "text", "") for c in result.content)


async def mcp_tools(server: MCPServer, saves: list[dict[str, Any]]) -> list[AgentTool]:
    """The planner's tools, each one of the Kriflow MCP server's own, called in-process.
    `saves` collects every version `save_workflow` returns."""
    tools: list[AgentTool] = []
    for tool in await server.list_tools():
        if tool.name not in TOOLS:
            continue

        def run(args: dict[str, Any], name: str = tool.name) -> Any:
            return _call(server, name, args, saves)

        tools.append(AgentTool(tool.name, tool.description or "", tool.input_schema, run))
    return tools


async def _call(server: MCPServer, name: str, args: dict[str, Any], saves: list) -> str:
    try:
        result = await server.call_tool(name, args)
    except McpToolError as exc:
        raise ToolError(str(exc)) from exc
    if not isinstance(result, CallToolResult):  # an elicitation the planner chat cannot answer
        raise ToolError(f"{name} asked for input the planner chat cannot give.")
    if result.is_error:
        raise ToolError(_text(result))
    content = result.structured_content
    if name == "save_workflow" and isinstance(content, dict) and "number" in content:
        saves.append(content)
    return _text(result)


def _prompt(body: Message) -> str:
    parts = [body.message.strip()]
    if body.workflow_id:
        parts.append(f"The workflow being edited has id {body.workflow_id}.")
    if body.yaml and body.yaml.strip():
        parts.append(f"The editor currently shows this YAML:\n```yaml\n{body.yaml.rstrip()}\n```")
    return "\n\n".join(parts)


def parse_answer(output: Any) -> tuple[str, str | None]:
    if not isinstance(output, dict) or not str(output.get("reply") or "").strip():
        raise ValueError("the planner answered without a reply")
    yaml = output.get("yaml")
    if yaml is not None and not isinstance(yaml, str):
        raise ValueError("the planner's yaml was not text")
    return str(output["reply"]).strip(), (yaml if yaml and yaml.strip() else None)


MAX_CHOICES = 4


def parse_question(output: Any) -> Question | None:
    """The answer's question with its choices, or None when it has none or one not worth a tap
    (no text, fewer than 2 usable choices): the reply's text stands alone then."""
    asked = output.get("question") if isinstance(output, dict) else None
    if not isinstance(asked, dict) or not str(asked.get("text") or "").strip():
        return None
    raw = asked.get("choices")
    choices = [
        Choice(label=str(c["label"]).strip(), hint=str(c.get("hint") or "").strip())
        for c in (raw if isinstance(raw, list) else [])
        if isinstance(c, dict) and str(c.get("label") or "").strip()
    ][:MAX_CHOICES]
    if len(choices) < 2:
        return None
    return Question(text=str(asked["text"]).strip(), choices=choices)


def _files(files: list[dict[str, Any]]) -> str:
    def one(f: dict[str, Any]) -> str:
        also = f", and beside it {', '.join(f['also'])}" if f.get("also") else ""
        return f"{f['description']} ({f['media_type']}{also})"

    return "; ".join(map(one, files))


def describe(connector: Connector) -> str:
    """One connector as the planner reads it, generated from its Manifest (ADR 0019): about,
    input and output files, params from the JSON Schema with their descriptions, and its planner
    notes."""
    m = connector.manifest
    where = " and ".join(connector.stage_types)
    lines = [f"- {connector.name} ({connector.kind}, in {where} stages): {m['about']}".rstrip()]
    for key in ("inputs", "outputs"):
        if files := m.get(key):
            label = key[:-1] if len(files) == 1 else f"{key}, in order"
            lines.append(f"  {label}: {_files(files)}")
    schema = m.get("params") or {}
    required = set(schema.get("required") or [])
    for name, param in (schema.get("properties") or {}).items():
        said = [
            "required" if name in required else "",
            f"one of {', '.join(map(str, param['enum']))}" if "enum" in param else "",
            f"default {json.dumps(param['default'])}" if "default" in param else "",
            str(param.get("description") or ""),
        ]
        lines.append(f"  params.{name}: {'; '.join(s for s in said if s)}".rstrip(": "))
    if m.get("planner_notes"):
        lines.append(f"  {m['planner_notes']}")
    return "\n".join(lines)


def world_connectors(connectors: Connectors, world_id: str) -> str:
    """Every connector the world can use, each described from its Manifest."""
    return "\n".join(
        [
            "The world's connectors, each with its kind, the stage types that may use it (a"
            " connector stage calls it; a swarm stage lists it in tools), its files, params and"
            " notes:",
            *(describe(c) for c in connectors.list_all(world_id)),
        ]
    )


def typed_inputs(connectors: Connectors, world_id: str) -> str:
    """The planner's view of the world's typed contracts (issue 133): which connector input
    takes which declared type, so it drafts `output_type` on the swarm stage that writes it."""
    lines = [
        f"- {c.name}: input {n + 1} is type {t}"
        for c in connectors.list_all(world_id)
        for n, t in enumerate(c.input_types)
        if t
    ]
    if not lines:
        return ""
    # What a connector says about its types in this world (issue 140), as the voices a world
    # has; the core passes it on unread.
    notes = [
        f"- {c.name}: {note}"
        for c in connectors.list_all(world_id)
        if c.world_types and (note := connectors.for_world(world_id, c)[1])
    ]
    return "\n".join(
        [
            "Typed inputs: a swarm stage that produces a file one of these connector inputs reads"
            " (input, or the nth of inputs) must declare that type as its output_type, as"
            " `output_type: script`; the check refuses the workflow otherwise. The judge then"
            " writes the file in the connector's shape.",
            *lines,
            *(["In this world, the connectors say:", *notes] if notes else []),
        ]
    )


def world_templates(connectors: Connectors, world: Path, world_id: str) -> str:
    """The Templates each Template-capable package has in this world (ADR 0028), by name, so a
    drafted stage can start from one; "" when the world has none."""
    lines = []
    for c in connectors.list_all(world_id):
        if "templates" not in c.manifest:
            continue
        if names := [t.name for t in templates(world, owned_folders([c]))]:
            param = "base" if "build_session" in c.manifest else "project"
            lines.append(f"- {c.name}: {param} is one of {', '.join(names)}")
    if not lines:
        return ""
    return "\n".join(
        [
            "The world's Templates, each a starting point a package's stage may name in its"
            " params instead of the package's starter; leave the param out to use the starter:",
            *lines,
        ]
    )


def router(
    worlds: Worlds, runtime: AgentRuntime, server: MCPServer, connectors: Connectors
) -> APIRouter:
    api = APIRouter(prefix="/api", tags=["planner"])
    allowed = [tool_id(t) for t in TOOLS]

    @api.post("/worlds/{world_id}/planner", responses={404: {}, 502: {}})
    async def chat(world_id: str, body: Message) -> Reply:
        """One turn of the planner chat. 502 when the planner's session fails or does not
        answer in the shape asked; send the message again to retry."""
        world = worlds.get(world_id)
        if world is None:
            raise HTTPException(404, "world not found")
        saves: list[dict[str, Any]] = []
        folder = worlds.folder(world_id)
        spec = SessionSpec(
            system_prompt="\n\n".join(
                filter(
                    None,
                    [
                        SYSTEM,
                        world_connectors(connectors, world_id),
                        typed_inputs(connectors, world_id),
                        world_templates(connectors, folder, world_id),
                        f"The world's id is {world_id}.",
                    ],
                )
            ),
            prompt=_prompt(body),
            cwd=folder,
            plugin=folder,
            tools=await mcp_tools(server, saves),
            allowed=allowed,
            resume=body.session_id,
            max_turns=MAX_TURNS,
            output_schema=ANSWER_SCHEMA,
            model=world.model,  # the world default; None leaves it to the global one
        )
        hooks = _Hooks(allowed)
        try:
            end: SessionEnd = await runtime.run(spec, hooks)
            if end.is_error:
                raise RuntimeError(end.result or "the session failed")
            reply, yaml = parse_answer(end.output)
        except Exception as exc:
            log.warning("planner chat failed in world %s: %s", world_id, exc)
            raise HTTPException(502, f"The planner did not answer: {exc}") from exc
        saved = saves[-1] if saves else None
        if saved is not None and yaml is None:
            yaml = str(saved["yaml"])
        sid = hooks.session_id or end.session_id
        return Reply.model_validate(
            dict(
                reply=reply,
                question=parse_question(end.output),
                yaml=yaml,
                session_id=sid,
                saved=saved,
            )
        )

    return api
