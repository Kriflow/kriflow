import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { expect, test } from "vitest";
import { render } from "vitest-browser-react";

import "../index.css";

import { choosable, underReview } from "../api/answer";
import { artifact } from "../test/fakes";
import { ArtifactCards, ArtifactView, imageSrc, Markdown, mdBlocks } from "./Artifacts";

/** `ui` under a router of its own, for the source links (router Links). */
const routed = (ui: ReactNode) =>
  render(<RouterProvider router={createRouter({ routeTree: createRootRoute({ component: () => ui }), history: createMemoryHistory() })} />);

const chase = artifact({
  name: "idea-chase.md",
  path: "runs/run_1/stage_0/artifacts/idea-chase.md",
  title: "The chase",
  fields: { rank: 2, reason: "A slower open than the hook.", sources: [] },
  body: "# The chase\n\nA chase in 30 seconds, cut to the beat.",
});
const hooks = artifact({
  name: "idea-hooks.md",
  path: "runs/run_1/stage_0/artifacts/idea-hooks.md",
  title: "Hook first",
  fields: {
    rank: 1,
    hook: "Wait for it",
    why: "Hooks in the first second win.",
    sources: ["runs/run_1/stage_0/notes/trends.md#p3"],
  },
  body: "# Hook first\n\nOpen on the hook.",
});
const notes = artifact({ name: "ideas.md", path: "runs/run_1/stage_0/artifacts/ideas.md", type: "file", title: "ideas.md" });
const verdict = artifact({ name: "verdict-1.md", type: "verdict", title: "Verdict 1: pass" });
const video = artifact({
  name: "short.mp4",
  path: "runs/run_1/stage_2/artifacts/short.mp4.md", // a binary is listed by its sidecar
  type: "video",
  title: "short.mp4",
  stage: "stage_2",
  body: "# short.mp4\n",
});

test("a pick chooses among the typed cards, ranked, each with its hook, reason and source", async () => {
  expect(choosable([notes, chase, verdict, hooks]).map((a) => a.title)).toEqual(["Hook first", "The chase"]);
  expect(choosable([notes, verdict])).toEqual([]); // a worker's plain file is not a choice

  const screen = await routed(<ArtifactCards cards={[hooks, chase]} worldId="world_1" />);
  const cards = screen.getByTestId("pick-card");
  await expect.element(screen.getByTestId("pick-cards")).toMatchTextContent(/^Your pick, ranked by the judge/);
  await expect.element(cards.first()).toMatchTextContent(
    /#1.*Hook first.*Wait for it.*Why: Hooks in the first second win\..*From trends\.md, paragraph 3/,
  );
  // The reason and sources are folded away until asked for.
  await expect.element(cards.first().getByRole("link")).not.toBeInTheDocument();
  await cards.first().getByText("Why", { exact: true }).click();
  await expect.element(cards.first().getByRole("link")).toHaveAttribute(
    "href",
    "/worlds/world_1/read?path=runs%2Frun_1%2Fstage_0%2Fnotes%2Ftrends.md",
  );
  // Without a hook the card summarises the body; without a source it says so.
  // The judge's reason for the rank, for any type; an idea's own `why` when it gave none.
  await expect
    .element(cards.nth(1))
    .toMatchTextContent(/#2.*The chase.*A chase in 30 seconds.*Why: A slower open than the hook\..*No source paragraph cited\./);
  await cards.nth(1).getByRole("radio").click();
  await expect.element(screen.getByRole("radio", { name: /The chase/ })).toBeChecked();
  await expect.element(screen.getByRole("radio", { name: /Hook first/ })).not.toBeChecked();
});

test("the artifact under review is the last stage's, shown as a player, an image or rendered markdown", async () => {
  expect(underReview([hooks, chase, verdict, video]).map((a) => a.name)).toEqual(["short.mp4"]);
  expect(underReview([notes, hooks, chase, verdict]).map((a) => a.name)).toEqual(["ideas.md", "idea-hooks.md", "idea-chase.md"]);

  const image = artifact({ name: "thumb.png", path: "runs/run_1/stage_2/artifacts/thumb.png", type: "file", title: "thumb.png" });
  const script = artifact({
    name: "script.md",
    path: "runs/run_1/stage_1/artifacts/script.md",
    type: "document",
    title: "Script",
    body: "# Five hooks\n\nOpen **cold**, then `cut`.\n\n- One\n- Two\n\nRead [the brief](https://example.com/brief).",
  });
  const gone = artifact({ name: "old.mp4", type: "video", title: "old.mp4", fields: { deleted: "2026-10-27T00:00:00+00:00" } });
  const screen = await render(<ArtifactView artifacts={[video, image, script, gone]} worldId="world_1" />);
  const view = screen.getByRole("region", { name: "Under review" });
  await expect.element(view.getByTestId("player")).toHaveAttribute(
    "src",
    "/api/worlds/world_1/files/runs/run_1/stage_2/artifacts/short.mp4",
  );
  await expect.element(view.getByRole("img", { name: "thumb.png" })).toHaveAttribute(
    "src",
    "/api/worlds/world_1/files/runs/run_1/stage_2/artifacts/thumb.png",
  );
  await expect.element(view.getByRole("heading", { level: 3, name: "Five hooks" })).toBeVisible();
  await expect.element(view.getByRole("list")).toMatchTextContent(/One.*Two/);
  await expect.element(view.getByRole("link", { name: "the brief" })).toHaveAttribute("href", "https://example.com/brief");
  await expect.element(view).toMatchTextContent(/old\.mp4 was deleted by retention; its record stays\./);
});

test("markdown renders as elements, never as HTML, and only web links become links", async () => {
  const text = "## Plan\n\n1. First\n2. Second\n\n```yaml\nname: x\n```\n\n<img src=x onerror=alert(1)> and [bad](javascript:alert(1))";
  const screen = await render(<Markdown text={text} />);
  await expect.element(screen.getByRole("heading", { level: 4, name: "Plan" })).toBeVisible();
  await expect.element(screen.getByRole("list")).toMatchTextContent(/First.*Second/);
  await expect.element(screen.getByText("name: x")).toBeVisible();
  await expect.element(screen.getByText(/<img src=x onerror=alert\(1\)> and \[bad\]\(javascript:alert\(1\)\)/)).toBeVisible();
  expect(document.querySelectorAll("img, a").length).toBe(0);
});

test("an image resolves against its document's folder and never leaves the world folder", () => {
  const base = { worldId: "world_1", path: "runs/run_1/stage_2/artifacts/script.md" };
  const files = "/api/worlds/world_1/files/runs/run_1/stage_2";
  expect(imageSrc("frame.png", base)).toBe(`${files}/artifacts/frame.png`);
  expect(imageSrc("./sub/frame.png", base)).toBe(`${files}/artifacts/sub/frame.png`);
  expect(imageSrc("../x/frame.png", base)).toBe(`${files}/x/frame.png`);
  expect(imageSrc("../../../../frame.png", base)).toBe("/api/worlds/world_1/files/frame.png");
  expect(imageSrc("https://example.com/a.png", base)).toBe("https://example.com/a.png");
  expect(imageSrc("https://example.com/a.png")).toBe("https://example.com/a.png");
  for (const refused of ["../../../../../frame.png", "../../../../..", "/etc/passwd", "//evil.com/a.png", "C:\\x.png", "..\\..\\x.png", "http://example.com/a.png", "javascript:alert(1)", "data:image/png;base64,AA", "file:///etc/passwd"]) {
    expect(imageSrc(refused, base), refused).toBeNull();
  }
  expect(imageSrc("frame.png"), "no base, no relative image").toBeNull();
});

test("a fenced block stays whole across blank lines, and a table is a table in a frame that scrolls with its first column fixed", async () => {
  const text = "Ideas\n\n```\nffmpeg -i take.mp4\n\n-crf 18 short.mp4\n```\n\n| Hook | Seconds | Views | Retention | Likes | Shares | Comments | Saves |\n|---|---|---|---|---|---|---|---|\n| Wait for it | 1.0 | 120000 | 64 percent | 5400 | 820 | 311 | 990 |";
  expect(mdBlocks(text)).toHaveLength(3);
  const screen = await render(
    <div style={{ width: 300 }}>
      <Markdown text={text} />
    </div>,
  );
  const pre = screen.container.querySelector("pre")!;
  expect(pre.textContent).toBe("ffmpeg -i take.mp4\n\n-crf 18 short.mp4");
  // Code never wraps mid-token; it scrolls.
  expect(getComputedStyle(pre).whiteSpace).toBe("pre");
  expect(screen.container.textContent).not.toContain("|");
  const frame = screen.container.querySelector(".scroll-x")!;
  expect(frame.scrollWidth).toBeGreaterThan(frame.clientWidth);
  expect(getComputedStyle(screen.container.querySelector("td")!).position).toBe("sticky");
});

test("a heading with its text right under it (no blank line) heads that text, not swallows it", async () => {
  expect(mdBlocks("## Original\nSent out for salt.\n## Payoff\nFishing again!")).toEqual(["## Original", "Sent out for salt.", "## Payoff", "Fishing again!"]);
  const screen = await render(<Markdown text={"## Original\nSent out for salt."} />);
  expect(screen.container.querySelector("h4")?.textContent).toBe("Original");
  expect(screen.container.querySelector("p")?.textContent).toBe("Sent out for salt.");
});
