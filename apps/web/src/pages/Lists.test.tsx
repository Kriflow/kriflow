import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { page } from "vitest/browser";

import "../index.css";

import type { components } from "../api/schema";
import { FakeEventSource, fakeFetch } from "../test/fakes";
import { answerConfirm, mountAt } from "../test/mount";

type WorldList = components["schemas"]["WorldList"];
type Entry = components["schemas"]["Entry"];

const ts = "2026-11-20T10:00:00+00:00";
const ideas: WorldList = { world_id: "world_1", name: "ideas", statuses: ["pitched", "making"], done: [], rejected: [], review: [], created_at: ts, updated_at: ts, published: null, working: [], parked: null, max_failures: 2 };
const entry = (key: string, title: string, claimed_by: string | null = null): Entry => ({
  list: "ideas", key, title, status: "pitched", score: null, fields: {}, file: null, claimed_by, runs: claimed_by ? [claimed_by] : [], created_at: ts, updated_at: ts, real_status: "pitched",
});
const base = {
  "GET /api/worlds": () => Response.json([{ id: "world_1", name: "Video", purpose: "", created_at: ts }]),
  "GET /api/gates": () => Response.json([]),
};

beforeEach(async () => {
  FakeEventSource.install();
  await page.viewport(1280, 800);
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("a world with no lists creates one from a form: name, statuses, and which are done, rejected or wait", async () => {
  let lists: WorldList[] = [];
  let sent: unknown = null;
  fakeFetch({
    ...base,
    "GET /api/worlds/world_1/lists": () => Response.json(lists),
    "PUT /api/worlds/world_1/lists/leads": async (req) => {
      sent = await req.json();
      lists = [{ ...ideas, name: "leads", statuses: ["new", "contacted", "won", "lost"] }];
      return Response.json(lists[0]);
    },
    "GET /api/worlds/world_1/lists/leads/entries": () => Response.json([]),
  });
  await page.viewport(390, 844);
  const { screen } = await mountAt("/worlds/world_1/lists");
  await expect.element(screen.getByTestId("no-lists")).toBeVisible();
  await screen.getByRole("button", { name: "New list" }).click();
  const form = screen.getByRole("dialog");
  await form.getByLabelText("Name", { exact: true }).fill("leads");
  await form.getByLabelText("Statuses, in order").fill("new, contacted, won,lost");
  await form.getByRole("group", { name: "Done" }).getByLabelText("won").click();
  await form.getByRole("group", { name: "Rejected" }).getByLabelText("lost").click();
  await form.getByRole("group", { name: "Waits for you" }).getByLabelText("new").click();
  const create = form.getByRole("button", { name: "Create list" });
  expect(create.element().getBoundingClientRect().height).toBeGreaterThanOrEqual(44);
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
  await create.click();
  await expect.element(screen.getByText("Created leads.", { exact: true })).toBeVisible(); // a toast
  expect(sent).toEqual({ statuses: ["new", "contacted", "won", "lost"], done: ["won"], rejected: ["lost"], review: ["new"], working: [], max_failures: 2 });
  await expect.element(screen.getByText("0 Entries in leads.")).toBeVisible();
});

test("a refused name keeps the form open with the API's reason", async () => {
  fakeFetch({
    ...base,
    "GET /api/worlds/world_1/lists": () => Response.json([]),
    "PUT /api/worlds/world_1/lists/Bad%20Name": () => Response.json({ detail: "list 'Bad Name': use lowercase letters, digits, - and _ (up to 64)" }, { status: 422 }),
  });
  const { screen } = await mountAt("/worlds/world_1/lists");
  await screen.getByRole("button", { name: "New list" }).click();
  await screen.getByLabelText("Name", { exact: true }).fill("Bad Name");
  await screen.getByLabelText("Statuses, in order").fill("a");
  await screen.getByRole("button", { name: "Create list" }).click();
  await expect.element(screen.getByText(/Could not create: list 'Bad Name': use lowercase/)).toBeVisible();
  await expect.element(screen.getByRole("button", { name: "Create list" })).toBeVisible();
});

test("deleting a list confirms first and says how many Entries go with it", async () => {
  let lists = [ideas];
  const calls = fakeFetch({
    ...base,
    "GET /api/worlds/world_1/lists": () => Response.json(lists),
    "GET /api/worlds/world_1/lists/ideas/entries": () => Response.json([entry("a", "A"), entry("b", "B"), entry("c", "C")]),
    "DELETE /api/worlds/world_1/lists/ideas": () => {
      lists = [];
      return new Response(null, { status: 204 });
    },
  });
  await page.viewport(390, 844);
  const { screen } = await mountAt("/worlds/world_1/lists");
  const del = screen.getByRole("button", { name: "Delete list ideas" });
  await expect.element(del).toBeVisible();
  expect(del.element().getBoundingClientRect().height).toBeGreaterThanOrEqual(44);
  await del.click();
  expect(await answerConfirm(screen, "Cancel")).toContain("Delete the list ideas?Its 3 Entries go with it.This cannot be undone.");
  expect(calls).not.toContain("DELETE /api/worlds/world_1/lists/ideas");
  await del.click();
  await answerConfirm(screen, "Delete");
  await expect.element(screen.getByText("Deleted ideas and its 3 Entries.", { exact: true })).toBeVisible();
  await expect.element(screen.getByTestId("no-lists")).toBeVisible();
});

test("an Entry deletes from its sheet after a confirm; one a live run holds is refused with the reason", async () => {
  let entries = [entry("cats", "Cats"), entry("dogs", "Dogs", "run_1")];
  const calls = fakeFetch({
    ...base,
    "GET /api/worlds/world_1/lists": () => Response.json([ideas]),
    "GET /api/worlds/world_1/lists/ideas/entries": () => Response.json(entries),
    "GET /api/worlds/world_1/lists/ideas/entries/cats": () => Response.json({ ...entries[0], history: [] }),
    "GET /api/worlds/world_1/lists/ideas/entries/dogs": () => Response.json({ ...entry("dogs", "Dogs", "run_1"), history: [] }),
    "DELETE /api/worlds/world_1/lists/ideas/entries/cats": () => {
      entries = entries.filter((e) => e.key !== "cats");
      return new Response(null, { status: 204 });
    },
    "DELETE /api/worlds/world_1/lists/ideas/entries/dogs": () =>
      Response.json({ detail: "Entry 'dogs' of ideas is held by run run_1, which has not ended" }, { status: 409 }),
  });
  await page.viewport(390, 844);
  const { screen } = await mountAt("/worlds/world_1/lists");
  await screen.getByRole("button", { name: /^Cats/ }).click();
  const del = screen.getByTestId("entry-sheet").getByRole("button", { name: "Delete" });
  await expect.element(del).toBeVisible();
  expect(del.element().getBoundingClientRect().height).toBeGreaterThanOrEqual(44);
  await del.click();
  expect(await answerConfirm(screen, "Cancel")).toContain("Delete Cats?It leaves ideas.This cannot be undone.");
  expect(calls).not.toContain("DELETE /api/worlds/world_1/lists/ideas/entries/cats");
  await screen.getByRole("button", { name: /^Cats/ }).click();
  await screen.getByTestId("entry-sheet").getByRole("button", { name: "Delete" }).click();
  await answerConfirm(screen, "Delete");
  await expect.element(screen.getByText("Deleted Cats.", { exact: true })).toBeVisible();
  await expect.element(screen.getByRole("button", { name: /^Cats/ })).not.toBeInTheDocument();

  await screen.getByRole("button", { name: /^Dogs/ }).click();
  await screen.getByTestId("entry-sheet").getByRole("button", { name: "Delete" }).click();
  await answerConfirm(screen, "Delete");
  await expect.element(screen.getByText(/Could not delete: Entry 'dogs' of ideas is held by run run_1/)).toBeVisible();
  await expect.element(screen.getByRole("button", { name: /^Dogs/ })).toBeVisible();
});

test("an Entry reads whole on a phone: long values first and wrapped, one column, its file inline, Move on top", async () => {
  const long = "Sent out for cigarettes, he comes back three days later with a fish and a story nobody in the village believes.";
  const fields = { draft: "", kind: "joke", original: long, payoff: `${long} Twice.`, n: 3 };
  let sent: unknown = null;
  fakeFetch({
    ...base,
    "GET /api/worlds/world_1/lists": () => Response.json([ideas]),
    "GET /api/worlds/world_1/lists/ideas/entries": () => Response.json([{ ...entry("a", "Fishing again"), fields, file: "assets/pitch.md" }]),
    "GET /api/worlds/world_1/lists/ideas/entries/a": () => Response.json({ ...entry("a", "Fishing again"), fields, file: "assets/pitch.md", score: 8, history: [] }),
    "GET /api/worlds/world_1/files/assets/pitch.md": () => new Response("---\nx: 1\n---\n# Pitch\n\nWhy it **scores** 8."),
    "PATCH /api/worlds/world_1/lists/ideas/entries/a": async (req) => {
      sent = await req.json();
      return Response.json({ ...entry("a", "Fishing again"), fields, score: 8 });
    },
  });
  await page.viewport(390, 844);
  const { screen } = await mountAt("/worlds/world_1/lists");

  // The card wraps its first fields, clamped, with no empty ones.
  const card = screen.getByRole("button", { name: /^Fishing again/ });
  await expect.element(card).toBeVisible();
  const shownFields = [...card.element().querySelectorAll(".entry-field")];
  expect(shownFields.map((f) => f.firstChild?.textContent)).toEqual(["kind", "original", "payoff"]);
  for (const f of shownFields) expect(f.getBoundingClientRect().height).toBeLessThanOrEqual(3 * 1.5 * 12 + 2);
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
  await card.click();

  const sheet = screen.getByTestId("entry-sheet");
  await expect.element(sheet.getByTestId("entry-file")).toHaveTextContent("PitchWhy it scores 8.") // its front matter gone;
  const labels = [...sheet.element().querySelectorAll(".entry-edit label")];
  expect(labels.map((l) => l.firstChild?.textContent)).toEqual(["original", "payoff", "draft", "kind", "n", "Score"]);
  // Every value shows in full, none scrolls inside its box, all in one column.
  for (const box of sheet.element().querySelectorAll("textarea")) expect(box.scrollHeight).toBeLessThanOrEqual(box.clientHeight + 2);
  expect(new Set(labels.map((l) => Math.round(l.getBoundingClientRect().left))).size).toBe(1);
  expect(sheet.getByLabelText("original", { exact: true }).element().getBoundingClientRect().height).toBeGreaterThan(60);
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
  // Move comes before the fields.
  const move = sheet.getByRole("button", { name: "Move" }).element().getBoundingClientRect();
  expect(move.top).toBeLessThan(labels[0]!.getBoundingClientRect().top);
  await expect.element(sheet.getByRole("link", { name: "Open file" })).toBeVisible();

  await page.viewport(1280, 800);
  // An edit saves only what changed, typed back as it was stored.
  await sheet.getByLabelText("payoff", { exact: true }).fill("Twice.");
  await sheet.getByLabelText("n", { exact: true }).fill("4");
  await sheet.getByRole("button", { name: "Save" }).click();
  await expect.element(screen.getByText("Saved.", { exact: true })).toBeVisible();
  expect(sent).toEqual({ fields: { payoff: "Twice.", n: 4 }, score: null, note: "" });
});
