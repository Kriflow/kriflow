import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { page, userEvent } from "vitest/browser";

import "../index.css";

import type { ArtifactFile, LogEntry } from "../api/events";
import type { Call } from "../api/runs";
import { CONNECTORS, FakeEventSource, fakeFetch, gate, run, stage } from "../test/fakes";
import { answerConfirm, mountAt } from "../test/mount";

const at = (minute: number, second = 0) => `2026-10-26T10:${String(minute).padStart(2, "0")}:${String(second).padStart(2, "0")}+00:00`;
const timed = (start: number, end: number | null) => ({ started_at: at(start), ended_at: end === null ? null : at(end, 14) });
const world = { id: "world_1", name: "Kids videos", purpose: "", created_at: at(0) };

/** An artifact as `GET /api/runs/{id}/artifacts` lists it. */
function made(stageId: string, name: string, over: Partial<ArtifactFile> = {}): ArtifactFile {
  return {
    name,
    path: `runs/run_1/${stageId}/artifacts/${name}`,
    type: "file",
    author: "worker-1",
    title: name,
    fields: {},
    body: "",
    run_id: "run_1",
    stage: stageId,
    created: at(5),
    pinned: false,
    size: 0,
    ...over,
  };
}

const call = (stageId: string, over: Partial<Call> = {}): Call => ({
  idempotency_key: stageId,
  world_id: "world_1",
  run_id: "run_1",
  connector: "remotion_render",
  tool: "remotion_render",
  request: { project: "/data/worlds/world_1/runs/run_1/stage_2/build", composition: "Main" },
  status: "polling",
  started_at: at(3),
  updated_at: at(3),
  response: null,
  error: null,
  job_id: "j1",
  poll_tool: "remotion_render_status",
  progress: 0.4,
  message: "rendered 412/870 frames",
  attempts: 1,
  polls: 3,
  visit: 0,
  ...over,
});

const log = (seq: number, over: Partial<LogEntry>): LogEntry => ({
  seq,
  agent: "builder",
  stage_id: "stage_2",
  kind: "tool",
  ts: at(2),
  tool: "Bash",
  input: {},
  detail: "",
  ...over,
});

const research = (status: string, t = timed(0, 2)) => stage(0, "research", "swarm", status, t);
const voice = (status: string, t = timed(2, 3)) => stage(1, "voice", "connector", status, { ...t, calls: "speech" });
const video = (status: string, t = timed(3, 7)) => stage(2, "video", "connector", status, { ...t, calls: "remotion_build" });
const review = (status: string, t = timed(7, 9)) =>
  stage(3, "review", "gate", status, { ...t, ask: "Watch it. Approve or send back." });
const publish = (status: string, t = timed(9, 10)) => stage(4, "publish", "connector", status, { ...t, calls: "youtube" });

const timings = made("stage_1", "timings.json", {
  body: JSON.stringify({
    engine: "http://localhost:8881",
    takes: [
      { scene: "hook", file: "narration/hook.wav", duration: 3.56, lines: [{ text: "Shh.", joined_next: true }, { text: "Listen." }] },
      { scene: "payoff", file: "narration/payoff.wav", duration: 4.1, lines: [{ text: "A chick!" }] },
    ],
  }),
});
const mp4 = made("stage_2", "video.mp4", { path: "runs/run_1/stage_2/artifacts/video.mp4.md", type: "video", title: "video.mp4" });
const posted = made("stage_4", "publish.md", {
  type: "publish",
  title: "Kids short",
  fields: {
    connector: "youtube",
    title: "Kids short",
    sent: [
      { key: "title", label: "Title", value: "Kids short" },
      { key: "visibility", label: "Visibility", value: "private" },
      { key: "schedule", label: "When", value: null, hint: "Right after confirming." },
    ],
    links: { youtube: "https://youtu.be/abc" },
    comments: { youtube: "cmt1" },
    comment_failed: { facebook: "sign in to Meta again" },
    outcomes: { views: 1234, clicks: 12 },
    outcomes_at: "2026-10-27T00:00:00",
  },
});

/** The run menu, opened. */
async function runMenu(screen: Awaited<ReturnType<typeof mountAt>>["screen"]) {
  await screen.getByRole("button", { name: "Run actions" }).click();
  return screen.getByRole("menu", { name: "Run actions" });
}

beforeEach(async () => {
  FakeEventSource.install();
  await page.viewport(1280, 800);
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("running: the status line says which stage works, the step and the time, and a new run is never an empty rail", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(at(4)));
  const queued = run("queued", [research("pending", timed(0, null)), voice("pending"), video("pending")].map((s) => ({ ...s, started_at: null, ended_at: null })));
  const calls = fakeFetch({
    "GET /api/runs/run_1": () => Response.json(queued),
    "GET /api/worlds/world_1": () => Response.json(world),
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("status-line")).toMatchTextContent(/^Queued\./);
  await expect.element(screen.getByRole("button", { name: "Step 1, research, starting" })).toHaveAttribute("aria-current", "step");
  // Arriving with no step pins the picked one in the address.
  await vi.waitFor(() => expect(router.state.location.search).toEqual({ stage: "stage_0" }));
  await expect.element(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Render then pick v2");
  // Beside the shell's one all-worlds stream, from the oldest snapshot the page loaded.
  expect(FakeEventSource.open.map((s) => s.url).sort()).toEqual(["/api/events?since=now", "/api/worlds/world_1/events?since=0"]);

  const running = run("running", [research("done"), voice("done"), video("running", timed(3, null))], { updated_at: at(4) });
  FakeEventSource.emit("run.updated", { payload: running });
  await expect.element(screen.getByTestId("status-line")).toHaveTextContent("Video is working.");
  await expect.element(screen.getByTestId("elapsed")).toHaveTextContent("4m 0s");
  const rail = screen.getByTestId("timeline");
  await expect.element(rail).toMatchTextContent(/research\s*2m 14s\s*voice\s*1m 14s\s*video\s*running/);
  // The run moved on; the step you are on stays, its log is not fetched again, and Go there follows.
  await expect.element(screen.getByTestId("follow")).toHaveTextContent("Now at video · Go there");
  await expect.element(screen.getByRole("button", { name: /^Step 1, research/ })).toHaveAttribute("aria-pressed", "true");
  expect(router.state.location.search).toEqual({ stage: "stage_0" });
  expect(calls.filter((c) => c.endsWith("/log"))).toEqual(["GET /api/runs/run_1/stages/stage_0/log"]);
  await screen.getByRole("button", { name: "Go there" }).click();
  await expect.element(screen.getByRole("button", { name: "Step 3, video, running" })).toHaveAttribute("aria-pressed", "true");
  expect(router.state.location.search).toEqual({ stage: "stage_2" });
  await expect.element(screen.getByTestId("follow")).not.toBeInTheDocument();
  // Nothing made yet, so no step leads with a result.
  expect(screen.getByTestId("result").query()).toBeNull();

  // An older snapshot replayed from the stream never moves the page back.
  FakeEventSource.emit("run.updated", { payload: { ...queued, updated_at: at(1) } });
  await expect.element(screen.getByTestId("status-line")).toMatchTextContent(/^Video is working/);
  vi.useRealTimers();
});

test("at a gate: the status line asks the gate's question, and the gate's panel leads with the video and the answer", async () => {
  const waiting = run("waiting_gate", [research("done"), voice("done"), video("done"), review("waiting", timed(7, null))]);
  const decided: unknown[] = [];
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(waiting),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4]),
    "GET /api/gates": () => Response.json([gate("approve", { stage_index: 3, stage_id: "stage_3", earlier_stages: ["video"] })]),
    "POST /api/runs/run_1/decision": async (req) => {
      decided.push(await req.json());
      return Response.json(waiting);
    },
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1");
  await vi.waitFor(() => expect(router.state.location.search).toEqual({ stage: "stage_3" }));
  await expect.element(screen.getByTestId("status-line")).toHaveTextContent("Waiting for you: Watch it. Approve or send back.");
  // The thing under review and the answer lead the step's panel; no run link, the page names it.
  const panel = screen.getByTestId("stage-panel");
  await expect.element(panel).toMatchTextContent(/^review\s*Gate\s*step 4 of 4\s*waiting\s*Decision.*Ask\s*Watch it\. Approve or send back\./);
  await expect.element(panel.getByTestId("player")).toHaveAttribute("src", "/api/worlds/world_1/files/runs/run_1/stage_2/artifacts/video.mp4");
  await expect.element(panel.getByRole("button", { name: "Approve" })).toBeVisible();
  expect(panel.getByRole("link", { name: "Weekly short" }).query()).toBeNull();
  expect(screen.getByRole("button", { name: /^Answer/ }).query()).toBeNull();

  // On another step the title row offers the way back to the gate.
  await screen.getByRole("button", { name: /^Step 1, research/ }).click();
  await screen.getByRole("button", { name: "Answer review" }).click();
  expect(router.state.location.search).toEqual({ stage: "stage_3" });
  await panel.getByRole("button", { name: "Approve" }).click();
  await vi.waitFor(() => expect(decided).toMatchObject([{ note: "", artifact: mp4.path }]));

  // Approving moves the run on, not the page: the gate step stays selected.
  FakeEventSource.emit("run.updated", {
    payload: run("running", [research("done"), voice("done"), video("done"), review("done"), publish("running", timed(9, null))], { updated_at: at(30) }),
  });
  await expect.element(screen.getByTestId("follow")).toHaveTextContent("Now at publish · Go there");
  await expect.element(screen.getByRole("button", { name: /^Step 4, review/ })).toHaveAttribute("aria-pressed", "true");
  expect(router.state.location.search).toEqual({ stage: "stage_3" });
});

test("answered on the run page: you stay on the step, see what you decided, and choose where to go", async () => {
  const waiting = run("waiting_gate", [research("done"), voice("done"), video("done"), review("waiting", timed(7, null))]);
  const other = gate("pick", { run_id: "run_2", run_name: "Bedtime story", stage_id: "stage_9", stage_name: "pick idea" });
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(waiting),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4]),
    "GET /api/gates": () => Response.json([gate("approve", { stage_index: 3, stage_id: "stage_3", earlier_stages: ["video"] }), other]),
    "POST /api/runs/run_1/decision": () => Response.json(waiting),
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_3");
  const panel = screen.getByTestId("stage-panel");
  await panel.getByText("Add a note", { exact: true }).click();
  await panel.getByLabelText(/^Note/).fill("Good pace.");
  await panel.getByRole("button", { name: "Approve" }).click();
  const answered = panel.getByTestId("answered");
  await expect.element(answered).toMatchTextContent(/^You approved it at \d/);
  // Another gate is open elsewhere: the next decision opens it in Needs you.
  await expect
    .element(answered.getByRole("link", { name: "Next decision: pick idea on Bedtime story" }))
    .toHaveAttribute("href", "/gates?gate=stage_9");
  expect(panel.getByRole("button", { name: "Approve" }).query()).toBeNull();

  // The run moves on; the page does not.
  const scrolled = window.scrollY;
  FakeEventSource.emit("run.updated", {
    payload: run("running", [research("done"), voice("done"), video("done"), review("done"), publish("running", timed(9, null))], {
      updated_at: at(30),
      decisions: [{ id: "d1", stage_index: 3, stage_name: "review", kind: "approve", choice: null, note: "Good pace.", send_back_to: null, path: "/x", decided_at: at(9) }],
    }),
  });
  await expect.element(answered).toMatchTextContent(/The run moved on to publish\./);
  await expect.element(panel.getByTestId("decision")).toHaveTextContent("You approved. Your note: Good pace.");
  expect(router.state.location.search).toEqual({ stage: "stage_3" });
  expect(window.scrollY).toBe(scrolled);
  await answered.getByRole("button", { name: "Watch publish" }).click();
  await expect.element(screen.getByRole("button", { name: /^Step 5, publish/ })).toHaveAttribute("aria-pressed", "true");
  expect(router.state.location.search).toEqual({ stage: "stage_4" });
});

test("answered by a send back: it names the target, does not select it, and offers no next decision when none is open", async () => {
  const waiting = run("waiting_gate", [research("done"), voice("done"), video("done"), review("waiting", timed(7, null))]);
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(waiting),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4]),
    "GET /api/gates": () => Response.json([gate("approve", { stage_index: 3, stage_id: "stage_3", earlier_stages: ["video"] })]),
    "POST /api/runs/run_1/decision": () => Response.json(waiting),
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_3");
  const panel = screen.getByTestId("stage-panel");
  await panel.getByRole("button", { name: "Send back to..." }).click();
  await panel.getByRole("menuitem", { name: /^video/ }).click();
  const answered = panel.getByTestId("answered");
  await expect.element(answered).toMatchTextContent(/^You sent it back to video at \d/);
  FakeEventSource.emit("run.updated", {
    payload: run("running", [research("done"), voice("done"), video("running", timed(3, null)), review("pending")], { updated_at: at(30) }),
  });
  await expect.element(answered).toMatchTextContent(/video is running again\./);
  await expect.element(answered.getByRole("button", { name: "Watch video" })).toBeVisible();
  expect(answered.getByRole("link", { name: /^Next decision/ }).query()).toBeNull();
  expect(router.state.location.search).toEqual({ stage: "stage_3" });
});

test("answered by a pick: the step says what you picked", async () => {
  const pickStage = stage(1, "choose", "gate", "waiting", { ...timed(2, null), ask: "Pick one idea." });
  const waiting = run("waiting_gate", [research("done"), pickStage]);
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(waiting),
    "GET /api/runs/run_1/artifacts": () => Response.json([]),
    "GET /api/gates": () => Response.json([gate("pick", { stage_name: "choose" })]),
    "POST /api/runs/run_1/decision": () => Response.json(waiting),
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_1");
  const panel = screen.getByTestId("stage-panel");
  await panel.getByLabelText("Your pick").fill("idea 2");
  await panel.getByRole("button", { name: "Continue with this pick" }).click();
  await expect.element(panel.getByTestId("answered")).toMatchTextContent(/^You picked "idea 2" at \d/);
  expect(router.state.location.search).toEqual({ stage: "stage_1" });
});

test("done with a video: the run's time, where it was posted, and the video in place", async () => {
  const done = run("done", [research("done"), voice("done"), video("done"), review("done"), publish("done")], {
    budget_usd: 40,
    spent_usd: 5.0565,
    decisions: [
      { id: "d1", stage_index: 3, stage_name: "review", kind: "approve", choice: "video.mp4", note: "Good pace.", send_back_to: null, path: "/x", decided_at: at(9) },
    ],
  });
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(done),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4, posted]),
    "GET /api/stages/stage_2/call": () => Response.json(call("stage_2", { status: "done", progress: 1, response: { output: "video.mp4" } })),
    "GET /api/stages/stage_4/call": () => Response.json(call("stage_4", { connector: "youtube", tool: "youtube", status: "done" })),
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("status-line")).toHaveTextContent("Done in 10 min. Posted to YouTube.");
  // A done run opens on the step that made its result, not the last one to finish.
  await vi.waitFor(() => expect(router.state.location.search).toEqual({ stage: "stage_2" }));
  await expect.element(screen.getByTestId("follow")).not.toBeInTheDocument();
  await expect.element(screen.getByRole("link", { name: "Open the post" }).first()).toHaveAttribute("href", "https://youtu.be/abc");
  const panel = screen.getByTestId("stage-panel");
  await expect.element(panel).toMatchTextContent(/^video\s*Build\s*step 3 of 5\s*4m 14s/);
  await expect.element(panel.getByTestId("result")).toMatchTextContent(/What\s*video\.mp4\s*Made by\s*video, step 3 of 5/);
  await expect.element(screen.getByTestId("budget")).toHaveTextContent("$5.06 of $40.00");
  await expect.element(screen.getByTestId("budget-line")).toHaveTextContent("$34.94 left before the budget pauses the run.");
  // The step that made the result does not repeat its player below it.
  await expect.element(panel).toMatchTextContent(/It made video\.mp4, the result shown above\./);
  expect(screen.getByTestId("player").elements()).toHaveLength(1);

  await screen.getByRole("button", { name: /^Step 4, review/ }).click();
  await expect.element(screen.getByTestId("decision")).toHaveTextContent('You approved "video.mp4". Your note: Good pace.');

  await screen.getByRole("button", { name: /^Step 5, publish/ }).click();
  expect(screen.getByTestId("result").query()).toBeNull();
  const out = screen.getByTestId("publish");
  await expect.element(out).toMatchTextContent(/Where\s*YouTube\s*Title\s*Kids short\s*Visibility\s*private\s*When\s*Right after confirming\.\s*Comment on youtube\s*cmt1\s*Comment on facebook\s*Failed: sign in to Meta again\s*Outcome\s*1,234 views, 12 clicks as of 2026-10-27/);
  await expect.element(out.getByRole("link", { name: "Open the post" })).toHaveAttribute("href", "https://youtu.be/abc");
  await screen.getByRole("tab", { name: "Details" }).click();
  await expect.element(screen.getByText("Technical details")).toBeVisible();
  await expect.element(screen.getByTestId("call-request")).not.toBeVisible();
});

test("done with a document: its first lines and Open", async () => {
  const doc = made("stage_0", "notes.md", { body: "---\ntype: file\n---\n# What makes a hook\n\nOpen on the question.\n" });
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [research("done")])),
    "GET /api/runs/run_1/artifacts": () => Response.json([doc]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  const result = screen.getByTestId("document");
  await expect.element(result).toMatchTextContent(/What makes a hook\s*Open on the question\.\s*Open$/);
  await expect.element(result.getByRole("link", { name: "Open" })).toHaveAttribute("href", "/worlds/world_1/read?path=runs%2Frun_1%2Fstage_0%2Fartifacts%2Fnotes.md");
});

test("done with a list: its item cards", async () => {
  const idea = (title: string, rank: number) =>
    made("stage_0", `idea-${rank}.md`, { type: "idea", title, fields: { rank, hook: `${title} hook` } });
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [research("done")])),
    "GET /api/runs/run_1/artifacts": () => Response.json([made("stage_0", "ideas.md"), idea("The chase", 2), idea("Hook first", 1)]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("result")).toMatchTextContent(/^2 ideas from research, step 1 of 1/);
  await expect.element(screen.getByTestId("item").first()).toMatchTextContent(/#1 of 2\s*Hook first\s*Hook first hook/);
});

test("done with audio: a player", async () => {
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [voice("done")])),
    "GET /api/runs/run_1/artifacts": () => Response.json([made("stage_1", "voice.mp3")]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("result").getByTestId("audio")).toHaveAttribute("src", "/api/worlds/world_1/files/runs/run_1/stage_1/artifacts/voice.mp3");
});

test("failed: where it stopped, what was kept, that nothing was posted, the output it printed, and a fork", async () => {
  const error = "ConnectorError: remotion render exited with 1\nBundling 100%\nError: No composition with the ID Shortt found.";
  const failed = run("failed", [research("done"), voice("done"), { ...video("failed"), error }, review("pending"), publish("pending")]);
  let body: unknown = null;
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(failed),
    "POST /api/runs/run_1/fork": async (req) => {
      body = await req.json();
      return Response.json({ ...failed, id: "run_2", status: "queued" }, { status: 201 });
    },
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1");
  await expect
    .element(screen.getByTestId("status-line"))
    .toHaveTextContent("Stopped at video: Remotion render exited with 1. Finished stages keep their artifacts. Nothing was posted.");
  await expect.element(screen.getByRole("button", { name: "Step 3, video, failed after 4m 14s" })).toHaveAttribute("aria-pressed", "true");
  await expect.element(screen.getByTestId("stage-log")).toMatchTextContent(/Bundling 100%\s*Error: No composition with the ID Shortt found\./);
  await (await runMenu(screen)).getByRole("menuitem", { name: /^Fork from video/ }).click();
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/worlds/world_1/runs/run_2"));
  expect(body).toEqual({ stage: 2, current: false });
});

test("paused and aborted say where, and an abort names what was kept", async () => {
  const stages = [research("done"), voice("running", timed(2, null)), publish("pending")];
  const posted: string[] = [];
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("paused", stages)),
    "POST /api/runs/run_1/resume": () => {
      posted.push("resume");
      return Response.json(run("running", stages));
    },
    "POST /api/runs/run_1/abort": () => Response.json({ detail: "run is done" }, { status: 409 }),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("status-line")).toHaveTextContent("Paused at voice.");
  let menu = await runMenu(screen);
  await expect.element(menu).toMatchTextContent(/^Resume\s*Agents pick up where they stopped; you stay here.*Copy run id\s*run_1\s*Abort run\s*Stops every agent; finished steps keep their artifacts$/);
  await menu.getByRole("menuitem", { name: /^Resume/ }).click();
  await vi.waitFor(() => expect(posted).toEqual(["resume"]));
  await (await runMenu(screen)).getByRole("menuitem", { name: /^Abort run/ }).click();
  expect(await answerConfirm(screen, "Abort run")).toContain("Abort Render then pick?");
  await expect.element(screen.getByRole("alert")).toHaveTextContent("run is done");

  FakeEventSource.emit("run.updated", { payload: run("aborted", [research("done"), voice("failed"), publish("pending")], { updated_at: at(30) }) });
  await expect.element(screen.getByTestId("status-line")).toHaveTextContent("Aborted at voice. Finished stages keep their artifacts. Nothing was posted.");
  menu = await runMenu(screen);
  await expect.element(menu.getByRole("menuitem", { name: /^Fork from voice/ })).toBeVisible();
  expect(menu.getByRole("menuitem", { name: /^(Pause|Resume|Abort)/ }).elements()).toHaveLength(0);
});

test("clicking a step selects it and keeps it in the URL, and a link opens the same step", async () => {
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(run("done", [research("done"), voice("done"), video("done")])) });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_0");
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/^research\s*Agents/);
  await screen.getByRole("button", { name: /^Step 2, voice/ }).click();
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/^voice\s*Audio\s*step 2 of 3\s*1m 14s/);
  expect(router.state.location.search).toEqual({ stage: "stage_1" });
});

test("speech panel: a row per scene with its take, length and engine, and a warning on a join with no silence", async () => {
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [voice("done"), video("done")])),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_1");
  const speech = screen.getByTestId("stage-panel").getByTestId("takes");
  await expect.element(speech).toMatchTextContent(/^2 scenes · 7\.7 s of narration/);
  const takes = speech.getByTestId("take");
  await expect.element(takes.first()).toMatchTextContent(/hook\s*3\.6 s\s*localhost:8881\s*Line 1 runs into line 2 with no silence to cut at\./);
  expect(takes.first().element().querySelector("audio")?.getAttribute("src")).toBe("/api/worlds/world_1/files/runs/run_1/stage_1/artifacts/narration/hook.wav");
  await expect.element(takes.nth(1)).not.toMatchTextContent(/no silence/);
});

test("speech panel: the voice that spoke, the one chosen when it could not, and the catalog's warnings", async () => {
  const body = JSON.parse(timings.body) as Record<string, unknown>;
  const voiced = { ...timings, body: JSON.stringify({ ...body, voice: "heart", chosen: "narrator", warnings: ["voice 4 in voices.json is ignored: stranger has no consent"] }) };
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [voice("done"), video("done")])),
    "GET /api/runs/run_1/artifacts": () => Response.json([voiced, mp4]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_1");
  const speech = screen.getByTestId("stage-panel").getByTestId("takes");
  await expect.element(speech.getByTestId("voice")).toHaveTextContent("voiced by heart");
  await expect.element(speech).toMatchTextContent(/\(chosen narrator, which localhost:8881 cannot speak\)/);
  await expect.element(speech.getByRole("note").first()).toMatchTextContent(/stranger has no consent/);
});

test("build panel: the builder's session in words with its cost, the render's frames live, then the video and its folder", async () => {
  const building = run("running", [voice("done"), video("running", timed(3, null))]);
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(building),
    "GET /api/runs/run_1/agents": () =>
      Response.json([{ id: "a", world_id: "world_1", run_id: "run_1", stage_id: "stage_2", name: "builder", role: "worker", status: "done", session_id: null, cost_usd: 0.8273, created_at: at(3), updated_at: at(5) }]),
    "GET /api/runs/run_1/stages/stage_2/log": () =>
      Response.json([
        log(1, { kind: "session", tool: null, detail: "Session s started on claude-opus-5-5 with skills: a, b" }),
        log(2, { input: { command: "npm install 2>&1 | tail -2" } }),
        log(3, { tool: "Write", input: { file_path: "/data/worlds/world_1/runs/run_1/stage_2/build/src/Main.tsx" } }),
      ]),
    "GET /api/stages/stage_2/call": () => Response.json(call("stage_2")),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  const build = screen.getByTestId("build-log");
  await expect.element(build).toMatchTextContent(/^Writing the project\s*\$0\.8273\s*Installed packages\s*Wrote src\/Main\.tsx$/);
  expect(build.getByTestId("template").query()).toBeNull(); // started from the package's starter
  await expect.element(screen.getByTestId("render-progress")).toHaveTextContent("Rendered 412 of 870 frames");
  await expect.element(screen.getByRole("meter", { name: "Render progress" })).toHaveAttribute("value", "0.4");

  FakeEventSource.emit("connector_call.updated", { payload: call("stage_2", { message: "encoded 778/972 frames", progress: 0.98 }) });
  await expect.element(screen.getByTestId("render-progress")).toHaveTextContent("Encoded 778 of 972 frames");
  await expect.element(screen.getByTestId("project")).toHaveTextContent("/data/worlds/world_1/runs/run_1/stage_2/build");
  expect(screen.getByRole("region", { name: "Live log" }).query()).toBeNull(); // the session is the log
});

test("build panel: the Template the build started from, by name", async () => {
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [voice("done"), video("done")])),
    "GET /api/stages/stage_2/call": () => Response.json(call("stage_2", { template: { name: "cat kit", fingerprint: "ab12" } })),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_2");
  await expect.element(screen.getByTestId("build-log").getByTestId("template")).toHaveTextContent("Started from the Template cat kit");
});

test("render panel: progress, then the player once the video is made", async () => {
  const rendering = run("running", [stage(0, "render", "connector", "running", { calls: "remotion_render", ...timed(0, null) }), research("pending")]);
  let artifacts: ArtifactFile[] = [];
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(rendering),
    "GET /api/runs/run_1/artifacts": () => Response.json(artifacts),
    "GET /api/stages/stage_0/call": () => Response.json(call("stage_0")),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("render-progress")).toHaveTextContent("Rendered 412 of 870 frames");
  artifacts = [made("stage_0", "short.mp4", { path: "runs/run_1/stage_0/artifacts/short.mp4.md", type: "video" })];
  FakeEventSource.emit("artifact.created", { payload: { type: "video", path: artifacts[0]!.path, author: "remotion_render", stage_id: "stage_0" } });
  await expect.element(screen.getByTestId("result").getByTestId("player")).toBeVisible();
});

test("render panel: the Template a direct render read, by name, and none for a render of a run's file", async () => {
  const steps = [stage(0, "render", "connector", "done", { calls: "remotion_render", ...timed(0, 1) }), stage(1, "again", "connector", "done", { calls: "remotion_render", ...timed(1, 2) })];
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", steps)),
    "GET /api/stages/stage_0/call": () => Response.json(call("stage_0", { template: { name: "cat kit", fingerprint: "ab12" } })),
    "GET /api/stages/stage_1/call": () => Response.json(call("stage_1")),
  });
  const first = await mountAt("/worlds/world_1/runs/run_1?stage=stage_0");
  await expect.element(first.screen.getByTestId("stage-panel").getByTestId("template")).toHaveTextContent("Rendered the Template cat kit");
  await first.screen.unmount();
  const second = await mountAt("/worlds/world_1/runs/run_1?stage=stage_1");
  await expect.element(second.screen.getByTestId("render-progress")).toBeVisible();
  expect(second.screen.getByTestId("template").query()).toBeNull();
});

test("a package's step gets its panel from the media it makes, never from its name", async () => {
  // echo is the fixture package (packages/connectors/tests/fixtures/packages/echo): its Manifest
  // declares audio, and nothing in the web app names it
  const echo = { ...CONNECTORS[0]!, id: "echo", name: "echo", label: "Echo", outputs: [{ description: "the line, said", media_type: "audio/wav" }] };
  const steps = [stage(0, "say", "connector", "done", { calls: "echo", ...timed(0, 1) }), stage(1, "say again", "connector", "pending", { calls: "echo" })];
  fakeFetch({
    "GET /api/worlds/world_1/connectors": () => Response.json([...CONNECTORS, echo]),
    "GET /api/runs/run_1": () => Response.json(run("running", steps)),
    "GET /api/runs/run_1/artifacts": () => Response.json([made("stage_0", "said.wav")]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_0");
  // by what it made, and before it made anything by what its Manifest says it makes
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/^say\s*Audio\s*step 1 of 2/);
  await expect.element(screen.getByTestId("audio").first()).toHaveAttribute("src", "/api/worlds/world_1/files/runs/run_1/stage_0/artifacts/said.wav");
  await screen.getByRole("button", { name: /^Step 2, say again/ }).click();
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/^say again\s*Audio\s*step 2 of 2/);
});

test("retro panel: the proposal and whether it was approved", async () => {
  const proposal = {
    id: "p1",
    world_id: "world_1",
    run_id: "run_1",
    stage_id: "stage_1",
    skill: { action: "new", name: "hooks", content: "", summary: "Open every short on its hook.", evidence: [] },
    workflow: null,
    status: "approved",
    note: "Yes.",
    path: "/x",
    created_at: at(1),
  };
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [research("done"), stage(1, "retro", "retro", "done", timed(2, 3))])),
    "GET /api/worlds/world_1/proposals": () => Response.json([{ ...proposal, run_id: "run_other" }, proposal]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_1");
  await expect.element(screen.getByTestId("retro")).toMatchTextContent(/New skill hooks: Open every short on its hook\.\s*You approved it\. Your note: Yes\./);
});

test("a connector stage keeps its raw call under a closed Technical details, and says when it has none yet", async () => {
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("running", [stage(0, "clip", "connector", "running", { calls: "fal_video" })])),
    "GET /api/stages/stage_0/call": () => Response.json(call("stage_0", { connector: "fal_video", tool: "fal_video", request: { output: "clip.mp4" } })),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/Working: 40%/);
  await screen.getByRole("tab", { name: "Details" }).click();
  await screen.getByText("Technical details").click();
  await expect.element(screen.getByTestId("call")).toMatchTextContent(/fal_video · fal_video · polling · attempt 1 · polled 3 times/);
  await expect.element(screen.getByTestId("call-request")).toMatchTextContent(/"output": "clip\.mp4"/);
});

test("a step waiting for the network says so on the rail and in its panel", async () => {
  const note = "Waiting for the network since 16:24 UTC: worker-1 cannot reach the model API (EAI_AGAIN).";
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("running", [stage(0, "research", "swarm", "running", { ...timed(0, null), network: note })])),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByRole("button", { name: "Step 1, research, waiting for the network" })).toBeVisible();
  await expect.element(screen.getByTestId("stage-network")).toHaveTextContent(note);
});

test("a step waiting for a Resource names it on the rail and who holds it in its panel", async () => {
  const note = "waiting for seat: held by Translate notes / translate for 3 min";
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("running", [stage(0, "translate", "connector", "running", { ...timed(0, null), waiting: note })])),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByRole("button", { name: "Step 1, translate, waiting for seat" })).toBeVisible();
  await expect.element(screen.getByTestId("stage-waiting")).toHaveTextContent("Waiting for seat: held by Translate notes / translate for 3 min.");
});

test("an unknown run explains itself and links back to runs", async () => {
  fakeFetch({});
  const { screen } = await mountAt("/worlds/world_1/runs/run_nope");
  await expect.element(screen.getByRole("heading", { name: "No such run" })).toBeVisible();
  await expect.element(screen.getByRole("link", { name: "Back to runs." })).toHaveAttribute("href", "/worlds/world_1/runs");
});

test("a done run can be saved as a workflow; you stay on the run and a link opens the editor", async () => {
  const done = run("done", [research("done"), review("done")]);
  let body: unknown = null;
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(done),
    "POST /api/runs/run_1/workflow": async (req) => {
      body = await req.json();
      return Response.json({ id: "wfv_7", workflow_id: "wf_7", number: 1, yaml: "name: x\n", created_at: "t", model: { name: "x", stages: [] } }, { status: 201 });
    },
    "GET /api/worlds/world_1": () => Response.json(world),
    "GET /api/worlds": () => Response.json([]),
    "GET /api/workflows/wf_7/versions": () => Response.json([]),
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1");
  const menu = await runMenu(screen);
  await expect.element(menu.getByRole("menuitem", { name: /^Save as workflow/ })).toHaveTextContent("Save as workflowSaves the steps it ran as a new workflow; you stay on this run");
  await menu.getByRole("menuitem", { name: /^Save as workflow/ }).click();
  await expect.element(screen.getByTestId("saved")).toHaveTextContent("Saved as a workflow. Open it in the editor");
  expect(body).toEqual({});
  expect(router.state.location.pathname).toBe("/worlds/world_1/runs/run_1");
  await screen.getByRole("link", { name: "Open it in the editor" }).click();
  await expect.element(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Workflow");
  expect(router.state.location.pathname).toBe("/worlds/world_1/workflows/wf_7");
});

test("the stage rail: each stage wears its kind's glyph or its package's icon, marks its state twice, and a tap selects it", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(at(10)));
  const items = ["a", "b", "c", "d", "e"].map((key, i) => ({ key, title: key, status: i < 3 ? "done" : "running", approved: false, retries: 0 }));
  const steps = [
    research("done"),
    stage(1, "fan", "workflow", "running", { ...timed(2, null), items }),
    stage(2, "pick", "gate", "pending"),
    stage(3, "nested", "workflow", "pending"),
    stage(4, "post", "connector", "pending", { calls: "youtube" }),
    stage(5, "render", "connector", "pending", { calls: "remotion_render" }),
    stage(6, "retro", "retro", "pending"),
  ].map((s) => (s.status === "pending" ? { ...s, started_at: null, ended_at: null } : s));
  const youtube = { ...CONNECTORS.find((c) => c.name === "youtube")!, icon: "icon.svg" };
  fakeFetch({
    "GET /api/worlds/world_1/connectors": () => Response.json([...CONNECTORS.filter((c) => c.name !== "youtube"), youtube]),
    "GET /api/runs/run_1": () => Response.json(run("running", steps)),
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1");
  const rail = screen.getByTestId("timeline");
  const node = (n: number) => rail.element().querySelectorAll("li")[n]!;
  await expect.element(rail.getByTestId("package-icon")).toHaveAttribute("src", "/api/packages/youtube/1.0.0/icon");
  const kinds = [...rail.element().querySelectorAll("li")].map((li) => li.querySelector("svg[class*='kind-']")?.getAttribute("class")?.match(/kind-(\S+)/)?.[1] ?? "package");
  expect(kinds).toEqual(["swarm", "fan-out", "gate", "workflow", "package", "connector", "retro"]);
  // Done: a tick. Running: its own class, its progress under it. Not started: no mark, no time.
  expect(node(0).querySelector(".mark-done")).not.toBeNull();
  expect(node(1).className).toContain("node-running");
  expect(node(1).querySelector(".count")?.textContent).toBe("×5");
  expect(node(1).querySelector(".dt")?.textContent).toBe("3 of 5");
  expect(getComputedStyle(node(1).querySelector(".tile")!).borderTopColor).not.toBe(getComputedStyle(node(2).querySelector(".tile")!).borderTopColor);
  expect(getComputedStyle(node(2).querySelector(".tile")!).borderTopStyle).toBe("dashed");
  // The hero says the fan-out's progress and when it should be done at this pace.
  await expect.element(screen.getByTestId("status-line")).toHaveTextContent("Fan is working: 3 of 5 done.");
  await expect.element(screen.getByTestId("hero-sub")).toHaveTextContent("fan, step 2 of 7. About 5 min left at this pace. Nothing needs you yet.");
  // Arriving pins the live stage; a tap selects another and pins it, and nothing moves it after.
  await vi.waitFor(() => expect(router.state.location.search).toEqual({ stage: "stage_1" }));
  await rail.getByRole("button", { name: /^Step 1, research/ }).click();
  expect(router.state.location.search).toEqual({ stage: "stage_0" });
  await expect.element(rail.getByRole("button", { name: /^Step 1, research/ })).toHaveAttribute("aria-pressed", "true");
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/^research/);
  vi.useRealTimers();
});

test("on a phone the run opens on the hero with its numbers, then the rail, then the step", async () => {
  await page.viewport(390, 844);
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(at(21)));
  const running = run("running", [research("done"), voice("done"), video("running", timed(3, null))], { budget_usd: 10, spent_usd: 5.01, last_run_seconds: 1500 });
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(running) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("run-pill")).toHaveTextContent("running");
  await expect.element(screen.getByTestId("status-line")).toMatchTextContent(/^Video is working\.$/);
  await expect.element(screen.getByTestId("spend-stat")).toMatchTextContent(/\$5\.01 of \$10\.00$/);
  await expect.element(screen.getByTestId("steps-stat")).toMatchTextContent(/^2 of 3/);
  await expect.element(screen.getByTestId("last-run")).toHaveTextContent("so far, last run 25 min");
  // The stream's snapshots carry no last run; the one served with the run stays.
  FakeEventSource.emit("run.updated", { payload: { ...running, last_run_seconds: undefined, spent_usd: 5.5, updated_at: at(21) } });
  await expect.element(screen.getByTestId("spend-stat")).toMatchTextContent(/^\$5\.50 of/);
  await expect.element(screen.getByTestId("last-run")).toHaveTextContent("so far, last run 25 min");
  await expect.element(screen.getByRole("button", { name: "Pause" })).toBeVisible();
  // The top bar trades the world chip for the way back and the run menu.
  await expect.element(screen.getByRole("banner").getByRole("link", { name: "Runs" })).toHaveAttribute("href", "/worlds/world_1/runs");
  expect(screen.getByRole("button", { name: "Run actions" }).elements().filter((b) => b.checkVisibility())).toHaveLength(1);
  const top = (el: Element) => el.getBoundingClientRect().top;
  const rail = screen.getByTestId("timeline").element();
  expect(top(screen.getByTestId("hero").element())).toBeLessThan(top(rail));
  expect(top(rail)).toBeLessThan(top(screen.getByTestId("stage-panel").element()));
  expect(top(screen.getByTestId("stage-panel").element())).toBeLessThan(844);
  vi.useRealTimers();
});

test("on a phone the rail scrolls sideways, centres the selected step, and a tap pins another in the URL", async () => {
  await page.viewport(390, 844);
  const steps = Array.from({ length: 9 }, (_, i) => stage(i, `step ${i + 1}`, i % 3 ? "swarm" : "gate", "done", timed(i, i + 1)));
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(run("done", steps, { budget_usd: 10, spent_usd: 5.01 })) });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_6");
  const rail = screen.getByTestId("timeline");
  const picked = rail.getByRole("button", { name: /^Step 7,/ });
  await expect.element(picked).toHaveAttribute("aria-pressed", "true");
  const box = rail.element().getBoundingClientRect();
  const tile = picked.element().getBoundingClientRect();
  expect(rail.element().scrollLeft).toBeGreaterThan(0);
  expect(Math.abs(tile.left + tile.width / 2 - (box.left + box.width / 2))).toBeLessThan(2);
  for (const b of rail.getByRole("button").elements()) {
    const r = b.getBoundingClientRect();
    expect(Math.min(r.width, r.height)).toBeGreaterThanOrEqual(44);
  }
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
  await rail.getByRole("button", { name: /^Step 6,/ }).click();
  expect(router.state.location.search).toEqual({ stage: "stage_5" });
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/^step 6\s*Agents\s*step 6 of 9/);
  // The spend panel follows the step on a phone.
  await expect.element(screen.getByTestId("budget")).toHaveTextContent("$5.01 of $10.00");
});

test("on a phone the result video is capped with its facts under it", async () => {
  await page.viewport(390, 844);
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [research("done"), voice("done"), video("done")])),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  const player = screen.getByTestId("player");
  await expect.element(player).toBeVisible();
  const el = player.element() as HTMLVideoElement;
  // A tall video, as a phone short is: without the cap it would fill the screen.
  el.style.aspectRatio = "9 / 16";
  el.style.width = "100%";
  const box = el.getBoundingClientRect();
  expect(box.height).toBeLessThanOrEqual(300);
  const facts = screen.getByTestId("result").element().querySelector("dl")!;
  expect(facts.getBoundingClientRect().top).toBeGreaterThanOrEqual(box.bottom);
});

test("on a phone runs waiting, running and done never scroll sideways", async () => {
  await page.viewport(390, 844);
  const runs = [
    run("waiting_gate", [research("done"), voice("done"), video("done"), review("waiting", timed(7, null))], { budget_usd: 10, spent_usd: 5.01 }),
    run("running", [research("done"), voice("done"), video("running", timed(3, null)), review("pending"), publish("pending")]),
    run("done", [research("done"), voice("done"), video("done"), review("done"), publish("done")], { budget_usd: 40, spent_usd: 5.06 }),
  ];
  for (const r of runs) {
    fakeFetch({
      "GET /api/runs/run_1": () => Response.json(r),
      "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4]),
      "GET /api/gates": () => Response.json(r.status === "waiting_gate" ? [gate("approve", { stage_index: 3, stage_id: "stage_3" })] : []),
    });
    const { screen } = await mountAt("/worlds/world_1/runs/run_1");
    await expect.element(screen.getByTestId("stage-panel")).toBeVisible();
    await expect.element(screen.getByTestId("timeline")).toBeVisible();
    await expect.element(screen.getByTestId("hero")).toBeVisible();
    expect(document.documentElement.scrollWidth, r.status).toBeLessThanOrEqual(390);
    await screen.unmount();
  }
});

test("on a phone a run with many steps still to come never scrolls sideways", async () => {
  await page.viewport(390, 844);
  // Waiting at step 2 of 9: seven steps not started, each a tile the rail must hold.
  const later = Array.from({ length: 7 }, (_, i) => ({ ...stage(i + 2, `step ${i + 3}`, "connector", "pending"), started_at: null, ended_at: null }));
  const waiting = run("waiting_gate", [research("done"), stage(1, "pick", "gate", "waiting", { ...timed(2, null), ask: "Pick one." }), ...later]);
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(waiting), "GET /api/gates": () => Response.json([]) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("timeline")).toBeVisible();
  expect(screen.getByTestId("timeline").element().getBoundingClientRect().right).toBeLessThanOrEqual(390);
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
});

test("a step lists what went in, linked to the step that made it, and every file it made", async () => {
  const script = made("stage_0", "script.md", { body: "# Script" });
  const note = made("stage_2", "notes.md", { type: "note" });
  const later = made("stage_4", "timings.json"); // a later step's file of the same name never counts
  const done = run("done", [
    research("done"),
    { ...voice("done"), inputs: ["script.md"] },
    { ...video("done"), inputs: ["timings.json", "missing.md"] },
    review("done"),
    publish("done"),
  ]);
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(done),
    "GET /api/runs/run_1/artifacts": () => Response.json([script, timings, mp4, note, later]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_2");
  await screen.getByRole("tab", { name: /^Inputs/ }).click();
  const ins = screen.getByTestId("inputs");
  await expect.element(ins.getByTestId("input").first()).toMatchTextContent(/^timings\.json from step 2, voice$/);
  await expect.element(ins.getByRole("link", { name: "step 2, voice" })).toHaveAttribute("href", "/worlds/world_1/runs/run_1?stage=stage_1");
  await expect.element(ins.getByRole("link", { name: "timings.json" })).toHaveAttribute("href", "/api/worlds/world_1/files/runs/run_1/stage_1/artifacts/timings.json");
  await expect.element(ins.getByTestId("input").nth(1)).toMatchTextContent(/missing\.md not made by an earlier step yet/);
  await screen.getByRole("tab", { name: "Details" }).click();
  await screen.getByText("All files (2)").click();
  const files = screen.getByTestId("all-files");
  await expect.element(files.getByRole("link", { name: "video.mp4" })).toHaveAttribute("href", "/api/worlds/world_1/files/runs/run_1/stage_2/artifacts/video.mp4");
  await expect.element(files.getByRole("link", { name: "notes.md" })).toBeVisible();
});

test("an answered review gate shows the video it approved, above the decision", async () => {
  const done = run("done", [research("done"), voice("done"), video("done"), review("done"), publish("done")], {
    decisions: [{ id: "d1", stage_index: 3, stage_name: "review", kind: "approve", choice: "video.mp4", note: "", send_back_to: null, path: "/x", decided_at: at(9), artifact: mp4.path }],
  });
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(done),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4, posted]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_3");
  const gatePanel = screen.getByTestId("gate-panel");
  await expect.element(gatePanel.getByTestId("under-review").getByTestId("player")).toHaveAttribute("src", "/api/worlds/world_1/files/runs/run_1/stage_2/artifacts/video.mp4");
  expect(screen.getByTestId("inputs").query()).toBeNull();
});

test("on a phone a run still loading shows its skeleton under the way back, never an empty page", async () => {
  await page.viewport(390, 844);
  let release = () => undefined as void;
  const loaded = new Promise<void>((done) => (release = done));
  const waiting = run("waiting_gate", [research("done"), voice("done"), video("done"), review("waiting", timed(7, null))]);
  fakeFetch({ "GET /api/runs/run_1": async () => (await loaded, Response.json(waiting)) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByRole("banner").getByRole("link", { name: "Runs" })).toBeVisible();
  const busy = document.querySelector("main [aria-busy='true']")!;
  expect(busy).not.toBeNull();
  // The title, the hero, the rail and the panel each hold their place.
  for (const part of [".sk-title", ".sk-hero", ".sk-rail", ".sk-panel"]) {
    const box = busy.querySelector(part)!.getBoundingClientRect();
    expect(box.height, part).toBeGreaterThan(0);
  }
  expect(screen.getByText("Loading...").query()).toBeNull();
  release();
  await expect.element(screen.getByRole("button", { name: /^Step 4, review/ })).toBeVisible();
  expect(document.querySelector("[aria-busy='true']")).toBeNull();
});

test("on a phone an 11-step run's rail gives every step a 44px tap and stays inside the screen", async () => {
  await page.viewport(390, 844);
  const steps = Array.from({ length: 11 }, (_, i) => stage(i, `step ${i + 1}`, "connector", i < 10 ? "done" : "running", i === 0 ? timed(0, 40) : timed(40 + i, i < 10 ? 41 + i : null)));
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(run("running", steps)) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  const rail = screen.getByTestId("timeline");
  await expect.element(rail).toBeVisible();
  const boxes = rail.getByRole("button").elements().map((b) => b.getBoundingClientRect());
  expect(boxes).toHaveLength(11);
  for (const b of boxes) expect(Math.min(b.width, b.height)).toBeGreaterThanOrEqual(44);
  expect(rail.element().getBoundingClientRect().right).toBeLessThanOrEqual(390);
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
  // The live step, the last, is scrolled into the middle of view on arrival.
  const live = rail.getByRole("button", { name: /^Step 11,/ }).element().getBoundingClientRect();
  expect(live.right).toBeLessThanOrEqual(390);
  // Ask this run is a thumb tap too.
  expect(screen.getByRole("button", { name: "Ask this run" }).element().getBoundingClientRect().height).toBeGreaterThanOrEqual(44);
});

test("on a phone the run menu's button is a borderless 44px tap", async () => {
  await page.viewport(390, 844);
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(run("running", [research("done"), voice("running", timed(2, null))])) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByRole("banner").getByRole("link", { name: "Runs" })).toBeVisible();
  const menu = screen.getByRole("button", { name: "Run actions" }).elements().find((b) => b.checkVisibility())!;
  const box = menu.getBoundingClientRect();
  expect([box.width, box.height]).toEqual([44, 44]);
  expect(getComputedStyle(menu).borderTopColor).toBe("rgba(0, 0, 0, 0)");
});

test("approving: the action bar slides out first, then the answered state takes its place", async () => {
  const waiting = run("waiting_gate", [research("done"), voice("done"), video("done"), review("waiting", timed(7, null))]);
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(waiting),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4]),
    "GET /api/gates": () => Response.json([gate("approve", { stage_index: 3, stage_id: "stage_3", earlier_stages: ["video"] })]),
    "POST /api/runs/run_1/decision": () => Response.json(waiting),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_3");
  const panel = screen.getByTestId("stage-panel");
  await expect.element(panel.getByRole("button", { name: "Approve" })).toBeVisible();
  // With motion on, the bar's slide out is seen before the swap.
  const motion = window.matchMedia;
  vi.spyOn(window, "matchMedia").mockImplementation((q) => (q.includes("reduced-motion") ? ({ matches: false } as MediaQueryList) : motion.call(window, q)));
  // What the panel showed at each change: the leaving bar must come, and before the answered state.
  const seen: string[] = [];
  const watch = new MutationObserver(() => {
    const el = panel.element();
    const now = el.querySelector("[data-testid='answered']") ? "answered" : el.querySelector(".inline-gate.leaving .gate-actions") ? "leaving" : null;
    if (now && seen.at(-1) !== now) seen.push(now);
  });
  watch.observe(panel.element(), { subtree: true, childList: true, attributes: true });
  await panel.getByRole("button", { name: "Approve" }).click();
  await expect.element(panel.getByTestId("answered")).toMatchTextContent(/^You approved it at \d/);
  watch.disconnect();
  expect(seen).toEqual(["leaving", "answered"]);
  expect(panel.getByRole("button", { name: "Approve" }).query()).toBeNull();
});

test("failed: the run opens on the failed step, not the retro after it, with one plain sentence, the exception behind Details, and the ways on", async () => {
  const error = "ConnectorError: no earlier stage of this run left a file named 'missing.md'\nTraceback line";
  const failed = run("failed", [research("done"), { ...video("failed"), index: 1, id: "stage_1", error }, stage(2, "retro", "retro", "done", timed(8, 9))], { revision: 2 });
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(failed),
    "POST /api/runs/run_1/changes/propose": async (req) =>
      Response.json({ change: await req.json(), stage_name: "video", before: { video: "failed" }, after: { video: "pending" }, violations: [], revision: 2, in_place: false, fork_from: "video", cost_usd: 0, budget_left_usd: null }),
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1");
  await vi.waitFor(() => expect(router.state.location.search).toEqual({ stage: "stage_1" }));
  const failure = screen.getByTestId("failure");
  await expect.element(failure.getByText("No earlier stage of this run left a file named 'missing.md'.")).toBeVisible();
  // The exception and its output wait behind Details.
  await expect.element(failure.getByTestId("stage-log")).not.toBeVisible();
  await failure.getByText("Details").click();
  await expect.element(failure.getByTestId("stage-log")).toMatchTextContent(/^ConnectorError: no earlier stage.*\s*Traceback line$/);
  await failure.getByRole("button", { name: "Retry from this stage" }).click();
  await expect.element(screen.getByTestId("change-card")).toBeVisible();
  await failure.getByRole("button", { name: "Ask this run" }).click();
  await expect.element(screen.getByRole("button", { name: "Ask this run", expanded: true })).toBeVisible();
});

test("live: the clock ticks each second while it runs and holds once it ends; the spend ticks; the step's latest line shows", async () => {
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
  vi.setSystemTime(new Date(at(21)));
  const stages = [research("done"), voice("done"), video("running", timed(3, null))];
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("running", stages, { spent_usd: 1 })),
    "GET /api/runs/run_1/stages/stage_2/log": () => Response.json([log(1, { kind: "session", detail: "started on claude-opus-5-5" })]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  const clock = screen.getByTestId("elapsed");
  await expect.element(clock).toHaveTextContent("21m 0s");
  await expect.element(clock).toHaveAttribute("data-live", "true");
  vi.advanceTimersByTime(1000);
  await expect.element(clock).toHaveTextContent("21m 1s");
  await expect.element(screen.getByTestId("live-line")).toHaveTextContent("Builder: Started on claude-opus-5-5");
  FakeEventSource.emit("agent.logged", { payload: log(2, { kind: "result", detail: "Rendered the frames." }) });
  await expect.element(screen.getByTestId("live-line")).toHaveTextContent("Builder: Rendered the frames.");

  FakeEventSource.emit("run.updated", { payload: run("running", stages, { spent_usd: 1.25, updated_at: at(22) }) });
  // The old figure slides out and the new one in.
  await vi.waitFor(() => expect(screen.getByTestId("spend-stat").element().querySelector(".tick-in")?.textContent).toBe("$1.25"), { interval: 1 });
  expect(screen.getByTestId("spend-stat").element().querySelector(".tick")?.getAttribute("data-dir")).toBe("up");

  const ended = run("done", [research("done"), voice("done"), video("done", timed(3, 21))], { spent_usd: 1.25, updated_at: at(23) });
  FakeEventSource.emit("run.updated", { payload: ended });
  await expect.element(screen.getByTestId("live-line")).not.toBeInTheDocument();
  // A done run's pill pops once, as it lands, and a notice says so.
  await expect.element(screen.getByTestId("run-pill")).toHaveClass("pop");
  await expect.element(screen.getByText(`${ended.name} is done.`)).toBeVisible();
  const took = screen.getByTestId("hero").element().textContent;
  vi.advanceTimersByTime(3000);
  expect(screen.getByTestId("hero").element().textContent).toBe(took);
  vi.useRealTimers();
});

test("done: the hero says what it made and how long against the last run, and opens the main file; arriving at it does not pop", async () => {
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [research("done"), voice("done"), video("done")], { spent_usd: 0.42, last_run_seconds: 600 })),
    "GET /api/runs/run_1/artifacts": () => Response.json([timings, mp4]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  const hero = screen.getByTestId("hero");
  await expect.element(screen.getByTestId("status-line")).toHaveTextContent("Done in 7 min. Made video.mp4.");
  await expect.element(hero.getByTestId("hero-sub")).toHaveTextContent("3 min faster than last time.");
  await expect.element(hero.getByTestId("last-run")).toHaveTextContent("took, last run 10 min");
  await expect.element(hero.getByTestId("spend-stat")).toHaveTextContent("$0.42 spent");
  await expect.element(hero.getByTestId("steps-stat")).toMatchTextContent(/^3 of 3/);
  await expect.element(hero.getByRole("link", { name: "Open video.mp4" })).toBeVisible();
  await expect.element(screen.getByTestId("run-pill")).not.toHaveClass("pop");
});

test("a first run has no last run to measure against, and the hero says nothing about one", async () => {
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(run("done", [research("done")], { last_run_seconds: null })) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("last-run")).toMatchTextContent(/^took$/);
  expect(screen.getByTestId("hero-sub").query()).toBeNull();
});

test("the hero's one action follows the run: answer the gate, pause, resume, retry the failed step", async () => {
  const waiting = run("waiting_gate", [research("done"), { ...review("waiting", timed(2, null)), index: 1, id: "stage_1" }]);
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(waiting),
    "GET /api/gates": () => Response.json([gate("approve", { stage_index: 1, stage_id: "stage_1" })]),
  });
  let { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_0");
  await screen.getByTestId("hero").getByRole("button", { name: "Answer review" }).click();
  await expect.element(screen.getByRole("button", { name: /^Step 2, review/ })).toHaveAttribute("aria-pressed", "true");
  // On the gate itself its card is the action.
  expect(screen.getByTestId("hero").getByRole("button").query()).toBeNull();
  await screen.unmount();

  const posted: string[] = [];
  for (const [status, name] of [["running", "Pause"], ["paused", "Resume"]] as const) {
    fakeFetch({
      "GET /api/runs/run_1": () => Response.json(run(status, [research("running", timed(0, null))])),
      [`POST /api/runs/run_1/${name.toLowerCase()}`]: () => (posted.push(name), Response.json(run(status, []))),
    });
    ({ screen } = await mountAt("/worlds/world_1/runs/run_1"));
    await screen.getByTestId("hero").getByRole("button", { name }).click();
    await vi.waitFor(() => expect(posted.at(-1)).toBe(name));
    await screen.unmount();
  }

  const failed = run("failed", [research("done"), { ...video("failed"), index: 1, id: "stage_1", error: "it broke" }], { revision: 2 });
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(failed),
    "POST /api/runs/run_1/changes/propose": async (req) =>
      Response.json({ change: await req.json(), stage_name: "video", before: { video: "failed" }, after: { video: "pending" }, violations: [], revision: 2, in_place: true, fork_from: null, cost_usd: 0, budget_left_usd: null }),
  });
  ({ screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_0"));
  await screen.getByTestId("hero").getByRole("button", { name: "Retry video" }).click();
  await expect.element(screen.getByTestId("change-card")).toBeVisible();
  await expect.element(screen.getByRole("button", { name: /^Step 2, video/ })).toHaveAttribute("aria-pressed", "true");
});

test("on a phone the step waiting for you is amber with its wait under it, the hero asks the question, and the run menu is a sheet", async () => {
  await page.viewport(390, 844);
  const waiting = run("waiting_gate", [research("done"), voice("done"), video("done"), review("waiting", timed(7, null))]);
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(waiting),
    "GET /api/gates": () => Response.json([gate("approve", { stage_index: 3, stage_id: "stage_3" })]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  const now = screen.getByRole("button", { name: /^Step 4, review/ });
  await expect.element(now).toHaveAttribute("aria-current", "step");
  expect(now.element().closest("li")!.className).toContain("node-waiting");
  expect(now.element().querySelector(".dt")!.textContent).toMatch(/^waiting \d/);
  await expect.element(screen.getByTestId("run-pill")).toHaveTextContent("needs you");
  await expect.element(screen.getByTestId("status-line")).toHaveTextContent("Waiting for you: Watch it. Approve or send back.");
  await expect.element(screen.getByTestId("hero-sub")).toMatchTextContent(/^review, step 4 of 4\. Waiting \d+/);

  const opener = screen.getByRole("button", { name: "Run actions" }).elements().find((b) => b.checkVisibility()) as HTMLElement;
  opener.click();
  const sheet = screen.getByRole("dialog", { name: "Run actions" });
  await expect.element(sheet.getByRole("menuitem", { name: /^Abort run/ })).toBeVisible();
  expect(sheet.element().getBoundingClientRect().top).toBeGreaterThan(screen.getByRole("heading", { level: 1 }).element().getBoundingClientRect().bottom);
  await userEvent.keyboard("{Escape}");
  await expect.element(sheet).not.toBeInTheDocument();
});

test("a rerun stage that runs again shows no failure from its previous attempt (issue 527)", async () => {
  const error = "blender_render: the finish step exited with 1";
  const live = run("running", [research("done"), { ...video("running"), index: 1, id: "stage_1", error }], { revision: 3 });
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(live) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_1");
  await expect.element(screen.getByTestId("stage-panel")).toBeVisible();
  expect(screen.getByTestId("failure").query()).toBeNull();
});

test("only a gate's send-backs read as Sent back: a Follow-up or Rerun is no send-back", async () => {
  const change = (kind: string, id: string) => ({ id, run_id: "run_1", kind, stage_id: "stage_0", stage_index: 0, stage_name: "research", payload: { note: "Cut it." }, before: {}, by: "operator", at: "2026-10-26T10:03:00+00:00", revision: 3 });
  const followed = run("waiting_gate", [research("done"), review("waiting", timed(7, null))], { send_backs: 1, changes: [change("follow_up", "change_1")] });
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(followed), "GET /api/gates": () => Response.json([]) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("status-line")).toBeVisible();
  expect(screen.getByTestId("status-line").element().textContent).not.toContain("Sent back");
  FakeEventSource.emit("run.updated", { payload: { ...followed, send_backs: 2, revision: 9, updated_at: "2026-10-26T10:09:00+00:00" } });
  await expect.element(screen.getByTestId("status-line")).toMatchTextContent(/Sent back once\.\s*$/);
});

test("on a 390 px phone a run whose family made things a package's app holds says so in one small line", async () => {
  await page.viewport(390, 844);
  const open = "https://tray.example.ts.net:8765/#/review";
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(run("done", [research("done", timed(0, 1))])),
    "GET /api/worlds/world_1": () => Response.json(world),
    "GET /api/worlds/world_1/runs/run_1/review-feed": () => Response.json([{ label: "Tray things", count: 2, open_url: open }]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  const line = screen.getByTestId("feed-line");
  await expect.element(line).toMatchTextContent(/^2 Tray things from this run need review\.Open$/);
  const link = line.getByRole("link", { name: "Open" });
  await expect.element(link).toHaveAttribute("href", open);
  expect(link.element().getBoundingClientRect().height).toBeGreaterThanOrEqual(44);
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
});
