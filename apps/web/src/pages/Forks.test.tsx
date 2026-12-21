import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { page, userEvent } from "vitest/browser";

import { FakeEventSource, fakeFetch, run, stage } from "../test/fakes";
import { mountAt } from "../test/mount";
import "../index.css";

const ts = "2026-10-26T10:00:00+00:00";
const video = { id: "world_1", name: "Video", purpose: "", created_at: ts };
const source = { id: "run_1", world_id: "world_1", name: "Render then pick" };
const forked = { id: "run_2", world_id: "world_1", name: "Render then pick" };
const done = run("done", [
  stage(0, "research", "swarm", "done"),
  stage(1, "pick", "gate", "done"),
  stage(2, "render", "connector", "done"),
]);

beforeEach(async () => {
  FakeEventSource.install();
  await page.viewport(1280, 800); // the step list sits beside the step; a phone has it in a sheet
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

/** The run menu, opened. */
async function runMenu(screen: Awaited<ReturnType<typeof mountAt>>["screen"]) {
  await screen.getByRole("button", { name: "Run actions" }).click();
  return screen.getByRole("menu", { name: "Run actions" });
}

test("a finished stage offers a fork, which posts the stage and opens the new run", async () => {
  let body: unknown = null;
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(done),
    "POST /api/runs/run_1/fork": async (req) => {
      body = await req.json();
      return Response.json({ ...done, id: "run_2", status: "queued" }, { status: 201 });
    },
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_1");
  // The run menu offers it from the selected step, and says where it lands.
  const menu = await runMenu(screen);
  await expect.element(menu.getByRole("menuitem", { name: /^Fork from/ })).toMatchTextContent(
    "Fork from pickOpens a new run that keeps every step before pick; this one stays as it is",
  );
  expect(menu.getByRole("menuitem", { name: /^Fork from/ }).elements()).toHaveLength(1);
  await menu.getByRole("menuitem", { name: /^Fork from pick/ }).click();
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/worlds/world_1/runs/run_2"));
  expect(body).toEqual({ stage: 1, current: false });
});

test("a fork on the current version posts current, keeping the earlier steps and answers", async () => {
  let body: unknown = null;
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(done),
    "POST /api/runs/run_1/fork": async (req) => {
      body = await req.json();
      return Response.json({ ...done, id: "run_2", status: "queued" }, { status: 201 });
    },
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_2");
  const menu = await runMenu(screen);
  await menu.getByRole("menuitem", { name: /^Fork onto the current version from render/ }).click();
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/worlds/world_1/runs/run_2"));
  expect(body).toEqual({ stage: 2, current: true });
});

test("only stages that finished, after finished stages, can be forked from", async () => {
  const waiting = run("waiting_gate", [
    stage(0, "research", "swarm", "done"),
    stage(1, "pick", "gate", "waiting"),
    stage(2, "render", "connector", "pending"),
  ]);
  fakeFetch({ "GET /api/runs/run_1": () => Response.json(waiting) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/^pick/);
  let menu = await runMenu(screen);
  await expect.element(menu.getByRole("menuitem", { name: /^Pause/ })).toBeVisible();
  expect(menu.getByRole("menuitem", { name: /^Fork from/ }).elements()).toHaveLength(0);
  await userEvent.keyboard("{Escape}"); // the open menu lies over the rail
  await screen.getByRole("button", { name: /^Step 1, research/ }).click();
  menu = await runMenu(screen);
  await expect.element(menu.getByRole("menuitem", { name: /^Fork from research/ })).toBeVisible();
  await userEvent.keyboard("{Escape}"); // the open menu lies over the rail
  await screen.getByRole("button", { name: /^Step 3, render/ }).click();
  await expect.element(screen.getByTestId("stage-panel")).toMatchTextContent(/^render/);
  menu = await runMenu(screen);
  await expect.element(menu.getByRole("menuitem", { name: /^Pause/ })).toBeVisible();
  expect(menu.getByRole("menuitem", { name: /^Fork from/ }).elements()).toHaveLength(0);
});

test("a refused fork shows the API's reason", async () => {
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(done),
    "POST /api/runs/run_1/fork": () => Response.json({ detail: "stage pick has not finished" }, { status: 409 }),
  });
  const { screen } = await mountAt("/worlds/world_1/runs/run_1");
  await (await runMenu(screen)).getByRole("menuitem", { name: /^Fork from render/ }).click();
  await expect.element(screen.getByRole("alert")).toHaveTextContent("stage pick has not finished");
});

test("a fork names its source and the source lists its forks; a promote names its artifact", async () => {
  const fork = run("queued", done.stages, { ...forked, forked_from: source, fork_stage_index: 1 });
  const parent = run("done", done.stages, { forks: [forked] });
  const promoted = run("queued", done.stages, { id: "run_3", promoted_from: "runs/run_1/stage_0/artifacts/ideas.md" });
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(parent),
    "GET /api/runs/run_2": () => Response.json(fork),
    "GET /api/runs/run_3": () => Response.json(promoted),
  });
  const forkPage = await mountAt("/worlds/world_1/runs/run_2");
  await expect
    .element(forkPage.screen.getByTestId("forked-from"))
    .toMatchTextContent(/Forked from Render then pick at stage 2\. The earlier stages were copied, not run again\./);
  await expect
    .element(forkPage.screen.getByTestId("forked-from").getByRole("link"))
    .toHaveAttribute("href", "/worlds/world_1/runs/run_1");

  const parentPage = await mountAt("/worlds/world_1/runs/run_1");
  await expect.element(parentPage.screen.getByTestId("forks")).toMatchTextContent(/Forks: Render then pick/);
  await expect
    .element(parentPage.screen.getByTestId("forks").getByRole("link"))
    .toHaveAttribute("href", "/worlds/world_1/runs/run_2");

  const promotedPage = await mountAt("/worlds/world_1/runs/run_3");
  await expect
    .element(promotedPage.screen.getByTestId("promoted-from"))
    .toMatchTextContent(/Promoted from ideas\.md in the library; the skipped stages never ran\./);
  await expect
    .element(promotedPage.screen.getByRole("link", { name: "library" }))
    .toHaveAttribute("href", "/worlds/world_1/library");
});

test("a retry forked onto a newer workflow version says which version it runs and which it was", async () => {
  const retried = run("queued", done.stages, { ...forked, workflow_version: 9, forked_from: { ...source, workflow_version: 5 }, fork_stage_index: 0 });
  fakeFetch({ "GET /api/runs/run_2": () => Response.json(retried) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_2");
  await expect
    .element(screen.getByTestId("forked-from"))
    .toMatchTextContent(/Forked from Render then pick from its first stage, with the same input\. Runs v9 of its workflow, was v5: the workflow was saved again since\./);
});

test("the runs page labels a fork with its source", async () => {
  const fork = run("queued", done.stages, { ...forked, forked_from: source, fork_stage_index: 1 });
  fakeFetch({
    "GET /api/worlds/world_1": () => Response.json(video),
    "GET /api/worlds/world_1/runs": () => Response.json([fork, run("done", done.stages)]),
  });
  const { screen } = await mountAt("/worlds/world_1/runs");
  await expect.element(screen.getByTestId("fork-of")).toMatchTextContent("fork of Render then pick");
  await expect.element(screen.getByTestId("fork-of").getByRole("link")).toHaveAttribute("href", "/worlds/world_1/runs/run_1");
  expect(screen.getByTestId("fork-of").elements()).toHaveLength(1);
});

const reusing = run("failed", [
  stage(0, "research", "swarm", "done", { config: { reuse: true } }),
  stage(1, "pick", "gate", "done", { config: { reuse: true } }),
  stage(2, "render", "connector", "failed", { config: { reuse: true } }),
]);

test("a run of a workflow that reuses runs again instead of forking, the whole run or one stage fresh", async () => {
  const bodies: unknown[] = [];
  fakeFetch({
    "GET /api/runs/run_1": () => Response.json(reusing),
    "POST /api/runs/run_1/again": async (req) => {
      bodies.push(await req.json());
      return Response.json({ ...reusing, id: "run_2", status: "queued" }, { status: 201 });
    },
  });
  const { screen, router } = await mountAt("/worlds/world_1/runs/run_1?stage=stage_0");
  let menu = await runMenu(screen);
  expect(menu.getByRole("menuitem", { name: /^Fork/ }).elements()).toHaveLength(0);
  await expect.element(menu.getByRole("menuitem", { name: /^Run again, making research fresh/ })).toBeVisible();
  await menu.getByRole("menuitem", { name: /^Run again A new run/ }).click();
  await vi.waitFor(() => expect(router.state.location.pathname).toBe("/worlds/world_1/runs/run_2"));
  expect(bodies).toEqual([{ fresh_stage: null }]);

  const again = await mountAt("/worlds/world_1/runs/run_1?stage=stage_0");
  menu = await runMenu(again.screen);
  await menu.getByRole("menuitem", { name: /^Run again, making research fresh/ }).click();
  await vi.waitFor(() => expect(bodies).toEqual([{ fresh_stage: null }, { fresh_stage: "research" }]));
});

test("a run again names the run it runs again and the stage it made fresh", async () => {
  const again = run("queued", reusing.stages, {
    id: "run_2",
    again_from: { run_id: "run_1", name: "Render then pick", workflow_version: 1, fresh: "research", at: ts, by: "operator" },
  });
  fakeFetch({ "GET /api/runs/run_2": () => Response.json(again) });
  const { screen } = await mountAt("/worlds/world_1/runs/run_2");
  await expect
    .element(screen.getByTestId("again-from"))
    .toMatchTextContent(/Run again of Render then pick, making research fresh\. Its finished work and answers are reused/);
  await expect.element(screen.getByTestId("again-from").getByRole("link")).toHaveAttribute("href", "/worlds/world_1/runs/run_1");
});
