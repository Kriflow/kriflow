/** Test doubles for the browser APIs the pages use: fetch routing and EventSource. */
import { vi } from "vitest";

import type { ArtifactFile } from "../api/events";
import type { Gate, Run } from "../api/runs";
import type { components } from "../api/schema";
import type { Task } from "../api/tasks";

type Handler = (req: Request) => Response | Promise<Response>;

type Connector = components["schemas"]["ConnectorView"];
/** A Connector Package the world enables, as `GET /api/worlds/world_1/connectors` lists it. */
const pkg = (name: string, label: string, kind: Connector["kind"], over: Partial<Connector> = {}): Connector => ({
  id: `package_${name}`,
  world_id: "world_1",
  name,
  kind,
  command: [".venv/bin/python", `${name}.py`],
  url: null,
  credentials: [],
  stage_types: ["connector"],
  about: "",
  created_at: null,
  health: null,
  services: [],
  types: {},
  input_types: [],
  world_types: null,
  label,
  capabilities: [],
  templates: "",
  outputs: [],
  missing: [],
  sign_in: [],
  version: "1.0.0",
  icon: null,
  accepts_login: false,
  ...over,
});
const video = [{ description: "the video", media_type: "video/mp4" }];
/** The default packages as `GET /api/worlds/world_1/connectors` describes them, which every
 * fakeFetch answers unless a test routes it itself. */
export const CONNECTORS: Connector[] = [
  pkg("remotion_render", "Remotion render", "stage", { capabilities: ["templates"], templates: "remotion_templates", outputs: video }),
  pkg("remotion_build", "Remotion build", "stage", { command: [], capabilities: ["build_session", "templates"], templates: "remotion_templates", outputs: video }),
  pkg("youtube", "YouTube", "publish", { capabilities: ["publish"] }),
  pkg("upload_post", "Upload-Post", "publish", { capabilities: ["publish"] }),
  pkg("speech", "Speech", "stage", {
    services: ["engines"],
    outputs: [
      { description: "timings.json, with the takes in narration/ beside it", media_type: "application/json" },
      { description: "the takes, one per scene, in narration/", media_type: "audio/wav" },
    ],
  }),
];

/** Route fetch calls by `METHOD /path`; unmatched calls return 404. Returns the call log. Like
 * the API, every answer carries the event-log position `X-Event-Seq`, 0 unless a route sets it. */
export function fakeFetch(given: Record<string, Handler>) {
  const routes: Record<string, Handler> = { "GET /api/worlds/world_1/connectors": () => Response.json(CONNECTORS), ...given };
  const calls: string[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const req = new Request(input, init);
    const key = `${req.method} ${new URL(req.url).pathname}`;
    calls.push(key);
    const handler = routes[key];
    const response = handler ? await handler(req) : new Response("not found", { status: 404 });
    if (!response.headers.has("X-Event-Seq")) response.headers.set("X-Event-Seq", "0");
    return response;
  });
  return calls;
}

/** A controllable EventSource: `FakeEventSource.emit(type, data)` reaches every open source. */
export class FakeEventSource extends EventTarget {
  static open: FakeEventSource[] = [];
  readonly url: string;
  constructor(url: string) {
    super();
    this.url = url;
    FakeEventSource.open.push(this);
  }
  close() {
    FakeEventSource.open = FakeEventSource.open.filter((s) => s !== this);
  }
  static emit(type: string, data: object) {
    for (const s of FakeEventSource.open) {
      s.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) }));
    }
  }
  static install() {
    FakeEventSource.open = [];
    vi.stubGlobal("EventSource", FakeEventSource);
  }
}

const ts = "2026-10-26T10:00:00+00:00";
type StageView = Run["stages"][number];
export const stage = (
  index: number,
  name: string,
  type: string,
  status: string,
  over: Partial<StageView> = {},
): StageView => ({
  id: `stage_${index}`,
  index,
  name,
  type,
  status: status as StageView["status"],
  started_at: null,
  ended_at: null,
  error: null as string | null,
  notes: [] as string[],
  ...over,
});

/** A run snapshot as the API and `run.updated` carry it. */
export function run(status: Run["status"], stages: StageView[], over = {}): Run {
  return {
    id: "run_1",
    world_id: "world_1",
    workflow_id: "wf_1",
    workflow_version: 2,
    name: "Render then pick",
    status,
    created_at: ts,
    updated_at: ts,
    stages,
    send_backs: 0,
    parent_run_id: null,
    decisions: [],
    budget_usd: null,
    spent_usd: 0,
    over_budget: false,
    baseline: false,
    revision: 0,
    changes: [],
    ...over,
  } as Run;
}

/** A task snapshot as the API and `task.updated` carry it. */
export function task(id: string, status: Task["status"], over: Partial<Task> = {}): Task {
  return {
    id,
    world_id: "world_1",
    run_id: "run_1",
    stage_id: "stage_0",
    title: `Task ${id}`,
    body: "",
    status,
    owner: status === "open" ? null : "gilfoyle",
    added_by: "richard",
    heartbeat_at: status === "claimed" ? ts : null,
    created_at: ts,
    updated_at: ts,
    depends_on: [],
    notes: [],
    ...over,
  };
}

/** An open gate as `GET /api/gates` lists it. */
export function gate(kind: "pick" | "approve" | "confirm" | "budget" | "skill" | "items" | "approve_items" | "posted" | "setup", over: Partial<Gate> = {}): Gate {
  return {
    run_id: "run_1",
    world_id: "world_1",
    run_name: "Weekly short",
    stage_id: "stage_1",
    stage_index: 1,
    stage_name: kind,
    kind,
    ask: {
      pick: "Pick one idea.",
      approve: "Watch it. Approve or send back.",
      confirm: "Publish Tuesday 9am?",
      budget: "The budget of $5.00 is spent ($5.20 so far, an estimate). Add money to go on, or abort.",
      skill: "The retro read this run and proposes a change. Approve it, edit it, or reject it.",
      items: "1 of 3 items did not finish. Retry them, continue without them, or abort.",
      approve_items: "2 of 3 items wait for review. Approve each item, or send it back with a note to make it again.",
      posted: "YouTube was cut off while posting and could not check whether it posted. Look for it on YouTube, then answer.",
      setup: "youtube needs sign-in on the Connectors page",
    }[kind],
    opened_at: ts,
    send_backs_left: 2,
    max_send_backs: 2,
    earlier_stages: ["research"],
    parent_run_id: null,
    picks: 1,
    ...over,
  };
}

/** An artifact as `GET /api/runs/run_1/artifacts` lists it. */
export const artifact = (over: Partial<ArtifactFile>): ArtifactFile => ({
  name: "idea-x.md",
  path: "runs/run_1/stage_0/artifacts/idea-x.md",
  type: "idea",
  author: "judge",
  title: "X",
  fields: {},
  body: "",
  run_id: "run_1",
  stage: "stage_0",
  created: "2026-10-26T10:00:00+00:00",
  pinned: false,
  size: 0,
  ...over,
});
