import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { page } from "vitest/browser";

import "../index.css";

import { CONNECTORS, FakeEventSource, fakeFetch } from "../test/fakes";
import { answerConfirm, mountAt } from "../test/mount";

const STARTER = `name: Weekly short
budget_usd: 5
stages:
  - swarm: research
    goal: Find 5 short-form video ideas trending this week. Check the graph for what we already published.
    done_when: 5 ideas ranked, each with a hook line and a why
    tools: [web_search, graph]
    output_type: list[idea]
  - gate: pick
    ask: Pick one idea. Optional note for the script.
    kind: pick
`;
const BRIEF = `name: Research brief
stages:
  - swarm: research
    goal: Research <your question>.
    done_when: brief.md cites 3 sources
    produces: [brief.md]
`;
const starters = [
  { name: "Weekly short", about: "Five ranked video ideas, then you pick one.", yaml: STARTER },
  { name: "Research brief", about: "One swarm researches a question and writes a cited brief.", yaml: BRIEF },
];
/** Every route here answers the starter workflows too, as a new workflow loads them. */
const fake = (routes: Parameters<typeof fakeFetch>[0]) =>
  fakeFetch({ "GET /api/workflows/starters": () => Response.json(starters), ...routes });

const video = {
  id: "world_1",
  name: "Video",
  purpose: "Weekly shorts.",
  created_at: "2026-10-26T10:00:00+00:00",
};
const model = {
  name: "Weekly short",
  stages: [
    { type: "swarm", name: "research", goal: "g", done_when: "d" },
    { type: "gate", name: "pick", ask: "a", kind: "pick" },
  ],
};
const v1 = {
  id: "wfv_1",
  workflow_id: "wf_1",
  number: 1,
  yaml: STARTER,
  created_at: video.created_at,
  model,
};
const publishProblem = {
  rule: "publish_without_gate",
  message: "publish connector 'youtube' must come right after a gate",
  stage: "youtube",
};
const yamlProblem = { rule: "yaml", message: "not valid YAML at line 2: bad", stage: null };

/** A check endpoint that answers from the YAML it receives: broken text gets violations. */
async function check(req: Request) {
  const { yaml } = (await req.json()) as { yaml: string };
  if (yaml.includes("youtube")) return Response.json({ violations: [publishProblem], model });
  if (yaml.includes("[[")) return Response.json({ violations: [yamlProblem], model: null });
  return Response.json({ violations: [], model: { ...model, name: yaml.split("\n")[0]?.slice(6) } });
}

beforeEach(async () => {
  FakeEventSource.install();
  await page.viewport(1280, 800);
});
afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("a new workflow opens on Stages: each step with what it does, needs and makes, and a quiet checks line", async () => {
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new");
  await expect.element(screen.getByRole("heading", { name: "Weekly short", level: 1 })).toBeVisible();
  await expect.element(screen.getByRole("tab", { name: "Stages" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("tab", { name: "Scorecard" }).elements()).toHaveLength(0);
  expect(screen.getByLabelText("Workflow YAML").elements()).toHaveLength(0);
  const rows = screen.getByTestId("stage-rows").getByRole("button");
  await expect.element(rows.first()).toMatchTextContent(/swarm.*research.*Find 5 short-form.*makes list\[idea\]/);
  await expect.element(rows.nth(1)).toMatchTextContent(/gate.*pick.*Pick one idea.*needs list\[idea\].*makes list\[idea\] \(one picked\)/);
  await expect.element(rows.first()).toHaveAttribute("aria-current", "true");
  await expect.element(screen.getByTestId("stage-contract")).toMatchTextContent(/Needs.*nothing, it starts the run.*Makes.*list\[idea\]/);
  await expect.element(screen.getByTestId("problems")).toHaveTextContent("Checks pass: every step gets the type it needs.");
  await expect.element(screen.getByText("Version 1 is created when you save.")).toBeVisible();
  await expect.element(screen.getByRole("button", { name: "Save as version 1" })).toBeEnabled();

  await screen.getByRole("tab", { name: "YAML" }).click();
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(STARTER);
});

test("violations appear inline as you type and block saving until fixed", async () => {
  const calls = fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new?tab=yaml");
  const editor = screen.getByLabelText("Workflow YAML");
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(/Checks pass/);

  await editor.fill(`${STARTER}  - connector: youtube\n`);
  await expect.element(screen.getByRole("heading", { name: "1 problem to fix before saving" })).toBeVisible();
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(
    /youtube: publish connector 'youtube' must come right after a gate/,
  );
  await expect.element(screen.getByRole("button", { name: "Save as version 1" })).toBeDisabled();

  await editor.fill("name: [[\n");
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(/not valid YAML at line 2/);
  await screen.getByRole("tab", { name: "Stages" }).click();
  await expect.element(screen.getByTestId("stages-unavailable")).toBeVisible();
  await screen.getByRole("tab", { name: "YAML" }).click();

  await editor.fill(STARTER);
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(/Checks pass/);
  await expect.element(screen.getByRole("button", { name: "Save as version 1" })).toBeEnabled();
  expect(calls.filter((c) => c.startsWith("POST /api/worlds/world_1/workflows/check")).length).toBeGreaterThan(2);
});

test("saving a new workflow posts the YAML and stays in its editor with the version stamp", async () => {
  let posted: unknown = null;
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
    "POST /api/worlds/world_1/workflows": async (req) => {
      posted = await req.json();
      return Response.json(v1, { status: 201 });
    },
    "GET /api/workflows/wf_1/versions": () => Response.json([v1]),
  });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/new");
  await screen.getByRole("button", { name: "Save as version 1" }).click();
  await expect.element(screen.getByTestId("versions")).toMatchTextContent(/v1/);
  expect(posted).toEqual({ yaml: STARTER });
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_1");
  await expect.element(screen.getByRole("button", { name: "Save as version 2" })).toBeDisabled();
  await expect.element(screen.getByTestId("check-status")).toHaveTextContent(
    "Saved as version 1; runs already started keep their version.",
  );
  await expect.element(screen.getByRole("tab", { name: "Stages" })).toHaveAttribute("aria-selected", "true");
});

test("what is typed while a new workflow's first save is in flight stays the draft", async () => {
  let release = () => {};
  const held = new Promise<void>((r) => (release = r));
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
    "POST /api/worlds/world_1/workflows": async () => {
      await held;
      return Response.json(v1, { status: 201 });
    },
    "GET /api/workflows/wf_1/versions": () => Response.json([v1]),
  });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/new?tab=yaml");
  await screen.getByRole("button", { name: "Save as version 1" }).click();
  const yaml = screen.getByRole("textbox", { name: "Workflow YAML" });
  await yaml.fill(STARTER.replace("Weekly short", "Weekly long"));
  release();
  await expect.element(screen.getByTestId("versions")).toMatchTextContent(/v1/);
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_1");
  await expect.element(yaml).toHaveValue(STARTER.replace("Weekly short", "Weekly long"));
  await expect.element(screen.getByRole("button", { name: "Save as version 2" })).toBeEnabled();
});

test("an existing workflow loads its latest version, saves a new one and can open old ones", async () => {
  const v2 = { ...v1, id: "wfv_2", number: 2, yaml: STARTER.replace("Weekly short", "Daily short") };
  const versions = [v1, v2];
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
    "GET /api/workflows/wf_1/versions": () => Response.json(versions),
    "POST /api/workflows/wf_1/versions": async (req) => {
      const { yaml } = (await req.json()) as { yaml: string };
      const v3 = { ...v1, id: "wfv_3", number: 3, yaml };
      versions.push(v3);
      return Response.json(v3, { status: 201 });
    },
  });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/wf_1");
  await expect.element(screen.getByRole("heading", { name: "Daily short v2", level: 1 })).toBeVisible();
  await screen.getByRole("tab", { name: "YAML" }).click();
  expect(router.state.location.search).toEqual({ tab: "yaml" });
  const editor = screen.getByLabelText("Workflow YAML");
  await expect.element(editor).toHaveValue(v2.yaml);
  await expect.element(screen.getByTestId("versions")).toMatchTextContent(/v2.*open.*v1.*Open v1/);
  await expect.element(screen.getByRole("button", { name: "Save as version 3" })).toBeDisabled();

  await screen.getByRole("button", { name: "Open v1" }).click();
  await expect.element(editor).toHaveValue(STARTER);
  await expect.element(screen.getByTestId("check-status")).toHaveTextContent("Unsaved changes. Checks pass.");
  // the status carries its glyph: a check once the checks pass
  expect(screen.getByTestId("save-bar").element().querySelector(".save-status > .i-check")).not.toBeNull();
  await expect.element(screen.getByTestId("versions")).toMatchTextContent(/v2.*Open v2.*v1.*open/);
  await editor.fill(`${STARTER}# v3\n`);
  await screen.getByRole("button", { name: "Save as version 3" }).click();
  await expect.element(screen.getByTestId("check-status")).toHaveTextContent(
    "Saved as version 3; runs already started keep their version.",
  );
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_1");
  await expect.element(screen.getByTestId("versions")).toMatchTextContent(/v3.*open.*v2.*Open v2.*v1.*Open v1/);
  await expect.element(screen.getByRole("button", { name: "Save as version 4" })).toBeDisabled();
});

test("a save the API refuses shows its violations inline", async () => {
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": () => Response.json({ violations: [], model }),
    "POST /api/worlds/world_1/workflows": () =>
      Response.json({ violations: [publishProblem], model: null }, { status: 422 }),
  });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/new");
  await screen.getByRole("button", { name: "Save as version 1" }).click();
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(/must come right after a gate/);
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/new");
});

test("a warning shows beside passing checks and does not block saving", async () => {
  const pickOne = {
    rule: "pick_one",
    message: "pick gate 'pick' follows swarm stage 'research', whose output_type idea keeps only its best item",
    stage: "pick",
  };
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": () => Response.json({ violations: [], warnings: [pickOne], model }),
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new");
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(/Checks pass/);
  await expect.element(screen.getByRole("heading", { name: "1 warning: it saves, but check it" })).toBeVisible();
  await expect.element(screen.getByTestId("warnings")).toMatchTextContent(/pick: pick gate 'pick' follows.*pick_one/);
  await expect.element(screen.getByRole("button", { name: "Save as version 1" })).toBeEnabled();
});

test("on a phone an archived workflow opened by link says so with Restore, and follows archive and restore live", async () => {
  await page.viewport(390, 844);
  const ts = video.created_at;
  const restored: string[] = [];
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
    "GET /api/workflows/wf_1": () => Response.json({ id: "wf_1", world_id: "world_1", name: "Weekly short", current_version: 1, created_at: ts, archived_at: ts }),
    "GET /api/workflows/wf_1/versions": () => Response.json([v1]),
    "POST /api/workflows/wf_1/restore": () => {
      restored.push("wf_1");
      return Response.json({ id: "wf_1", world_id: "world_1", name: "Weekly short", current_version: 1, created_at: ts, archived_at: null });
    },
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/wf_1");
  const note = screen.getByTestId("archived");
  await expect.element(note).toMatchTextContent(/archived.*new runs of it are refused/i);
  const restore = note.getByRole("button", { name: "Restore" });
  expect(restore.element().getBoundingClientRect().height).toBeGreaterThanOrEqual(44);
  await restore.click();
  await expect.element(note).not.toBeInTheDocument();
  expect(restored).toEqual(["wf_1"]);

  // Archived or restored elsewhere (another tab, the phone): this page follows at once.
  await expect.poll(() => FakeEventSource.open.length).toBeGreaterThan(0);
  FakeEventSource.emit("workflow.archived", { payload: { workflow_id: "wf_1", name: "Weekly short" } });
  await expect.element(screen.getByTestId("archived")).toBeVisible();
  FakeEventSource.emit("workflow.archived", { payload: { workflow_id: "wf_2", name: "Other" } });
  FakeEventSource.emit("workflow.restored", { payload: { workflow_id: "wf_1", name: "Weekly short" } });
  await expect.element(screen.getByTestId("archived")).not.toBeInTheDocument();
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
});

test("a workflow that no longer exists is an alert", async () => {
  fake({ "GET /api/worlds/world_1": () => Response.json(video) });
  const { screen } = await mountAt("/worlds/world_1/workflows/wf_gone");
  await expect.element(screen.getByRole("alert")).toMatchTextContent(/Could not load this workflow/);
});

const planned = `name: Weekly short
schedule: 0 8 * * 1
stages:
  - swarm: research
    goal: Find 5 ideas.
    done_when: 5 ideas ranked
  - gate: pick
    ask: Pick one.
    kind: pick
`;

test("the stage list edits the same text the YAML view shows: fields, order, add, remove", async () => {
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds": () => Response.json([video]),
    "POST /api/worlds/world_1/workflows/check": check,
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new");
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(/Checks pass/);
  await expect.element(screen.getByTestId("stage-rows")).toMatchTextContent(/swarm.*gate/);
  await expect.element(screen.getByLabelText("Goal of research")).toHaveValue(
    "Find 5 short-form video ideas trending this week. Check the graph for what we already published.",
  );
  await expect.element(screen.getByLabelText("Tools of research")).toHaveValue("web_search, graph");

  await screen.getByLabelText("Done when of research").fill("3 ideas ranked");
  await screen.getByLabelText("Tools of research").fill("web_search");
  // ADR 0020: a swarm stage runs one agent unless it says more.
  await expect.element(screen.getByLabelText("Agents of research")).toHaveAttribute("placeholder", "1");
  await screen.getByLabelText("Agents of research").fill("3");
  await screen.getByTestId("stage-rows").getByRole("button", { name: /pick/ }).click();
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/pick.*gate/);
  await screen.getByLabelText("Move pick up").click();
  await expect.element(screen.getByTestId("stage-rows")).toMatchTextContent(/gate.*swarm/);
  // the selection follows the moved stage
  await expect.element(screen.getByTestId("stage-rows").getByRole("button").first()).toHaveAttribute("aria-current", "true");
  await screen.getByLabelText("Remove pick").click();
  await screen.getByLabelText("Stage type to add").selectOptions("connector");
  await screen.getByRole("button", { name: "Add stage" }).click();
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/new step.*connector/);

  await screen.getByRole("tab", { name: "YAML" }).click();
  const yaml = screen.getByLabelText("Workflow YAML");
  await expect.element(yaml).toHaveValue(
    `name: Weekly short
budget_usd: 5
stages:
  - swarm: research
    goal: Find 5 short-form video ideas trending this week. Check the graph for what we already published.
    done_when: 3 ideas ranked
    tools: [ web_search ]
    output_type: list[idea]
    agents: 3
  - connector: new step
    calls: ""
`,
  );

  // and the other way round: YAML typed by hand lands in the list
  await yaml.fill(planned);
  await screen.getByRole("tab", { name: "Stages" }).click();
  await screen.getByTestId("stage-rows").getByRole("button", { name: /pick/ }).click();
  await expect.element(screen.getByLabelText("Ask of pick")).toHaveValue("Pick one.");
  await expect.element(screen.getByLabelText("Schedule (cron, UTC)")).toHaveValue("0 8 * * 1");
});

test("a connector stage whose package has Templates picks one as its base; the starter removes it", async () => {
  const template = (name: string, folder: string) => ({
    name,
    folder,
    path: `assets/${folder}/${name}/`,
    bytes: 1024,
    origin: "upload",
    run_id: "",
    stage: "",
    added: video.created_at,
  });
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
    "GET /api/worlds/world_1/templates": () =>
      Response.json([template("cat_kit", "remotion_templates"), template("slides", "hyperframes_templates")]),
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new?tab=yaml");
  await screen
    .getByLabelText("Workflow YAML")
    .fill("name: Clip\nstages:\n  - connector: make\n    calls: remotion_build\n  - connector: voice\n    calls: speech\n");
  await screen.getByRole("tab", { name: "Stages" }).click();

  const picker = screen.getByLabelText("Template of make");
  await expect.element(picker).toHaveValue("");
  const options = picker.getByRole("option").elements().map((o) => o.textContent);
  expect(options).toEqual(["The package's starter", "cat_kit"]);
  await picker.selectOptions("cat_kit");
  await screen.getByRole("tab", { name: "YAML" }).click();
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(
    "name: Clip\nstages:\n  - connector: make\n    calls: remotion_build\n    params:\n      base: cat_kit\n  - connector: voice\n    calls: speech\n",
  );

  await screen.getByRole("tab", { name: "Stages" }).click();
  await screen.getByLabelText("Template of make").selectOptions("The package's starter");
  await screen.getByRole("tab", { name: "YAML" }).click();
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(
    "name: Clip\nstages:\n  - connector: make\n    calls: remotion_build\n  - connector: voice\n    calls: speech\n",
  );

  // a package without the Capability offers no picker
  await screen.getByRole("tab", { name: "Stages" }).click();
  await screen.getByTestId("stage-rows").getByRole("button", { name: /voice/ }).click();
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/voice.*connector/);
  expect(screen.getByLabelText("Template of voice").elements()).toHaveLength(0);
});

test("a stage whose package accepts a login picks one of the world's logins as chips; None takes it out", async () => {
  const login = (name: string, last: object | null = null) => ({
    name,
    domains: ["admin.myshop.com"],
    username: "ana",
    has_totp: false,
    has_session: false,
    created_at: video.created_at,
    updated_at: video.created_at,
    rotated_at: video.created_at,
    last_used_at: null,
    workflows: [],
    last_use: last,
  });
  const used = { run_id: "run_1", stage_id: "s", run_name: "Pilot", stage_name: "sign", package: "browser", result: "signed_in", at: video.created_at };
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
    "GET /api/worlds/world_1/logins": () => Response.json([login("shop_admin", used), login("supplier")]),
    "GET /api/worlds/world_1/connectors": () =>
      Response.json([...CONNECTORS, { ...CONNECTORS[4], name: "browser", label: "Browser", stage_types: ["swarm", "connector"], accepts_login: true }]),
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new?tab=yaml");
  await screen
    .getByLabelText("Workflow YAML")
    .fill("name: Shop\nstages:\n  - connector: order\n    calls: browser\n  - swarm: look\n    goal: g\n    done_when: d\n    tools: [browser]\n  - connector: voice\n    calls: speech\n");
  await screen.getByRole("tab", { name: "Stages" }).click();

  const chips = screen.getByRole("group", { name: "Login of order" });
  expect(chips.getByRole("radio").elements().map((r) => (r as HTMLInputElement).value)).toEqual(["", "shop_admin", "supplier"]);
  await chips.getByRole("radio", { name: "shop_admin" }).click();
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/Last time: Signed in/);
  await screen.getByTestId("stage-rows").getByRole("button", { name: /look/ }).click();
  await screen.getByRole("group", { name: "Login of look" }).getByRole("radio", { name: "supplier" }).click();
  await screen.getByRole("tab", { name: "YAML" }).click();
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(
    "name: Shop\nstages:\n  - connector: order\n    calls: browser\n    params:\n      login: shop_admin\n  - swarm: look\n    goal: g\n    done_when: d\n    tools: [ browser ]\n    login: supplier\n  - connector: voice\n    calls: speech\n",
  );

  await screen.getByRole("tab", { name: "Stages" }).click();
  await screen.getByTestId("stage-rows").getByRole("button", { name: /order/ }).click();
  await screen.getByRole("group", { name: "Login of order" }).getByRole("radio", { name: "None" }).click();
  // a package that takes no login offers no picker
  await screen.getByTestId("stage-rows").getByRole("button", { name: /voice/ }).click();
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/voice.*connector/);
  expect(screen.getByRole("group", { name: "Login of voice" }).elements()).toHaveLength(0);
  await screen.getByRole("tab", { name: "YAML" }).click();
  await expect.element(screen.getByLabelText("Workflow YAML")).toBeVisible();
  expect((screen.getByLabelText("Workflow YAML").element() as HTMLTextAreaElement).value).not.toContain("shop_admin");
});

test("a direct render stage picks one of its package's Templates as its project", async () => {
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
    "GET /api/worlds/world_1/templates": () =>
      Response.json([
        { name: "cat_kit", folder: "remotion_templates", path: "assets/remotion_templates/cat_kit/", bytes: 1, origin: "upload", run_id: "", stage: "", added: video.created_at },
        { name: "slides", folder: "hyperframes_templates", path: "assets/hyperframes_templates/slides/", bytes: 1, origin: "upload", run_id: "", stage: "", added: video.created_at },
      ]),
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new?tab=yaml");
  await screen.getByLabelText("Workflow YAML").fill("name: Clip\nstages:\n  - connector: render\n    calls: remotion_render\n");
  await screen.getByRole("tab", { name: "Stages" }).click();

  // it renders a Template in place, so it has no starter to fall back on
  const picker = screen.getByLabelText("Template of render");
  const options = picker.getByRole("option").elements().map((o) => o.textContent);
  expect(options).toEqual(["Pick a Template", "cat_kit"]);
  await picker.selectOptions("cat_kit");
  await screen.getByRole("tab", { name: "YAML" }).click();
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(
    "name: Clip\nstages:\n  - connector: render\n    calls: remotion_render\n    params:\n      project: cat_kit\n",
  );
});

test("a schedule shows its next run from the check, in the list and the aside", async () => {
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds": () => Response.json([video]),
    "POST /api/worlds/world_1/workflows/check": async (req) => {
      const { yaml } = (await req.json()) as { yaml: string };
      const timed = yaml.includes("schedule:");
      return Response.json({
        violations: [],
        model: { ...model, schedule: timed ? "0 8 * * 1" : null },
        next_run_at: timed ? "2026-11-02T08:00:00+00:00" : null,
      });
    },
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new");
  await expect.element(screen.getByTestId("schedule")).toMatchTextContent(/None\. Add a cron schedule/);
  await screen.getByRole("tab", { name: "Stages" }).click();
  await expect.element(screen.getByTestId("next-run")).toHaveTextContent("Runs only when you start it.");
  await screen.getByLabelText("Schedule (cron, UTC)").fill("0 8 * * 1");
  const when = new Date("2026-11-02T08:00:00+00:00").toLocaleString();
  await expect.element(screen.getByTestId("next-run")).toHaveTextContent(`Next run ${when}`);
  await expect.element(screen.getByTestId("schedule")).toMatchTextContent(/0 8 \* \* 1.*Next run/);
  await screen.getByRole("tab", { name: "YAML" }).click();
  const yaml = screen.getByLabelText("Workflow YAML").element() as HTMLTextAreaElement;
  expect(yaml.value).toMatch(/schedule: ["']?0 8 \* \* 1["']?\n/);
});

test("a stage's not_before and the schedule's skip_when_live edit the YAML, and the check's refusal shows", async () => {
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds": () => Response.json([video]),
    "POST /api/worlds/world_1/workflows/check": async (req) => {
      const { yaml } = (await req.json()) as { yaml: string };
      const bad = yaml.includes("Mars/Base");
      return Response.json({
        violations: bad ? [{ rule: "schema", message: "not_before names an unknown timezone 'Mars/Base', use an IANA name", stage: "research" }] : [],
        model,
        next_run_at: yaml.includes("schedule:") ? "2026-11-02T08:00:00+00:00" : null,
      });
    },
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new");
  await screen.getByRole("tab", { name: "Stages" }).click();
  await screen.getByLabelText("Schedule (cron, UTC)").fill("0 8 * * 1");
  await screen.getByLabelText("Skip a tick while a run of it is working").click();
  await expect.element(screen.getByTestId("schedule")).toMatchTextContent(/A tick is skipped while a run of it is working, not while it waits at a gate\./);
  await screen.getByLabelText("Not before (17:00 America/Toronto) of research").fill("17:00 Mars/Base");
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(/research: not_before names an unknown timezone 'Mars\/Base'/);
  await screen.getByLabelText("Not before (17:00 America/Toronto) of research").fill("17:00 America/Toronto");
  await expect.element(screen.getByTestId("problems")).toMatchTextContent(/Checks pass/);
  await screen.getByRole("tab", { name: "YAML" }).click();
  const yaml = screen.getByLabelText("Workflow YAML").element() as HTMLTextAreaElement;
  expect(yaml.value).toMatch(/skip_when_live: true\n/);
  expect(yaml.value).toMatch(/not_before: 17:00 America\/Toronto\n/);
});

test("the planner drafts through its endpoint and its YAML becomes the editor's text", async () => {
  const sent: unknown[] = [];
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds": () => Response.json([video]),
    "POST /api/worlds/world_1/workflows/check": check,
    "POST /api/worlds/world_1/planner": async (req) => {
      const body = (await req.json()) as { message: string; session_id: string | null };
      sent.push(body);
      if (body.message.startsWith("Save")) {
        return Response.json({
          reply: "Saved as version 1.",
          yaml: planned, // the API fills it from the saved version
          session_id: "session-1",
          saved: { ...v1, yaml: planned, model: { ...model, name: "Weekly short" } },
        });
      }
      return Response.json({ reply: "Here is a draft.", yaml: planned, session_id: "session-1", saved: null });
    },
    "GET /api/workflows/wf_1/versions": () => Response.json([{ ...v1, yaml: planned }]),
  });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/new");
  await screen.getByRole("tab", { name: "Planner" }).click();
  await screen.getByRole("textbox", { name: /^Answer, or tell Planner what to change/ }).fill("A weekly short, I pick the idea.");
  await screen.getByRole("button", { name: "Send" }).click();
  await expect.element(screen.getByRole("log", { name: "Conversation" })).toMatchTextContent(/You.*A weekly short.*Planner.*Here is a draft\./);
  await expect.element(screen.getByTestId("check-status")).toMatchTextContent(/Planner updated the draft/);
  expect(sent[0]).toMatchObject({ message: "A weekly short, I pick the idea.", yaml: STARTER, workflow_id: null, session_id: null });

  await screen.getByRole("tab", { name: "YAML" }).click();
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(planned);

  await screen.getByRole("tab", { name: "Planner" }).click();
  await screen.getByRole("textbox", { name: /^Answer, or tell Planner what to change/ }).fill("Save it.");
  await screen.getByRole("button", { name: "Send" }).click();
  await expect.element(screen.getByRole("log", { name: "Conversation" })).toMatchTextContent(/Saved as version 1\./);
  expect(sent[1]).toMatchObject({ message: "Save it.", yaml: planned, session_id: "session-1" });
  await expect.element(screen.getByTestId("versions")).toMatchTextContent(/v1/);
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_1");
  await expect.element(screen.getByTestId("check-status")).toMatchTextContent(/^Saved as version 1;/);
});

test("a planner that does not answer is an alert and the message stays to resend", async () => {
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds": () => Response.json([video]),
    "POST /api/worlds/world_1/workflows/check": check,
    "POST /api/worlds/world_1/planner": () =>
      Response.json({ detail: "The planner did not answer: the claude process died." }, { status: 502 }),
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new");
  await screen.getByRole("tab", { name: "Planner" }).click();
  const field = screen.getByRole("textbox", { name: /^Answer, or tell Planner what to change/ });
  await field.fill("Hello");
  await screen.getByRole("button", { name: "Send" }).click();
  // The message stays in the log, not lost: Retry sends it again, Edit puts it back to change.
  await expect.element(screen.getByRole("alert")).toMatchTextContent(/Not sent: The planner did not answer: the claude process died\./);
  await expect.element(field).toHaveValue("");
  await screen.getByRole("button", { name: "Edit" }).click();
  await expect.element(field).toHaveValue("Hello");
  await expect.element(screen.getByRole("alert")).not.toBeInTheDocument();
});

test("copying puts the workflow in another world and keeps you here, with a link to the copy", async () => {
  const other = { ...video, id: "world_2", name: "Marketing" };
  let copied: unknown = null;
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds/world_2": () => Response.json(other),
    "GET /api/worlds": () => Response.json([video, other]),
    "POST /api/worlds/world_1/workflows/check": check,
    "POST /api/worlds/world_2/workflows/check": check,
    "GET /api/workflows/wf_1/versions": () => Response.json([v1]),
    "GET /api/workflows/wf_9/versions": () => Response.json([{ ...v1, id: "wfv_9", workflow_id: "wf_9" }]),
    "POST /api/workflows/wf_1/copy": async (req) => {
      copied = await req.json();
      return Response.json({ ...v1, id: "wfv_9", workflow_id: "wf_9" }, { status: 201 });
    },
  });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/wf_1");
  await screen.getByRole("button", { name: "Copy to another world" }).click();
  const item = screen.getByRole("menuitem", { name: /Marketing/ });
  await expect.element(item).toHaveTextContent("MarketingCreates a copy there; you stay here");
  await item.click();
  await expect.element(screen.getByTestId("copied")).toMatchTextContent(/Copied to Marketing as a new workflow at version 1/);
  expect(copied).toEqual({ world_id: "world_2" });
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_1");
  await expect
    .element(screen.getByRole("link", { name: "Open the copy" }))
    .toHaveAttribute("href", "/worlds/world_2/workflows/wf_9");
});

test("a copy the other world refuses names what it lacks", async () => {
  const other = { ...video, id: "world_2", name: "Marketing" };
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds": () => Response.json([video, other]),
    "POST /api/worlds/world_1/workflows/check": check,
    "GET /api/workflows/wf_1/versions": () => Response.json([v1]),
    "POST /api/workflows/wf_1/copy": () =>
      Response.json(
        { violations: [{ rule: "unknown_connector", message: "no connector named 'render_video'", stage: "render" }], model: null },
        { status: 422 },
      ),
  });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/wf_1");
  await screen.getByRole("button", { name: "Copy to another world" }).click();
  await screen.getByRole("menuitem", { name: /Marketing/ }).click();
  await expect.element(screen.getByRole("alert")).toMatchTextContent(/cannot run this workflow yet: no connector named 'render_video'/);
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_1");
});

const THREE = `name: Weekly short
stages:
  - swarm: research
    goal: Find 5 ideas.
    done_when: 5 ideas ranked
    output_type: list[idea]
  - swarm: draft
    goal: Write the script.
    done_when: a script
  - gate: pick
    ask: Pick one.
    kind: pick
`;
const three = { ...v1, yaml: THREE };
/** A phone's app: the shell's own fetches and a 3-stage workflow at version 1. */
const phoneApp = (routes: Parameters<typeof fakeFetch>[0] = {}) =>
  fake({
    "GET /api/worlds": () => Response.json([video]),
    "GET /api/gates": () => Response.json([]),
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/workflows/wf_1/versions": () => Response.json([three]),
    "POST /api/worlds/world_1/workflows/check": check,
    ...routes,
  });
const bottom = (el: Element) => el.getBoundingClientRect().bottom;

test("on a phone a stage opens in a sheet, its edit lands in the draft and the pinned bar saves it", async () => {
  await page.viewport(390, 844);
  let posted = "";
  phoneApp({
    "POST /api/workflows/wf_1/versions": async (req) => {
      posted = ((await req.json()) as { yaml: string }).yaml;
      return Response.json({ ...v1, id: "wfv_2", number: 2, yaml: posted }, { status: 201 });
    },
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/wf_1");
  await expect.element(screen.getByRole("heading", { name: "Weekly short v1", level: 1 })).toBeVisible();
  expect(screen.getByText("Edit on a larger screen.").elements()).toHaveLength(0);
  const save = screen.getByRole("button", { name: "Save as version 2" });
  await expect.element(save).toBeDisabled();
  await expect.element(screen.getByTestId("check-status")).toHaveTextContent("Everything here is saved.");
  // the save bar sits in view, right above the tab bar
  const bar = screen.getByTestId("save-bar").element();
  expect(bottom(bar)).toBeLessThanOrEqual(document.querySelector(".tabbar")!.getBoundingClientRect().top + 1);
  expect(bottom(bar)).toBeLessThanOrEqual(844);

  // no stage panel in the page; a tap on a row opens its sheet
  expect(screen.getByLabelText("Goal of draft").elements()).toHaveLength(0);
  await screen.getByTestId("stage-rows").getByRole("button", { name: /draft/ }).click();
  const sheet = screen.getByRole("dialog", { name: "Stage settings" });
  await expect.element(sheet).toBeVisible();
  for (const label of ["Name of stage 2", "Goal of draft", "Done when of draft", "Tools of draft", "Output type of draft", "Produces of draft", "Graphs of draft", "Agents of draft"]) {
    await expect.element(sheet.getByLabelText(label)).toBeVisible();
  }
  await expect.element(sheet.getByTestId("stage-contract")).toMatchTextContent(/Needs.*list\[idea\]/);
  await expect.element(sheet.getByRole("button", { name: "Move draft up" })).toHaveTextContent("Move up");
  await sheet.getByLabelText("Goal of draft").fill("Write a 30 second script.");
  await sheet.getByRole("button", { name: "Done" }).click();
  await expect.poll(() => sheet.elements().length).toBe(0); // closed, out of the accessibility tree
  await expect.element(screen.getByTestId("stage-rows")).toMatchTextContent(/draft.*Write a 30 second script\./);
  await expect.element(save).toBeEnabled();
  await expect.element(screen.getByTestId("check-status")).toHaveTextContent("Unsaved changes. Checks pass.");
  await save.click();
  await expect.element(screen.getByTestId("check-status")).toMatchTextContent(/^Saved as version 2;/);
  expect(posted).toContain("goal: Write a 30 second script.");
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
});

test("on a phone a stage is added from its chip, a gate's kind is three segments, and a removal undoes", async () => {
  await page.viewport(390, 844);
  phoneApp();
  const { screen } = await mountAt("/worlds/world_1/workflows/wf_1");
  const rows = screen.getByTestId("stage-rows");
  await expect.element(rows).toMatchTextContent(/research.*draft.*pick/);
  expect(screen.getByLabelText("Stage type to add").elements()).toHaveLength(0);
  const chips = screen.getByRole("group", { name: "Add a stage" }).getByRole("button");
  expect(chips.elements().map((b) => b.textContent)).toEqual(["+ Swarm", "+ Gate", "+ Connector", "+ Workflow"]);
  for (const b of chips.elements()) expect(b.getBoundingClientRect().height).toBeGreaterThanOrEqual(44);

  await screen.getByRole("button", { name: "+ Gate" }).click();
  const sheet = screen.getByRole("dialog", { name: "Stage settings" });
  await expect.element(sheet.getByTestId("stage-panel")).toMatchTextContent(/review.*gate/);
  await expect.element(sheet.getByRole("radio", { name: "approve" })).toBeChecked();
  expect(sheet.getByRole("radio").elements()).toHaveLength(3);
  await sheet.getByRole("radio", { name: "pick" }).click();
  await expect.element(sheet.getByRole("radio", { name: "pick" })).toBeChecked();
  await sheet.getByRole("button", { name: "Move review up" }).click();
  await expect.element(rows).toMatchTextContent(/research.*draft.*review.*pick/);
  await expect.element(sheet.getByRole("button", { name: "Move review up" })).toBeEnabled();

  await sheet.getByRole("button", { name: "Remove review" }).click();
  await expect.poll(() => sheet.elements().length).toBe(0); // closed, out of the accessibility tree
  await expect.element(screen.getByTestId("check-status")).toHaveTextContent("Removed review.");
  await expect.element(rows).not.toHaveTextContent("review");
  await screen.getByRole("button", { name: "Undo" }).click();
  await expect.element(rows).toMatchTextContent(/research.*draft.*review.*pick/);
  expect(screen.getByRole("button", { name: "Undo" }).elements()).toHaveLength(0);

  await screen.getByRole("tab", { name: "YAML" }).click();
  const yaml = screen.getByLabelText("Workflow YAML").element() as HTMLTextAreaElement;
  expect(yaml.value).toMatch(/- gate: review\n {4}ask: Approve\?\n {4}kind: pick\n {2}- gate: pick\n/);
});

test("on a phone an edit after a removal retires its Undo, and an emptied stage name keeps the stage's type", async () => {
  await page.viewport(390, 844);
  phoneApp();
  const { screen } = await mountAt("/worlds/world_1/workflows/wf_1");
  const rows = screen.getByTestId("stage-rows");
  await rows.getByRole("button", { name: /research/ }).click();
  const sheet = screen.getByRole("dialog", { name: "Stage settings" });
  await sheet.getByRole("button", { name: "Remove research" }).click();
  await expect.element(screen.getByRole("button", { name: "Undo" })).toBeVisible();
  await rows.getByRole("button", { name: /draft/ }).click();
  await sheet.getByLabelText("Goal of draft").fill("Write it twice.");
  // Undo would restore the text from before the removal and drop this goal, so it goes
  await expect.poll(() => screen.getByRole("button", { name: "Undo" }).elements().length).toBe(0);

  await sheet.getByLabelText("Name of stage 1").fill("");
  await expect.element(sheet.getByLabelText("Name of stage 1")).toHaveFocus();
  await expect.element(sheet.getByTestId("stage-panel")).not.toHaveTextContent("unknown type");
  await sheet.getByLabelText("Name of stage 1").fill("outline");
  await expect.element(sheet.getByLabelText("Goal of outline")).toHaveValue("Write it twice.");
});

test("on a phone the YAML is 16px, does not wrap, and what is typed there is the stage list", async () => {
  await page.viewport(390, 844);
  phoneApp();
  const { screen } = await mountAt("/worlds/world_1/workflows/wf_1?tab=yaml");
  const yaml = screen.getByLabelText("Workflow YAML");
  await expect.element(yaml).toHaveValue(THREE);
  const el = yaml.element() as HTMLTextAreaElement;
  expect(getComputedStyle(el).fontSize).toBe("16px");
  expect(el.getAttribute("wrap")).toBe("off");
  expect(el.getAttribute("autocapitalize")).toBe("off");
  for (const tab of screen.getByRole("tab").elements()) expect(tab.getBoundingClientRect().height).toBeGreaterThanOrEqual(44);
  await yaml.fill(THREE.replace("Weekly short", "Daily short").replace("swarm: draft", "swarm: outline"));
  // the title reads the YAML at once, before the check answers
  await expect.element(screen.getByRole("heading", { name: "Daily short v1", level: 1 })).toBeVisible();
  await screen.getByRole("tab", { name: "Stages" }).click();
  await expect.element(screen.getByTestId("stage-rows")).toMatchTextContent(/research.*outline.*pick/);
  await expect.element(screen.getByRole("button", { name: "Save as version 2" })).toBeEnabled();
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
});

test("while the versions load the editor shows skeletons, never no steps or version 1", async () => {
  await page.viewport(390, 844);
  let answer: (r: Response) => void = () => undefined;
  phoneApp({ "GET /api/workflows/wf_1/versions": () => new Promise<Response>((done) => (answer = done)) });
  const { screen, container } = await (async () => {
    const m = await mountAt("/worlds/world_1/workflows/wf_1");
    return { ...m, container: m.screen.container };
  })();
  await expect.element(screen.getByRole("tab", { name: "Stages" })).toBeVisible();
  await expect.poll(() => container.querySelectorAll("[aria-busy='true'] .sk").length).toBeGreaterThanOrEqual(5);
  expect(screen.getByText("No steps yet.").elements()).toHaveLength(0);
  expect(screen.getByText("Everything here is saved.").elements()).toHaveLength(0);
  expect(screen.getByRole("button", { name: /Save as version/ }).elements()).toHaveLength(0);
  await expect.element(screen.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
  answer(Response.json([three]));
  await expect.element(screen.getByRole("heading", { name: "Weekly short v1", level: 1 })).toBeVisible();
  expect(container.querySelector("[aria-busy='true']")).toBeNull();
});

test("on a phone a new workflow starts from a starter chip and saves", async () => {
  await page.viewport(390, 844);
  phoneApp({
    "POST /api/worlds/world_1/workflows": () => Response.json(v1, { status: 201 }),
    "GET /api/workflows/wf_1/versions": () => Response.json([v1]),
  });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/new");
  const starters = screen.getByRole("region", { name: "Starter workflows" });
  await expect.element(starters.getByRole("button", { name: /Weekly short/ })).toHaveAttribute("aria-pressed", "true");
  await starters.getByRole("button", { name: /Research brief/ }).click();
  await expect.element(screen.getByRole("heading", { name: "Research brief", level: 1 })).toBeVisible();
  await screen.getByRole("button", { name: "Save as version 1" }).click();
  await expect.poll(() => router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_1");
});

test("leaving with unsaved changes asks first; switching tabs does not", async () => {
  phoneApp();
  const { screen, router } = await mountAt("/worlds/world_1/workflows/wf_1?tab=yaml");
  const yaml = screen.getByLabelText("Workflow YAML");
  await expect.element(yaml).toHaveValue(THREE);
  await yaml.fill(`${THREE}# mine\n`);
  await screen.getByRole("tab", { name: "Stages" }).click();
  await expect.element(screen.getByTestId("stage-rows")).toBeVisible();
  expect(screen.getByRole("dialog").elements()).toHaveLength(0);
  const leave = () => void router.navigate({ to: "/worlds/$worldId/runs", params: { worldId: "world_1" } });
  leave();
  expect(await answerConfirm(screen, "Cancel")).toContain("Leave without saving?Your changes to this draft are lost.");
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_1");
  leave();
  await answerConfirm(screen, "Leave");
  await expect.poll(() => router.state.location.pathname).toBe("/worlds/world_1/runs");
});
test("a new workflow offers the starter workflows; picking one replaces an untouched draft, asks before an edited one", async () => {
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "POST /api/worlds/world_1/workflows/check": check,
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new?tab=yaml");
  const picker = screen.getByRole("region", { name: "Starter workflows" });
  const weekly = picker.getByRole("button", { name: /Weekly short/ });
  const brief = picker.getByRole("button", { name: /Research brief/ });
  await expect.element(weekly).toHaveAttribute("aria-pressed", "true");
  await expect.element(brief).toMatchTextContent(/Research brief.*writes a cited brief\./);

  await brief.click();
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(BRIEF);
  await expect.element(brief).toHaveAttribute("aria-pressed", "true");
  await expect.element(screen.getByRole("heading", { name: "Research brief", level: 1 })).toBeVisible();

  await screen.getByLabelText("Workflow YAML").fill(`${BRIEF}# mine\n`);
  await weekly.click();
  expect(await answerConfirm(screen, "Cancel")).toContain("Start over from Weekly short?Your changes to this draft are lost.");
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(`${BRIEF}# mine\n`);
  await weekly.click();
  await answerConfirm(screen, "Start over");
  await expect.element(screen.getByLabelText("Workflow YAML")).toHaveValue(STARTER);
});

test("an existing workflow offers no starters, and the Pied Piper skin names the planner Richard", async () => {
  localStorage.setItem("kriflow.skin", "pied-piper");
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/workflows/wf_1/versions": () => Response.json([v1]),
    "POST /api/worlds/world_1/workflows/check": check,
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/wf_1");
  await expect.element(screen.getByRole("tab", { name: "Richard" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Starter workflows" }).elements()).toHaveLength(0);
});

test("the planner asks with choices to tap, its draft shows beside the chat, and the chat is kept when the tab comes back", async () => {
  const sent: string[] = [];
  const routes = {
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds": () => Response.json([video]),
    "POST /api/worlds/world_1/workflows/check": check,
    "POST /api/worlds/world_1/planner": async (req: Request) => {
      const body = (await req.json()) as { message: string };
      sent.push(body.message);
      const question = body.message.startsWith("Every")
        ? { text: "Where should the approved summary go?", choices: [{ label: "Email it to me", hint: "email connector" }, { label: "Keep it in the library only", hint: "" }] }
        : null;
      return Response.json({ reply: body.message.startsWith("Every") ? "Drafted the **stages**." : "Done.", question, yaml: planned, session_id: "session-1", saved: null });
    },
  };
  fake({ ...routes, "GET /api/worlds/world_1/workflows": () => Response.json([]) });
  const { screen, router } = await mountAt("/worlds/world_1/workflows/new?tab=planner");
  const chat = screen.getByTestId("planner-chat");
  await expect.element(chat).toMatchTextContent(/Tell Planner what the workflow should do, in plain words\. Planner drafts the stages beside this chat and asks only about what changes their shape\./);
  await chat.getByRole("button", { name: "Every Monday, sum up what changed on a set of pages" }).click();
  await expect.element(chat.getByText("stages", { exact: true })).toHaveProperty("tagName", "B");
  await expect.element(chat).toMatchTextContent(/Draft: \d+ stages/);
  const draft = screen.getByRole("region", { name: "Draft" });
  await expect.element(draft).toMatchTextContent(/not saved/);
  await expect.element(draft.getByText("new").first()).toBeVisible();

  const question = chat.getByRole("group", { name: "Where should the approved summary go?" });
  await question.getByRole("button", { name: /Keep it in the library only/ }).click();
  await expect.element(chat).toMatchTextContent(/Done\./);
  expect(sent).toEqual(["Every Monday, sum up what changed on a set of pages", "Keep it in the library only"]);
  await expect.element(question.getByRole("button", { name: /Keep it in the library only chosen/ })).toHaveAttribute("aria-pressed", "true");

  // Leave and come back: the tab reopens with the conversation, not empty.
  const leaving = router.navigate({ to: "/worlds/$worldId/workflows", params: { worldId: "world_1" } });
  await answerConfirm(screen, "Leave");
  await leaving;
  await expect.element(screen.getByTestId("planner-chat")).not.toBeInTheDocument();
  await router.navigate({ to: "/worlds/$worldId/workflows/new", params: { worldId: "world_1" }, search: { tab: "planner" } });
  await expect.element(screen.getByTestId("planner-chat")).toMatchTextContent(/Drafted the stages\..*Keep it in the library only.*Done\./);
});

test("on a 390 px phone the planner chat fits with its composer and no horizontal scroll", async () => {
  await page.viewport(390, 844);
  fake({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds": () => Response.json([video]),
    "POST /api/worlds/world_1/workflows/check": check,
  });
  const { screen } = await mountAt("/worlds/world_1/workflows/new?tab=planner");
  const field = screen.getByRole("textbox", { name: /^Answer, or tell Planner what to change/ });
  await expect.element(field).toBeVisible();
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
  expect(screen.getByRole("region", { name: "Draft" }).elements()).toHaveLength(0);
  // The composer ends above the pinned save bar and the tab bar, not under them.
  const bar = document.querySelector<HTMLElement>(".action-bar");
  const send = screen.getByRole("button", { name: "Send" });
  await expect.poll(() => send.element().getBoundingClientRect().bottom <= (bar?.offsetTop ?? 844)).toBe(true);
});
