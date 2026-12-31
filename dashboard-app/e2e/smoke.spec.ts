import { expect, test } from "@playwright/test";

// A floor, not an empire: each test asserts that a whole surface
// renders real seeded data, nothing about pixels.

test("the app boots with its four tabs", async ({ page }) => {
  await page.goto("/app");
  await expect(page.getByRole("button", { name: "Runs" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Traces" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Reports" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Evaluations" })).toBeVisible();
});

for (const method of ["fragment link", "manual entry"]) {
  test(`dashboard pairing via ${method} survives reload`, async ({ page }) => {
    const key = "fake-pairing-key-for-smoke";
    const header = "x-agenticledger-api-key";
    // A remote browser sees a pairing challenge even with no configured master key.
    await page.route("**/api/whoami", (route) =>
      route.request().headers()[header] === key
        ? route.fulfill({ json: { auth: false, source: "pairing-key", dashboard: true,
                                   role: "admin", name: null, team: null } })
        : route.fulfill({ status: 401 }));
    await page.route(/\/api\/runs(?:\?.*)?$/, (route) =>
      route.request().headers()[header] === key
        ? route.continue()
        : route.fulfill({ status: 401 }));

    if (method === "fragment link") {
      await page.goto(`/#key=${key}`);
    } else {
      await page.goto("/app");
      const input = page.getByPlaceholder("paste key…");
      await expect(page.locator(".key-status")).toContainText("needs a key");
      await input.fill("wrong-key");
      await input.press("Enter");
      await expect(page.locator(".key-status")).toContainText("not a valid key");
      expect(await page.evaluate(() => localStorage.getItem("agenticledger.key"))).toBeNull();
      await input.fill(key);
      await page.getByRole("button", { name: "Save", exact: true }).click();
    }
    const run = page.locator(".sidebar .card").filter({ hasText: "Smoke loop" });
    await expect(run).toBeVisible();
    expect(page.url()).not.toContain(key);
    expect(await page.evaluate(() => localStorage.getItem("agenticledger.key"))).toBe(key);
    await page.reload();
    await expect(run).toBeVisible();
    await expect(page.locator(".key-pop")).toHaveCount(0);
  });
}

test("dashboard pairing ignores an unverified key on an open local dashboard", async ({ page }) => {
  await page.goto("/app");
  await page.getByRole("button", { name: "Dashboard access key" }).click();
  await expect(page.locator(".key-status")).toContainText("no key is needed");
  await page.getByPlaceholder("paste key…").fill("not-validated-on-loopback");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.locator(".key-status")).toContainText("no key is needed");
  expect(await page.evaluate(() => localStorage.getItem("agenticledger.key"))).toBeNull();
});

test("Runs lists runs and opens one with its iterations", async ({ page }) => {
  await page.goto("/app");
  const tiles = page.locator(".sidebar .card");
  await expect(tiles.filter({ hasText: "Smoke loop" })).toBeVisible();
  await expect(tiles.filter({ hasText: "old-batch" })).toBeVisible();

  await tiles.filter({ hasText: "Smoke loop" }).click();
  await expect(page.locator(".main h2.page-title")).toContainText("Smoke loop");
  // #76: the raw id stays visible under the custom name.
  await expect(page.locator(".main .session-id")).toContainText("smoke-loop");
  await expect(page.locator(".main table.grid tbody tr")).toHaveCount(3);
  // The flagged iteration shows its flag, and a flag card explains it.
  await expect(page.locator(".main .badge.flagged").first()).toBeVisible();
  await expect(page.locator(".flag-card").first()).toBeVisible();
});

test("a blocked refusal renders amber in the iterations table", async ({ page }) => {
  await page.goto("/app");
  await page.locator(".sidebar .card").filter({ hasText: "old-batch" }).click();
  await expect(page.locator(".main table.grid .badge.blocked")).toContainText("1 blocked");
});

test("Traces lists traces and opens one with call cards", async ({ page }) => {
  await page.goto("/app");
  await page.getByRole("button", { name: "Traces" }).click();
  const cards = page.locator(".sidebar .card");
  await expect(cards.first()).toBeVisible();
  await cards.filter({ hasText: "smoke-loop-s1" }).first().click();
  await expect(page.locator(".call-card").first()).toBeVisible();
  await expect(page.locator(".session-header-title")).toContainText("smoke-loop-s1");
});

test("a provider error after HTTP 200 appears in the run and trace", async ({ page }) => {
  await page.route("**/api/runs/smoke-loop/calls", async (route) => {
    const response = await route.fetch();
    const calls = await response.json();
    calls[0].stream_error = true;
    await route.fulfill({ response, json: calls });
  });
  await page.route("**/session/smoke-loop-s1", async (route) => {
    const response = await route.fetch();
    const calls = await response.json();
    calls[0].error_detail = "budget_warning: limit reached; stream_error: Overloaded";
    await route.fulfill({ response, json: calls });
  });
  await page.goto("/app#/runs/smoke-loop");
  const failed = page.locator(".runstrip .kind-call.error");
  await expect(failed.locator(".badge.error")).toHaveText("failed");
  await failed.locator(".timeline-name").click();
  await expect(page.locator(".call-status.error")).toHaveText("Stream failed");
  await page.locator(".call-status.error").click();
  await expect(page.locator(".call-body")).toContainText("stream_error: Overloaded");
});

test("Compare runs mounts with named A and B columns", async ({ page }) => {
  await page.goto("/app");
  const cmp = page.locator(".sidebar .card .card-cmp");
  await cmp.nth(0).click();
  await cmp.nth(1).click();
  await expect(page.getByRole("heading", { name: /Compare runs/ })).toBeVisible();
  await expect(page.locator("table.rtable th").nth(1)).toContainText("A ·");
  await expect(page.locator("table.rtable th").nth(2)).toContainText("B ·");
  // The anatomy replays both runs side by side, from their recorded calls.
  await expect(page.locator(".anat-lane")).toHaveCount(2);
  await expect(page.locator(".anat-lane .anat-conv").first()).toBeVisible();
  await expect(page.locator(".anat-pos")).toContainText("call 1 of");
  await page.getByRole("button", { name: "step ›" }).click();
  await expect(page.locator(".anat-pos")).toContainText("call 2 of");
  // Every lane steps through its own calls, forwards and back together.
  const counters = page.locator(".anat-lane .anat-counters");
  await expect(counters.nth(0)).toContainText("call 2 /");
  await expect(counters.nth(1)).toContainText("call 2 /");
  await page.getByRole("button", { name: "‹ step" }).click();
  await expect(counters.nth(0)).toContainText("call 1 /");
  await expect(counters.nth(1)).toContainText("call 1 /");
});

test("a run's overview replays its anatomy", async ({ page }) => {
  await page.goto("/app");
  await page.locator(".sidebar .card").filter({ hasText: "Smoke loop" }).click();
  // The run strip is the hero; the anatomy stage is its play mode.
  await expect(page.locator(".runstrip .timeline-row").first()).toHaveClass(/kind-root/);
  await page.getByRole("button", { name: /Play anatomy/ }).click();
  const lane = page.locator(".anat-lane");
  await expect(lane).toHaveCount(1);
  await expect(lane.locator(".anat-shape")).toContainText("3 conversations");
  await expect(lane.locator(".anat-caption .clause.did")).toContainText("calls Bash");
});

test("Reports renders its tiles", async ({ page }) => {
  await page.goto("/app");
  await page.getByRole("button", { name: "Reports" }).click();
  await expect(page.locator(".stats-row .stat").first()).toBeVisible();
});

// Regression coverage for the facelift: same real proxy, isolated ledger.
test("brand, deep links and Back work without a request storm", async ({ page, request }) => {
  let detailRequests = 0;
  const errors: string[] = [];
  page.on("request", (r) => { if (r.url().includes("/api/runs/smoke-loop")) detailRequests++; });
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto("/app#/runs/smoke-loop");
  await expect.poll(() => page.locator(".brand img").evaluate((i: HTMLImageElement) => i.naturalWidth)).toBeGreaterThan(0);
  // Every icon the page offers must download: the SVG, the PNG Safari
  // uses instead of it, and the phone's home-screen icon.
  const icons = await page.locator('link[rel="icon"], link[rel="apple-touch-icon"]')
    .evaluateAll((links) => links.map((l) => (l as HTMLLinkElement).getAttribute("href")));
  expect(icons.length).toBeGreaterThanOrEqual(3);
  for (const href of icons) expect((await request.get(href!)).ok()).toBeTruthy();
  await expect(page.getByRole("region", { name: "Recorded run timeline" })).toContainText("Stuck loop suspected");
  await page.getByRole("button", { name: /^Iteration 1:/ }).click();
  await expect(page).toHaveURL(/#\/traces\/smoke-loop-s1$/);
  await page.goBack();
  await expect(page.locator(".run-title")).toContainText("Smoke loop");
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Runs", exact: true }).click();
  await expect(page).toHaveURL(/#\/runs\/smoke-loop$/);
  // Observe a quiet window after route transitions: the previous release
  // fixed a render/fetch feedback loop that exhausted browser resources.
  const settled = detailRequests;
  await page.waitForTimeout(500);
  expect(detailRequests - settled).toBeLessThanOrEqual(4);
  expect(errors).toEqual([]);
});

test("session overview, all inspector tabs, Flow and Trace retain captured data", async ({ page }) => {
  await page.goto("/app#/traces/smoke-loop-s3");
  await expect(page.locator(".session-metrics")).toContainText("$0.0036");
  await expect(page.locator(".cost-bar")).toHaveCount(3);
  await page.locator(".call-row").first().click();
  const inspector = page.locator(".call-body").first();
  await inspector.getByRole("tab", { name: "Tools", exact: true }).click();
  await expect(inspector.locator("pre").first()).toContainText("Bash");
  await inspector.getByRole("tab", { name: "Prompt", exact: true }).click();
  await expect(inspector).toContainText("You are the smoke-test worker.");
  await inspector.getByRole("tab", { name: "Raw", exact: true }).click();
  await expect(inspector).toContainText('"session_id": "smoke-loop-s3"');
  await inspector.getByRole("tab", { name: "Response", exact: true }).click();
  await expect(inspector).toContainText("No text: the model answered with tool calls.");
  await page.getByRole("tab", { name: "Flow", exact: true }).click();
  await expect(page.locator(".svg-scroll svg")).toBeVisible();
  await page.getByRole("tab", { name: "Calls", exact: true }).click();
  await expect(page.locator(".call-card")).toHaveCount(3);
  await page.getByRole("button", { name: /Compare models/ }).click();
  await expect(page.locator(".whatif")).toBeVisible();
});

test("the Timeline joins proxied calls and hook events into one tree", async ({ page }) => {
  await page.goto("/app#/traces/smoke-loop-s3");
  await page.getByRole("tab", { name: /^Timeline/ }).click();
  const rows = page.locator(".timeline-row");
  // the trace's own root row, one turn, three calls, one tool run, one
  // denied tool, one sub-agent
  await expect(rows).toHaveCount(8);
  await expect(page.locator(".timeline-summary")).toContainText("3 model calls, 2 tool runs, 1 sub-agent, 1 turn");
  // the trace anchors the tree and carries its totals; the turn nests
  // under it, and the hook's Bash run hangs off the call that issued
  // tu-5, by id
  await expect(rows.first()).toHaveClass(/kind-root/);
  await expect(rows.first()).toContainText("tok");
  await expect(rows.nth(1)).toHaveClass(/kind-turn/);
  const bash = rows.filter({ hasText: "Bash" }).filter({ has: page.locator(".g-tool") }).first();
  await expect(bash).not.toHaveClass(/by-time/);
  await bash.locator(".timeline-name").click();
  await expect(page.locator(".timeline-body")).toContainText("from hooks");
  await expect(page.locator(".activity-pre").first()).toContainText("date");
  // the denied run shows as denied; the sub-agent folds
  await expect(rows.filter({ hasText: "denied" })).toHaveCount(1);
  await expect(rows.filter({ has: page.locator(".g-agent") })).toHaveCount(1);
  // "Open this call" leaves the Timeline for the call's full record,
  // expanded, without needing a page load.
  await rows.filter({ hasText: "claude" }).first().locator(".timeline-name").click();
  await page.getByRole("link", { name: "Open this call" }).click();
  await expect(page).toHaveURL(/#\/traces\/smoke-loop-s3\/calls\//);
  await expect(page.getByRole("tab", { name: "Overview" })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("tab", { name: /^Timeline/ }).click();
  await page.locator(".timeline-row.kind-turn .timeline-caret").click();
  await expect(rows).toHaveCount(2);                  // the root and the folded turn
  await page.locator(".timeline-row.kind-root .timeline-caret").click();
  await expect(rows).toHaveCount(1);                  // the root folds the whole trace
  // a trace the proxy never saw a call for still lists, and opens on its Timeline
  await page.goto("/app#/traces");
  const card = page.locator(".sidebar .card").filter({ hasText: "gateway-only-s1" });
  await expect(card).toContainText("3 events");
  await card.click();
  await expect(page.getByRole("tab", { name: /^Timeline/ })).toHaveAttribute("aria-selected", "true");
  await expect(page.locator(".timeline-row")).toHaveCount(2);   // the root and its one tool run
  // a trace with calls and no hooks still has a Timeline, of its calls
  await page.goto("/app#/traces/smoke-loop-s1");
  await expect(page.getByRole("tab", { name: "Calls", exact: true })).toBeVisible();
  await expect(page.getByRole("tab", { name: /^Timeline \(2\)/ })).toBeVisible();
});

test("calls through the tool gateway show in the timeline and in search", async ({ page }) => {
  // A session known only from its tool calls opens on its Timeline.
  await page.goto("/app#/traces/tool-gateway-s1");
  await expect(page.getByRole("tab", { name: /^Timeline \(2\)/ })).toHaveAttribute("aria-selected", "true");
  const rows = page.locator(".timeline-row");
  await expect(rows).toHaveCount(3);                  // the root, the draft and the refused send
  await expect(page.locator(".timeline-summary")).toContainText("from the tool gateway");
  const refused = rows.filter({ hasText: "mail/send" });
  await expect(refused.locator(".badge.blocked")).toHaveText("denied");
  await refused.locator(".timeline-name").click();
  const body = page.locator(".timeline-body");
  await expect(body).toContainText("Through the tool gateway · agent drafter · server mail · denied");
  await expect(body).toContainText("Refused. This agent has no grant for it.");
  await expect(body.locator(".activity-pre")).toContainText("Quarterly numbers");
  await rows.filter({ hasText: "mail/draft" }).locator(".timeline-name").click();
  await expect(page.locator(".timeline-body")).toContainText("Draft saved as d-17");
  await expect(page.locator(".timeline-body")).toContainText("delivered · kept session 5e55a1c0ffee");
  // The palette finds what an agent sent, and jumps to its trace.
  await page.goto("/app");
  await expect(page.locator(".sidebar .card").first()).toBeVisible();
  await page.keyboard.press("ControlOrMeta+k");
  await page.getByRole("textbox", { name: "Search the ledger" }).fill("Quarterly numbers");
  const hit = page.locator(".palette-item").filter({ hasText: "mail/send · drafter" });
  await expect(page.locator(".palette-group").filter({ hasText: "Through the tool gateway" })).toBeVisible();
  await expect(hit.locator(".badge.blocked")).toHaveText("denied");
  await hit.click();
  await expect(page).toHaveURL(/#\/traces\/tool-gateway-s1$/);
});

test("the command palette searches the whole ledger and jumps", async ({ page }) => {
  await page.goto("/app");
  // page.goto can finish before React installs the global key handler.
  await expect(page.locator(".sidebar .card").first()).toBeVisible();
  await page.keyboard.press("ControlOrMeta+k");
  const input = page.getByRole("textbox", { name: "Search the ledger" });
  await expect(input).toBeFocused();
  await input.fill("smoke-loop-s1");
  await expect(page.locator(".palette-item").filter({ hasText: "smoke-loop-s1" }).first()).toBeVisible();
  await input.press("Enter");
  await expect(page).toHaveURL(/#\/traces\/smoke-loop-s1$/);
  // Esc closes it without leaving a trace of state behind.
  await page.keyboard.press("ControlOrMeta+k");
  await expect(input).toHaveValue("");
  await page.keyboard.press("Escape");
  await expect(page.locator(".palette")).toHaveCount(0);
});

test("the palette finds archived metadata without downloading 6,001 rows", async ({ page }) => {
  await page.goto("/app");
  await expect(page.locator(".sidebar .card").first()).toBeVisible();
  const ids = Array.from({ length: 6001 }, (_, i) => i === 6000 ? "archived" : String(i));
  const filtered: string[] = [];
  for (const kind of ["runs", "sessions"]) {
    await page.route(`**/api/${kind}?*`, async (route) => {
      const params = new URL(route.request().url()).searchParams;
      const limit = Number(params.get("limit"));
      const text = params.get("q") ?? "";
      expect(limit).toBe(text ? 6 : 4);
      expect(params.has("offset") || params.has("cursor")).toBe(false);
      if (text) {
        expect(params.get("palette")).toBe("1");
        filtered.push(kind);
      }
      const found = ids.filter((id) => id.includes(text));
      const rows = found.slice(0, limit).map((id) => kind === "runs"
        ? { run_id: `run-${id}`, call_count: 1 }
        : { session_id: `trace-${id}`, agent_name: `agent-${id}` });
      await route.fulfill({ json: rows, headers: {
        "X-Total-Count": String(found.length),
        "X-Palette-Agents": JSON.stringify([{ name: "agent-archived", traces: 99 }]),
      } });
    });
  }
  await page.keyboard.press("ControlOrMeta+k");
  await page.getByRole("textbox", { name: "Search the ledger" }).fill("archived");
  for (const name of ["run-archived", "trace-archived", "agent-archived"]) {
    await expect(page.locator(".palette-text", { hasText: name })).toBeVisible();
  }
  await expect(page.locator(".palette-meta", { hasText: "99 traces" })).toBeVisible();
  expect(filtered.sort()).toEqual(["runs", "sessions"]);
});

function historyRow(kind: string, index: number, project: string | null = null) {
  const time = new Date(Date.UTC(2026, 0, 1) + index * 1000).toISOString();
  return {
    [kind === "runs" ? "run_id" : "session_id"]: `item-${index}`,
    status: "ended", call_count: 1, started_at: time, last_call_at: time,
    total_cost_usd: 0, project, pinned: false,
  };
}

for (const kind of ["runs", "sessions"]) {
  test(`${kind} page past 500 and keep their place when new records arrive`, async ({ page }) => {
    let total = 6001;
    let heads = 0;
    const cursors: string[] = [];
    const token = (id: number) => `next:${id}?a=1&b=+`;
    let notify: (() => void) | undefined;
    await page.routeWebSocket(/\/ws(?:\?.*)?$/, (ws) => {
      notify = () => ws.send(JSON.stringify({ type: "call", run_id: "other", session_id: "other" }));
    });
    await page.route("**/api/projects", (route) => route.fulfill({ json: { projects: ["Archive"] } }));
    await page.route(`**/api/${kind}?*`, async (route) => {
      const params = new URL(route.request().url()).searchParams;
      expect(params.get("limit")).toBe("50");
      expect(params.has("offset")).toBe(false);
      const cursor = params.get("cursor");
      if (params.has("project")) {
        expect(params.get("project")).toBe("Archive");
        expect(cursor).toBeNull();
        return route.fulfill({ json: [historyRow(kind, 1, "Archive")], headers: { "X-Total-Count": "1" } });
      }
      if (cursor) cursors.push(cursor);
      else heads++;
      const start = cursor ? Number(cursor.match(/:(\d+)/)![1]) : total;
      const rows = Array.from({ length: 50 }, (_, i) => historyRow(kind, start - i));
      await route.fulfill({ json: rows, headers: {
        "X-Total-Count": String(total), "X-Next-Cursor": token(start - rows.length), "X-Next-Offset": "50",
      } });
    });
    await page.goto(kind === "runs" ? "/app#/runs" : "/app#/traces");
    const cards = page.locator(".sidebar .card-title");
    await expect(cards).toHaveCount(50);
    for (let i = 1; i <= 10; i++) {
      await page.locator(".load-older").click();
      await expect(cards).toHaveCount((i + 1) * 50);
    }
    await expect.poll(() => !!notify).toBe(true);
    const before = heads;
    total++;
    for (let i = 0; i < 30; i++) notify!();
    await expect(cards).toHaveCount(551);
    await page.locator(".load-older").click();
    await expect(cards).toHaveCount(601);
    expect(heads).toBe(before + 1);
    expect(cursors).toEqual(Array.from({ length: 11 }, (_, i) => token(6001 - (i + 1) * 50)));
    expect(await cards.allTextContents()).toEqual(Array.from({ length: 601 }, (_, i) => `item-${total - i}`));
    await page.locator(".project-filter").selectOption("Archive");
    await expect(cards).toHaveText(["item-1"]);
    await expect(page.locator(".load-older")).toHaveCount(0);
  });
}

test("phone navigation crosses a page boundary with offset-only history", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/runs?*", (route) => {
    const offset = new URL(route.request().url()).searchParams.get("offset");
    const first = { ...historyRow("runs", 2), run_id: "smoke-loop" };
    const second = { ...historyRow("runs", 1), run_id: "old-batch" };
    return route.fulfill({ json: offset === "1" ? [first, second] : [first],
      headers: { "X-Total-Count": "2", "X-Next-Offset": "1" } });
  });
  await page.goto("/app#/runs/smoke-loop");
  await page.locator(".mobile-step").last().click();
  await expect(page).toHaveURL(/#\/runs\/old-batch$/);
  await expect(page.locator(".mobile-pos")).toHaveText("2 / 2");
  await expect(page.locator(".mobile-step").last()).toBeDisabled();
});

test("the palette applies changing field filters to call text before jumping", async ({ page, request }) => {
  await page.goto("/app#/traces");
  await page.getByRole("textbox", { name: "Search captured calls" }).fill("old-batch");
  await expect(page.locator(".main .section-title")).toContainText("search results");
  await page.keyboard.press("ControlOrMeta+k");
  const input = page.getByRole("textbox", { name: "Search the ledger" });
  const query = "model:sonnet agent:claude run:smoke step";
  const matches = page.getByRole("dialog", { name: "Search the ledger" }).getByRole("option");
  await input.fill(`${query} trace:loop-s3`);
  await expect(matches).toHaveCount(3);
  await input.fill(`${query} trace:loop-s1`);
  await expect(matches).toHaveCount(2);
  await expect(matches.first()).toContainText("smoke-loop step 1");
  await input.fill(`${query} trace:loop-s1 project:missing`);
  await expect(page.locator(".palette-empty")).toHaveText("No matches.");
  await input.fill(`${query} session:loop-s2`);
  await expect(matches).toHaveCount(2);
  const calls = await (await request.get("/session/smoke-loop-s2")).json();
  await input.press("Enter");
  await expect(page).toHaveURL(new RegExp(`#/traces/smoke-loop-s2/calls/${calls[1].action_id}$`));
  await expect(page.locator(".call-card.focused .call-row")).toHaveAttribute("aria-expanded", "true");
});

test("the run timeline distinguishes unpriced calls, subtotals, and real zeroes", async ({ page }) => {
  await page.route("**/api/runs/smoke-loop/calls", async (route) => {
    const response = await route.fetch();
    const calls = await response.json();
    calls[0].cost_usd = null;
    calls[2].cost_usd = 0;
    await route.fulfill({ response, json: calls });
  });
  await page.goto("/app#/runs/smoke-loop");
  const strip = page.locator(".runstrip");
  await expect(strip.locator(".timeline-summary")).toContainText("$0.0060 known · 1 unpriced call excluded");
  await expect(strip.locator(".kind-root")).toContainText("$0.0060 + 1 unpriced");
  await expect(strip.locator(".kind-turn").first()).toContainText("$0.0012 + 1 unpriced");
  await expect(strip.locator(".kind-call").first()).toContainText("Unknown cost");
  await expect(strip.locator(".kind-call").nth(2)).toContainText("$0.0000");
});

test("an estimate and an unpriced call are labelled without breaking the layout", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route("**/api/runs/smoke-loop/calls", async (route) => {
    const response = await route.fetch();
    const calls = await response.json();
    calls[0].cost_usd = null;
    calls[1].cost_usd = null;
    calls[1].budget_estimate_usd = 0.001;
    await route.fulfill({ response, json: calls });
  });
  await page.goto("/app#/runs/smoke-loop");
  const strip = page.locator(".runstrip");
  await expect(strip.locator(".timeline-summary")).toContainText("1 unpriced call excluded · includes estimate");
  const root = strip.locator(".kind-root");
  await expect(root).toContainText("(includes estimate) + 1 unpriced");
  await expect(strip.locator(".kind-call").nth(1)).toContainText("(estimate)");
  // The longer total sits on its own line: the run name keeps its room and
  // nothing spills over the timeline lane.
  const label = (await root.locator(".timeline-label").boundingBox())!;
  const name = (await root.locator(".timeline-text").boundingBox())!;
  const stat = (await root.locator(".timeline-stat").boundingBox())!;
  expect(name.width).toBeGreaterThan(60);
  expect(await root.locator(".timeline-text").evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  if (process.env.SMOKE_SHOTS) await page.screenshot({ path: `${process.env.SMOKE_SHOTS}/run-mixed.png` });
  expect(stat.x + stat.width).toBeLessThanOrEqual(label.x + label.width + 1);
  // And it is shown whole, not cut off.
  expect(await root.locator(".timeline-stat").evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
});

test("spend notes on the run overview and the trace cards stay readable", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  // Run overview: the two notes under Spend are one line with a separator.
  await page.route("**/api/runs?*", (route) => route.fulfill({ json: [
    { ...historyRow("runs", 2), call_count: 3, unpriced_calls: 2, total_cost_usd: 0.007, estimated_cost_usd: 0.001 },
  ] }));
  await page.goto("/app#/runs");
  await expect(page.locator(".ls-metric").first().locator("small")).toHaveText("2 unpriced calls · includes estimate");
  if (process.env.SMOKE_SHOTS) await page.screenshot({ path: `${process.env.SMOKE_SHOTS}/runs-overview.png` });

  // Traces sidebar: a cost with a note takes its own line, and one call is "1 call".
  await page.route("**/api/sessions?*", (route) => route.fulfill({ json: [
    { ...historyRow("sessions", 2), call_count: 3, unpriced_calls: 1, total_cost_usd: 0.007, estimated_cost_usd: 0.001 },
    { ...historyRow("sessions", 1), total_cost_usd: 0.002 },
  ] }));
  await page.goto("/app#/traces");
  const cards = page.locator(".sidebar .card-meta-row");
  await expect(cards.nth(0).locator(".card-cost")).toHaveText("$0.0070 (includes estimate) + 1 unpriced");
  await expect(cards.nth(1)).toContainText("1 call");
  await expect(cards.nth(1)).not.toContainText("1 calls");
  if (process.env.SMOKE_SHOTS) await page.screenshot({ path: `${process.env.SMOKE_SHOTS}/traces-cards.png` });
  const age = (await cards.nth(0).locator(".dim").first().boundingBox())!;
  const cost = (await cards.nth(0).locator(".card-cost").boundingBox())!;
  expect(cost.y).toBeGreaterThanOrEqual(age.y + age.height - 1);
});

test("pairing on a ledger that listens on this machine only says how to open it", async ({ page }) => {
  await page.goto("/app");
  await page.getByRole("button", { name: "Dashboard access key" }).click();
  await page.getByRole("button", { name: "Pair a device" }).click();
  const note = page.locator(".key-status.warn");
  await expect(note).toContainText("listening on this machine only");
  await expect(note).not.toContainText("`");
  await expect(page.locator(".pair-box")).toHaveCount(0);
  await note.getByRole("link", { name: "Settings" }).click();
  await expect(page).toHaveURL(/#\/settings\/config/);
  const row = page.locator("tr", { hasText: "listening on" });
  await expect(row).toContainText("127.0.0.1 (this machine only)");
  await row.getByRole("button", { name: "Change listening on" }).click();
  await expect(row.getByLabel("New value for listening on").locator("option")).toHaveText(
    ["pick a value", "127.0.0.1", "0.0.0.0"]);
});

test("a run with no prices has no dollar total on the timeline", async ({ page }) => {
  await page.route("**/api/runs/smoke-loop/calls", async (route) => {
    const response = await route.fetch();
    const calls = await response.json();
    for (const call of calls) call.cost_usd = null;
    await route.fulfill({ response, json: calls });
  });
  await page.goto("/app#/runs/smoke-loop");
  const strip = page.locator(".runstrip");
  await expect(strip.locator(".timeline-summary")).toContainText("Unknown cost · 7 unpriced calls");
  await expect(strip.locator(".kind-root")).toContainText("Unknown cost");
  await expect(strip.locator(".kind-turn").first()).toContainText("Unknown cost");
  await expect(strip).not.toContainText("$");
});

test("a local refusal without a stored price contributes zero, not an unknown charge", async ({ page }) => {
  await page.route("**/api/runs/old-batch/calls", async (route) => {
    const response = await route.fetch();
    const calls = await response.json();
    calls[0].cost_usd = null;
    calls[2].cost_usd = null; // Historical blocked rows have no usage or price.
    await route.fulfill({ response, json: calls });
  });
  await page.goto("/app#/runs/old-batch");
  const strip = page.locator(".runstrip");
  await expect(strip.locator(".timeline-summary")).toContainText("$0.0012 known · 1 unpriced call excluded");
  await expect(strip.locator(".kind-call.blocked")).toContainText("$0.0000");
  await expect(strip.locator(".kind-call").first()).toContainText("Unknown cost");
});

test("unknown prices remain explicit in the new metrics and chart", async ({ page }) => {
  await page.route("**/session/smoke-loop-s1", async (route) => {
    const response = await route.fetch();
    const calls = await response.json();
    calls[0].cost_usd = null;
    await route.fulfill({ response, json: calls });
  });
  await page.goto("/app#/traces/smoke-loop-s1");
  await expect(page.locator(".session-metrics")).toContainText("1 unpriced call excluded");
  await expect(page.locator(".session-metrics")).toContainText("$0.0012");
  await expect(page.locator(".cost-bar.unpriced")).toHaveAttribute("aria-label", /Unknown cost/);
  await expect(page.locator(".call-cost").filter({ hasText: "Unknown" })).toBeVisible();
});

test("unpriced run and trace groups stay distinct from recorded zero", async ({ page }) => {
  for (const kind of ["runs", "sessions"]) {
    await page.route(`**/api/${kind}?*`, (route) => route.fulfill({ json: [
      { ...historyRow(kind, 3), unpriced_calls: 1 },
      { ...historyRow(kind, 2), unpriced_calls: 0 },
      { ...historyRow(kind, 1), call_count: 2, unpriced_calls: 1, total_cost_usd: 0.000001 },
    ] }));
    await page.goto(kind === "runs" ? "/app#/runs" : "/app#/traces");
    await expect(page.locator(".sidebar .card-cost")).toHaveText([
      "Unknown cost", "$0.0000", "<$0.0001 + 1 unpriced",
    ]);
  }
});

test("a wholly unpriced trace has no invented spend or price axis", async ({ page }) => {
  await page.route("**/session/smoke-loop-s1", async (route) => {
    const response = await route.fetch();
    const calls = await response.json();
    for (const call of calls) call.cost_usd = null;
    await route.fulfill({ response, json: calls });
  });
  await page.goto("/app#/traces/smoke-loop-s1");
  await expect(page.locator(".session-metrics")).toContainText("Unknown cost");
  await expect(page.locator(".session-metrics")).not.toContainText("$");
  await expect(page.locator(".cost-axis")).not.toContainText("$");
  await page.getByRole("tab", { name: "Flow", exact: true }).click();
  await expect(page.locator(".svg-scroll svg")).toContainText("Unknown cost");
});

test("run and trace pricing open on demand and keep historical rates distinct", async ({ page }) => {
  let calls = 0;
  await page.route("**/explain/*", async (route) => {
    const response = await route.fetch();
    const row = await response.json();
    calls++;
    row.cost_usd = 0.0012;
    row.pricing_evidence = calls === 1 ? {
      source: "user_pack", model_id: row.model_id, pattern: "smoke-price", convention: "anthropic",
      usage: { input: 100, output: 30, cache_read: 100, cache_write: 90, cache_write_1h: 10, reasoning: 5 },
      rates: { input: 3, output: 15, cache_read: 0.3, cache_write: 4.5, cache_write_1h: 6 },
    } : null;
    await route.fulfill({ response, json: row });
  });
  await page.goto("/app#/runs/smoke-loop");
  const price = page.locator(".runstrip .price-link").first();
  await expect(price).toBeVisible();
  expect(calls).toBe(0);
  await price.click();
  const evidence = page.getByRole("region", { name: "Recorded usage and pricing" });
  await expect(evidence).toContainText("smoke-price");
  await expect(evidence).toContainText("user pack");
  await expect(evidence).toContainText("Output includes 5 reasoning tokens");
  await expect(evidence.getByRole("row", { name: /Standard writes/ }).locator("td"))
    .toHaveText(["Standard writes", "80", "4.5"]);
  await expect(evidence).toContainText("$0.0012");
  await page.goto("/app#/traces/smoke-loop-s1");
  await page.locator(".call-row").first().click();
  await page.getByRole("tab", { name: "Pricing", exact: true }).click();
  await expect(evidence).toContainText("no rate snapshot");
  await expect(evidence).not.toContainText("smoke-price");
  expect(calls).toBe(2);
});

test("reports mark unpriced days and withhold incomplete spend shares", async ({ page }) => {
  const unknown = { call_count: 1, error_calls: 0, blocked_calls: 0, cost_usd: 0, unpriced_calls: 1 };
  const zero = { ...unknown, unpriced_calls: 0 };
  await page.route("**/api/reports?*", (route) => route.fulfill({ json: {
    days: 30, totals: { ...unknown, total_cost_usd: 0, call_count: 2, cache_read_tokens: 1, cache_savings_usd: null },
    daily: [{ ...unknown, day: "2026-01-01" }, { ...zero, day: "2026-01-02" }],
    models: [{ ...unknown, model_id: "unpriced" }, { ...zero, model_id: "local" }],
    teams: [], agents: [], projects: [],
  } }));
  await page.goto("/app#/reports");
  await expect(page.locator(".stats-row .stat").first()).toContainText("1 unpriced");
  await expect(page.locator(".stats-row .stat").last()).toContainText("Unknown");
  await expect(page.locator(".ribbon .bar.unpriced")).toHaveCount(1);
  await expect(page.locator(".model-row").first()).toContainText("Unknown cost");
  await expect(page.locator(".model-row").last()).toContainText("$0.0000");
  await expect(page.locator(".model-row").last()).toContainText("unavailable");
});

test("recorded replay checks compare quality, tools and cost without a new replay", async ({ page }) => {
  const job = {
    job_id: "eval-job", scope: "session", ref_id: "smoke-loop-s1", model: "candidate",
    replay_session_id: "replay-eval", status: "done", done: 2, total: 2,
    report: { replayed: 2, matched: 1, original_cost_usd: 0.20, replay_cost_usd: 0.10,
      original_unpriced_calls: 0, replay_unpriced_calls: 0, skipped: 0, failed: 0, cancelled: 0 },
    steps: ["a", "b"].map((id) => ({
      original_action_id: id, replay_action_id: `new-${id}`, original_model: "baseline", status: "ok",
      original_content: '{"done":true}', replay_content: '{"done":true}',
      score: { answered: true, match: id === "a", orig_tools: id === "a" ? [] : ["Lookup"], replay_tools: [],
        tool_verdict: id === "a" ? "same" : "orig-only", text_similarity: 1, tool_sequence_match: id === "a",
        tool_arguments_match: null },
    })),
  };
  let requests = 0;
  let replayCalls = 0;
  await page.route("**/api/replay/jobs?*", (route) => route.fulfill({
    json: { jobs: new URL(route.request().url()).searchParams.get("scope") === "session" ? [{ ...job, job_id: "earlier", model: "previous" }, job] : [] },
  }));
  await page.route("**/api/replay/jobs/earlier", (route) => route.fulfill({ json: { ...job, model: "previous", job_id: "earlier" } }));
  await page.route("**/api/replay/jobs/eval-job", (route) => route.fulfill({ json: job }));
  await page.route("**/api/replay/targets", (route) => route.fulfill({ json: { targets: [] } }));
  await page.route("**/api/replay/batch", (route) => { replayCalls++; return route.abort(); });
  await page.route("**/api/replay/jobs/eval-job/evaluate", (route) => {
    requests++;
    expect(route.request().method()).toBe("POST");
    const checks = route.request().postDataJSON().checks;
    expect(checks[0]).toEqual({ action_id: "a", contains: "done", expected_json: { done: true }, expected_tools: [] });
    const full = checks.length === 2;
    if (full) expect(checks[1]).toEqual({ ...checks[0], action_id: "b" });
    return route.fulfill({ json: {
      evaluated: checks.length, total: 2, original_passed: 1, replay_passed: checks.length,
      original_quality: full ? 5 / 6 : 1, replay_quality: 1, tools_evaluated: checks.length,
      original_tools_correct: 1, replay_tools_correct: checks.length, original_cost_usd: full ? 0.2 : null,
      replay_cost_usd: full ? 0.1 : null, savings_usd: full ? 0.1 : null,
      recommendation: full ? "trial" : "insufficient", reason: full ? "All steps passed." : "Check the remaining step.",
      steps: job.steps.slice(0, checks.length).map((s) => ({
        action_id: s.original_action_id, original_passed: s.score.match, replay_passed: true,
        checks: ["contains", "json", "tools"].map((kind) => ({ kind, original: kind !== "tools" || s.score.match, replay: true })),
      })),
    } });
  });
  await page.goto("/app#/traces/smoke-loop-s1");
  await page.getByRole("button", { name: /Compare models/ }).click();
  await expect(page.locator(".compare-step.changed .replay-stats").filter({ hasText: "Tool order" })).toContainText("Tool order differs");
  await page.getByText("Advanced evaluation criteria").click();
  const submit = page.getByRole("button", { name: "Evaluate checks" });
  await expect(submit).toBeDisabled();
  await page.getByLabel("Required text").fill("done");
  await page.getByLabel("Expected tools").selectOption("none");
  await page.getByLabel("Required JSON fields").fill("[]");
  await submit.click();
  await expect(page.locator(".eval-panel [role=alert]")).toContainText("nonempty JSON object");
  expect(requests).toBe(0);
  await page.getByLabel("Required JSON fields").fill('{"done":true}');
  await submit.click();
  const results = page.getByRole("region", { name: "Replay evaluation results" });
  await expect(results).toContainText("Insufficient evidence");
  await expect(results).toContainText("Unknown cost");
  await page.getByRole("button", { name: "Apply to unchecked steps" }).click();
  await expect(results).toHaveCount(0);
  await submit.click();
  await expect(results).toContainText("Trial the replay model");
  await expect(results).toContainText("Replay costs $0.1000 less");
  await expect(results.getByRole("row", { name: /Quality/ }).locator("td")).toHaveText(["83.3%", "100%"]);
  await expect(results.getByRole("row", { name: /Tool selection accuracy/ }).locator("td")).toHaveText(["1 / 2", "2 / 2"]);
  await results.getByText("Step results").click();
  await expect(results.getByText(/Tools failed/)).toBeVisible();
  await page.getByLabel("Expected tools").selectOption("names");
  await expect(results).toHaveCount(0);
  await page.getByLabel("Saved replay").selectOption("earlier");
  await expect(page.locator(".report-card")).toContainText("on previous");
  await page.getByText("Advanced evaluation criteria").click();
  await expect(page.getByLabel("Required text")).toHaveValue("");
  await expect(submit).toBeDisabled();
  expect(requests).toBe(2);
  expect(replayCalls).toBe(0);
});

test("ceiling validation, saving, blocking and allowing update the real ledger", async ({ page, request }) => {
  await page.goto("/app#/runs/old-batch");
  try {
    await page.getByRole("button", { name: "Set ceiling", exact: true }).click();
    await page.getByLabel("Run ceiling in US dollars").fill("-1");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.locator(".ceiling-error")).toContainText("above zero");
    await page.getByLabel("Run ceiling in US dollars").fill("20");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.locator(".metric").filter({ hasText: "Run ceiling" })).toContainText("$20.00");
    expect((await (await request.get("/api/runs/old-batch")).json()).budget_usd).toBe(20);
    await page.getByRole("button", { name: "⊘ block future calls", exact: true }).click();
    await page.getByRole("button", { name: "block future calls under this id", exact: true }).click();
    await expect(page.locator(".run-title .badge")).toHaveText("Calls blocked");
    await expect(page.locator(".sidebar .card.selected .badge.stopped")).toHaveText("Calls blocked");
    expect((await (await request.get("/api/runs/old-batch")).json()).status).toBe("stopped");
    await page.getByRole("button", { name: "allow calls again", exact: true }).click();
    await expect(page.locator(".run-title .badge")).toHaveText("Ended");
    await page.getByRole("button", { name: "Remove", exact: true }).click();
    await expect(page.locator(".metric").filter({ hasText: "Run ceiling" })).toContainText("none set");
  } finally {
    await request.delete("/api/runs/old-batch/stop");
    await request.put("/api/labels/run/old-batch", { data: { budget_usd: 0 } });
  }
});

test("renaming, pinning and filtering preserve raw run identity", async ({ page, request }) => {
  await page.goto("/app");
  const card = page.locator(".sidebar .card").filter({ hasText: "Smoke loop" });
  try {
    await card.locator(".card-edit").click();
    await card.getByPlaceholder("name this run…").fill("Facelift verification");
    await card.getByPlaceholder("project (optional)").fill("dashboard-check");
    await card.getByRole("button", { name: "Save", exact: true }).click();
    const renamed = page.locator(".sidebar .card").filter({ hasText: "Facelift verification" });
    await expect(renamed.locator(".card-id")).toHaveText("smoke-loop");
    await renamed.locator(".card-pin").click();
    await expect(renamed.locator(".card-pin")).toHaveClass(/on/);
    await page.locator(".project-filter").selectOption("dashboard-check");
    await expect(page.locator(".sidebar .card")).toHaveCount(1);
    await renamed.click();
    await expect(page.locator(".run-meta .session-id")).toContainText("smoke-loop");
  } finally {
    await request.put("/api/labels/run/smoke-loop", { data: { name: "Smoke loop", project: "", pinned: false } });
  }
});

test("an icon and a color mark a run on its card, its title and its breadcrumb", async ({ page, request }) => {
  await page.goto("/app");
  const card = page.locator(".sidebar .card").filter({ hasText: "Smoke loop" });
  try {
    await card.locator(".card-edit").click();
    await card.getByRole("button", { name: "Add icon", exact: true }).click();
    const picker = card.getByRole("dialog", { name: "Icon and color" });
    await picker.getByRole("radio", { name: "green", exact: true }).click();
    await expect(picker.getByRole("radio", { name: "green", exact: true })).toBeChecked();
    await picker.getByRole("button", { name: "flask", exact: true }).click();
    await expect(picker.getByRole("button", { name: "flask", exact: true })).toHaveAttribute("aria-pressed", "true");
    await picker.getByRole("button", { name: "Done", exact: true }).click();
    await expect(picker).toHaveCount(0);
    await card.getByRole("button", { name: "Save", exact: true }).click();
    // The mark is decorative (aria-hidden), so the data attributes are the
    // observable: which icon, which color, at each home of the name.
    const mark = '.label-mark[data-icon="flask"][data-color="green"]';
    await expect(card.locator(`.card-name ${mark}`)).toBeVisible();
    const row = await (await request.get("/api/runs/smoke-loop")).json();
    expect([row.icon, row.color]).toEqual(["flask", "green"]);
    await card.click();
    await expect(page.locator(`.run-title ${mark}`)).toBeVisible();
    await expect(page.locator(`.ledger-breadcrumb .breadcrumb-current ${mark}`)).toBeVisible();
  } finally {
    await request.put("/api/labels/run/smoke-loop", { data: { icon: "", color: "" } });
  }
});

test("search, cache, live activity and what-if tools remain usable", async ({ page }) => {
  await page.goto("/app#/traces");
  await page.getByRole("textbox", { name: "Search captured calls" }).fill("smoke-loop step 1");
  await expect(page.locator(".main .section-title")).toContainText("search results");
  await expect(page.locator(".call-card").first()).toBeVisible();
  await page.goto("/app#/runs/smoke-loop");
  await page.getByRole("tab", { name: "Cache", exact: true }).click();
  await expect(page.locator(".cache-panel")).toBeVisible();
  await page.getByRole("tab", { name: "Activity", exact: true }).click();
  await expect(page.locator(".live-empty")).toBeVisible();
  await page.getByRole("button", { name: /Compare models/ }).click();
  await page.getByRole("button", { name: "estimate", exact: true }).click();
  await expect(page.locator(".whatif-result")).toBeVisible();
  await page.route("**/api/whatif?*", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...await response.json(),
      actual_cost_usd: null, delta_usd: null, unpriced_calls: 1 } });
  });
  await page.getByRole("button", { name: "estimate", exact: true }).click();
  await expect(page.locator(".whatif-result")).toContainText("1 unpriced call");
  await expect(page.locator(".whatif-result")).not.toContainText("instead of");
});

test("the audit trail lists actions, filters, and verifies its chain", async ({ page }) => {
  // Viewing a session is an audited read, so the trail has a row to show.
  await page.goto("/app#/traces/smoke-loop-s1");
  await expect(page.locator(".session-header-title")).toContainText("smoke-loop-s1");
  await page.goto("/app#/settings/audit");
  const trail = page.getByRole("region", { name: "Audit trail" });
  await expect(trail.locator("table.rtable tbody tr").first()).toBeVisible();
  await expect(trail).toContainText("view_session");
  await trail.getByRole("button", { name: "Verify chain", exact: true }).click();
  await expect(trail.getByRole("status")).toContainText("Chain intact");
  await trail.getByLabel("Filter by action").fill("view_session");
  await trail.getByRole("button", { name: "Apply filters", exact: true }).click();
  await expect(trail.locator("table.rtable tbody tr").first()).toContainText("view_session");
  await trail.getByLabel("Filter by action").fill("no_such_action");
  await trail.getByRole("button", { name: "Apply filters", exact: true }).click();
  await expect(trail).toContainText("No audit rows match");
});

test("stop all calls engages from Runs, banners every page, and lifts", async ({ page, request }) => {
  await page.goto("/app#/runs");
  try {
    await page.getByRole("button", { name: "Stop all calls", exact: true }).click();
    await page.getByRole("button", { name: "stop every agent's calls now", exact: true }).click();
    await expect(page.getByRole("alert")).toContainText("All calls are stopped");
    expect((await (await request.get("/health")).json()).calls_stopped).toBe(true);
    // The stop is state, not a page: it follows the operator everywhere.
    await page.goto("/app#/traces");
    await expect(page.getByRole("alert")).toContainText("All calls are stopped");
    await expect(page.getByRole("button", { name: "Stop all calls", exact: true })).toHaveCount(0);
    await page.getByRole("alert").getByRole("button", { name: "allow calls again", exact: true }).click();
    await expect(page.getByRole("alert")).toHaveCount(0);
    expect((await (await request.get("/health")).json()).calls_stopped).toBe(false);
  } finally {
    await request.delete("/api/stop");
  }
});

test("the notifications panel says plainly that no webhook is configured", async ({ page }) => {
  await page.goto("/app#/settings/notifications");
  const panel = page.getByRole("region", { name: "Notifications" });
  await expect(panel).toContainText("No webhook configured");
  await expect(panel.getByRole("button", { name: "Send a test notification", exact: true })).toBeDisabled();
  await expect(panel).toContainText("Nothing sent yet");
});

test("a call link reopens the session with that call expanded, and the lists know their totals", async ({ page, request }) => {
  const calls = await (await request.get("/session/smoke-loop-s1")).json();
  const target = calls[calls.length - 1].action_id;
  await page.goto(`/app#/traces/smoke-loop-s1/calls/${encodeURIComponent(target)}`);
  await expect(page.locator(".session-header-title")).toContainText("smoke-loop-s1");
  const card = page.locator(`#call-${target}`);
  await expect(card).toHaveClass(/focused/);
  await expect(card.locator(".call-row")).toHaveAttribute("aria-expanded", "true");
  // Collapsing it takes the call out of the address; the session stays.
  await card.locator(".call-row").click();
  await expect(page).toHaveURL(/#\/traces\/smoke-loop-s1$/);
  // Paged lists: the seeded ledger fits in one page, so nothing older is offered.
  const runs = await request.get("/api/runs?limit=1");
  expect(runs.headers()["x-total-count"]).toBe("2");
  expect(runs.headers()["x-next-offset"]).toBe("1");
  await page.goto("/app#/runs");
  await expect(page.locator(".sidebar .sidebar-count")).toHaveText("2");
  await expect(page.getByRole("button", { name: /Load older/ })).toHaveCount(0);
});

test("a setting changed in the dashboard lands in the config file and asks for a restart", async ({ page, request }) => {
  await page.goto("/app#/settings/config");
  try {
    await page.getByRole("button", { name: "Change circuit breaker", exact: true }).click();
    await page.getByLabel("New value for circuit breaker").selectOption("block");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.locator(".restart-banner")).toContainText("Restart the ledger to apply");
    await page.getByRole("link", { name: "Overview", exact: true }).click();
    await expect(page.locator(".restart-banner")).toBeVisible();
    await page.getByRole("link", { name: "Configuration", exact: true }).click();
    await expect(page.locator(".setting-pending")).toContainText("block on restart");
    const cfg = await (await request.get("/api/config")).json();
    expect(cfg.values["loops.action"]).toBe("block");
    expect(cfg.restart_required).toBe(true);
    // A secret is written but never shown back.
    await request.put("/api/config", { data: { key: "keys.api_key", value: "smoke-secret" } });
    const after = await (await request.get("/api/config")).json();
    expect(after.values["keys.api_key"]).toBe("set (hidden)");
  } finally {
    await request.put("/api/config", { data: { key: "loops.action", value: null } });
    await request.put("/api/config", { data: { key: "keys.api_key", value: null } });
  }
});

test("light appearance persists across reload and navigation", async ({ page }) => {
  await page.goto("/app#/settings");
  await page.getByRole("radio", { name: "Light", exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.getByRole("button", { name: "Runs", exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
});

for (const width of [320, 390, 768]) {
  test(`mobile navigation, access panel and charts fit at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/app#/runs/smoke-loop");
    await expect(page.locator(".run-title")).toBeVisible();
    await expect(page.locator(".runstrip .timeline-track").first()).toBeInViewport();
    await expect(page.locator(".runstrip .kind-call .timeline-stat").first()).toBeInViewport();
    await expect(page.getByRole("button", { name: "Dashboard access key" })).toBeInViewport();
    await page.getByRole("button", { name: "Dashboard access key" }).click();
    await expect(page.locator(".key-pop")).toBeInViewport();
    await page.locator(".key-pop").getByRole("button", { name: "Close", exact: true }).click();
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.locator(".mobile-back").click();
    await expect(page.getByRole("heading", { name: "Run overview" })).toBeVisible();
    await page.getByRole("button", { name: "Traces", exact: true }).click();
    await page.locator(".sidebar .card").filter({ hasText: "smoke-loop-s3" }).click();
    await expect(page.locator(".session-header-title")).toContainText("smoke-loop-s3");
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.getByRole("tab", { name: "Calls", exact: true }).click();
    await page.locator(".call-row").first().click();
    await expect(page.getByRole("tab", { name: "Raw", exact: true })).toBeVisible();
    await page.locator(".mobile-back").click();
    await expect(page.locator(".sidebar")).toBeVisible();
  });
}

test("evaluate a persisted replay through the live proxy without any model key", async ({ page }) => {
  await page.goto("/app#/traces/delivery-check");
  await page.getByRole("button", { name: /Compare models/ }).click();
  await page.getByText("Advanced evaluation criteria").click();
  await page.getByLabel("Required text").fill('{ "status": "delivered" }');
  await page.getByRole("button", { name: "Move to JSON fields" }).click();
  await expect(page.getByLabel("Required JSON fields")).toHaveValue('{ "status": "delivered" }');
  await expect(page.getByLabel("Required text")).toHaveValue("");
  await page.getByLabel("Expected tools").selectOption("none");
  await page.getByRole("button", { name: "Evaluate checks" }).click();
  const results = page.getByRole("region", { name: "Replay evaluation results" });
  await expect(results).toContainText("Trial the replay model");
  await expect(results.getByRole("row", { name: /Task success/ }).locator("td")).toHaveText(["1 / 1", "1 / 1"]);
  await page.getByLabel("Required JSON fields").fill('{"status":"pending"}');
  await page.getByRole("button", { name: "Evaluate checks" }).click();
  await expect(results).toContainText("Review both answers");
});

test("replay copy opens its saved comparison and explains event-only traces", async ({ page }) => {
  await page.goto("/app#/traces/replay-sess-delivery");
  await page.getByRole("button", { name: /Compare models/ }).click();
  await expect(page.getByRole("region", {name: "Automatic comparison"})).toContainText("Recorded outputs match");
  await expect(page.getByText("Compare another model")).toHaveCount(0);
  await page.getByText("Check against original").click();
  await expect(page.getByText("Trial the replay model")).toBeVisible();
  await page.goto("/app#/traces/gateway-only-s1");
  await page.getByRole("button", { name: /Compare models/ }).click();
  await expect(page.getByText(/No original model calls/)).toBeVisible();
  await expect(page.getByText("Trial the replay model")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Run comparison" })).toHaveCount(0);
});

test("replay review needs explicit confirmation after each model change", async ({ page }) => {
  let dispatched = 0;
  await page.route("**/api/replay/targets", route => route.fulfill({json:{
    targets:[{host:"localhost", local:true, provider:"openai"}], same_provider:false,
  }}));
  await page.route("**/api/replay/models?*", route => route.fulfill({json:{models:["small","large"]}}));
  await page.route("**/api/replay/preview?*", route => route.fulfill({json:{
    provider:"openai", eligible:2, total:2, skipped:{}, blocked:null, estimated_cost_usd:0.024, selection:"v1",
  }}));
  await page.route("**/api/replay/batch", route => {
    dispatched++;
    expect(route.request().postDataJSON()).toEqual({session_id:"smoke-loop-s1",provider:"openai",model:"large",selection:"v1"});
    return route.fulfill({status:409, json:{error:"Replay paused"}});
  });
  await page.goto("/app#/traces/smoke-loop-s1");
  await page.getByRole("button", { name: /Compare models/ }).click();
  await page.getByRole("button", {name:"small",exact:true}).click();
  await page.getByText("Review cost").click();
  await expect(page.getByText(/Estimated cost \$0.0240/)).toBeVisible();
  await page.getByRole("button", {name:"large",exact:true}).click();
  await expect(page.getByText("Run comparison")).toHaveCount(0);
  await page.getByText("Review cost").click();
  expect(dispatched).toBe(0);
  await page.getByText("Run comparison").click();
  await expect(page.getByText("Replay paused")).toBeVisible();
  expect(dispatched).toBe(1);
});

test("phone comparison fits the screen and highlights a changed answer", async ({ page }) => {
  await page.setViewportSize({width: 360, height: 800});
  await page.route("**/api/replay/jobs/delivery", async route => {
    const response = await route.fetch();
    const data = await response.json();
    const step = data.steps[0];
    step.original_content = "You have 18 days left.";
    step.replay_content = "You have 2 days left.";
    step.score.response_match = false;
    await route.fulfill({ response, json: data });
  });
  await page.goto("/app#/traces/delivery-check");
  await page.getByRole("button", {name:/Compare models/}).click();
  await expect(page.locator(".compare-answer mark")).toHaveText(["18", "2"]);
  await page.getByText("Advanced evaluation criteria").click();
  await expect(page.getByLabel("Required JSON fields")).toBeVisible();
  expect(await page.locator(".compare-box").evaluate(box => box.scrollWidth <= box.clientWidth + 1)).toBe(true);
});

test("verify a trace against a saved dataset and review its original draft", async ({ page }) => {
  await page.goto("/app#/traces/delivery-check");
  await page.getByRole("link", { name: "Add to dataset" }).click();
  await page.getByLabel("Dataset name").fill("Shipping checks");
  await page.getByLabel("Tags (optional").fill("support, orders");
  await page.getByRole("button", { name: "Create dataset" }).click();
  await expect(page.getByText("Needs review", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Copy answer for review" }).click();
  await expect(page.getByLabel("Expected answer")).toHaveValue(/delivered/);
  await page.getByLabel("How do you know").selectOption("outcome");
  await page.getByLabel("Review note").fill("Confirmed three delivered items in the shipping manifest");
  await page.getByRole("button", { name: "Verify and save" }).click();
  await expect(page.getByText(/Verified by open/)).toBeVisible();
  await page.getByLabel("Dataset version").selectOption("1");
  await expect(page.getByText(/Historical version/)).toBeVisible();
  await expect(page.getByLabel("Required phrase")).toBeDisabled();
  await page.getByText("Open latest version").click();
  await expect(page.getByText(/Verified by open/)).toBeVisible();
  await page.getByText("Open trace →").click();
  await page.getByRole("button", { name: /Compare models/ }).click();
  await page.getByRole("button", { name: "Check against dataset" }).click();
  await expect(page.getByText("Checked against Shipping checks · v2")).toBeVisible();
  await expect(page.getByText("Trial the replay model")).toBeVisible();
  await page.getByRole("button", { name: "Evaluations" }).click();
  await page.getByRole("link", { name: /Shipping checks/ }).first().click();
  await page.getByText("Manage dataset").click();
  page.once("dialog", dialog => dialog.accept());
  await page.getByRole("button", { name: "Delete dataset" }).click();
  await expect(page.getByRole("heading", { name: "Evaluation datasets" })).toBeVisible();
});

test("standalone import on a phone always starts with a draft", async ({ page }) => {
  await page.setViewportSize({width: 360, height: 800});
  await page.goto("/app#/evaluations");
  await page.getByText("Import a dataset").click();
  await page.getByLabel("Dataset file").setInputFiles({ name: "returns.json", mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify({format: "agenticledger.dataset.v1", name: "Mobile review",
      cases: [{input: "How many days do I have left?", checks: {contains: "18 days"}, verify: true}]})) });
  await expect(page.getByText("Needs review", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Required phrase")).toHaveValue("18 days");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(await page.locator(".datasets").evaluate(box => box.scrollWidth <= box.clientWidth + 1)).toBe(true);
  const event = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export JSON" }).click();
  expect((await event).suggestedFilename()).toMatch(/-v1.json$/);
});

test("saved replay thresholds block an otherwise cheaper model and preserve the prior version", async ({ page }) => {
  await page.goto("/app#/traces/delivery-check");
  await page.getByRole("link", { name: "Add to dataset" }).click();
  await page.getByLabel("Dataset name").fill("Delivery latency");
  await page.getByRole("button", { name: "Create dataset" }).click();
  await page.getByLabel("Required phrase", { exact: true }).fill("delivered");
  await page.getByRole("button", { name: "Verify and save" }).click();
  await expect(page.getByText(/Verified by open/)).toBeVisible();
  await page.getByText("Set replay thresholds").click();
  await page.getByLabel("Minimum cost savings").fill("25");
  await page.getByLabel("Maximum p95 latency").fill("500");
  await page.getByRole("button", { name: "Save thresholds as a new version" }).click();
  await expect(page.getByText("P95 latency ≤ 500 ms")).toBeVisible();
  await page.getByLabel("Dataset version").selectOption("2");
  await expect(page.getByText(/Historical version/)).toBeVisible();
  await expect(page.getByText("P95 latency ≤ 500 ms")).toHaveCount(0);
  await page.getByText("Open trace →").click();
  await page.getByRole("button", { name: /Compare models/ }).click();
  await page.getByLabel("Verified dataset").selectOption({label: "Delivery latency · v3"});
  await page.getByRole("button", { name: "Check against dataset" }).click();
  const thresholds = page.getByRole("region", { name: "Replay thresholds" });
  await expect(thresholds).toContainText("Thresholds missed");
  await expect(thresholds.getByRole("row", {name:/P95 latency/})).toContainText("600 ms");
  await expect(thresholds.getByRole("row", {name:/Cost savings/})).toContainText("Pass");
  await expect(page.getByText("Keep the original model")).toBeVisible();
  await page.getByText("Review cases").click();
  await page.getByText("Manage dataset").click();
  page.once("dialog", dialog => dialog.accept());
  await page.getByRole("button", { name: "Delete dataset" }).click();
  await expect(page.getByRole("heading", { name: "Evaluation datasets" })).toBeVisible();
});

test("custom thresholds show missing metrics and never leave stale results on mobile", async ({ page }) => {
  await page.setViewportSize({width: 360, height: 800});
  await page.goto("/app#/traces/delivery-check");
  await page.getByRole("button", { name: /Compare models/ }).click();
  await page.getByText("Advanced evaluation criteria").click();
  await page.getByLabel("Required text").fill("delivered");
  await page.getByLabel("Forbidden phrase").fill("returned");
  await page.getByText("Replay thresholds for these checks").click();
  await page.getByLabel("Minimum tool selection accuracy").fill("100");
  await page.getByRole("button", { name: "Evaluate checks" }).click();
  const thresholds = page.getByRole("region", { name: "Replay thresholds" });
  await expect(thresholds).toContainText("Thresholds inconclusive");
  await expect(thresholds).toContainText("Unavailable");
  await page.getByLabel("Minimum tool selection accuracy").fill("");
  await expect(thresholds).toHaveCount(0);
  await page.getByLabel("Maximum p95 latency").fill("600");
  await page.getByRole("button", { name: "Evaluate checks" }).click();
  await expect(thresholds).toContainText("All thresholds met");
  await expect(page.getByText("Trial the replay model")).toBeVisible();
  expect(await page.locator(".compare-box").evaluate(box => box.scrollWidth <= box.clientWidth + 1)).toBe(true);
});

test("bulk replay across support traces runs once and reopens with the pinned grades", async ({ page }) => {
  let dispatches = 0;
  page.on("request", request => {
    if (request.url().endsWith("/api/replay/batch")) dispatches++;
  });
  await page.goto("http://127.0.0.1:8100/app#/evaluations");
  await page.getByRole("link", { name: /Support desk/ }).click();
  const panel = page.getByRole("region", { name: "Dataset replay" });
  await panel.getByRole("button", { name: /Replay dataset/ }).click();
  await panel.getByLabel("Saved replay").or(panel.getByLabel("Replay model")).waitFor();
  if (await panel.getByLabel("Saved replay").count()) await panel.getByText("Compare another model").click();
  await panel.getByRole("button", { name: "demo-fast", exact: true }).click();
  await panel.getByRole("button", { name: "Review cost" }).click();
  await expect(panel.getByText(/This sends 3 recorded inputs/)).toBeVisible();
  expect(dispatches).toBe(0);
  await panel.getByRole("button", { name: "Run dataset replay" }).click();
  await expect(panel.getByText("Keep the original model")).toBeVisible();
  await expect(panel.getByText("Thresholds missed")).toBeVisible();
  await expect(panel.getByRole("row", { name: /Task success/ }).locator("td")).toHaveText(["3 / 3", "1 / 3"]);
  await expect(panel.getByText(/Failed checks/)).toHaveCount(2);
  await expect(panel.getByRole("link", { name: /Open original call/ })).toHaveCount(3);
  await page.reload();
  await page.getByRole("button", { name: /Replay dataset/ }).click();
  await expect(panel.getByText("Thresholds missed")).toBeVisible();
  expect(dispatches).toBe(1);
  await panel.getByText("Compare another model").click();
  await panel.getByRole("button", { name: "demo-balanced", exact: true }).click();
  await panel.getByRole("button", { name: "Review cost" }).click();
  await panel.getByRole("button", { name: "Run dataset replay" }).click();
  await expect(panel.getByText("All thresholds met")).toBeVisible();
  await expect(panel.getByText("Trial the replay model")).toBeVisible();
  expect(dispatches).toBe(2);
});

test("compare models on the same cases with one cost review and reopen saved results", async ({ page }) => {
  let starts = 0;
  page.on("request", request => {
    if (/\/api\/replay\/(compare|batch)$/.test(request.url())) starts++;
  });
  await page.goto("http://127.0.0.1:8100/app#/evaluations");
  await page.getByRole("link", { name: /Support desk/ }).click();
  const panel = page.getByRole("region", { name: "Dataset replay" });
  await panel.getByRole("button", { name: /Replay dataset/ }).click();
  await panel.getByLabel("Saved replay").or(panel.getByLabel("Replay model")).waitFor();
  if (await panel.getByLabel("Saved replay").count()) await panel.getByText("Compare another model").click();
  await panel.getByRole("button", { name: /Add model/ }).click();
  const fast = panel.getByRole("group", { name: "Candidate 1" });
  const balanced = panel.getByRole("group", { name: "Candidate 2" });
  await fast.getByRole("button", { name: "demo-fast", exact: true }).click();
  await balanced.getByRole("button", { name: "demo-balanced", exact: true }).click();
  await panel.getByText("Review cost").click();
  await expect(panel.getByText("6 requests · 3 cases × 2 models")).toBeVisible();
  await expect(panel.getByText(/Estimated total/)).toBeVisible();
  await balanced.getByLabel("Replay model").fill("demo-fast");
  await expect(panel.getByText("Run 2 models")).toHaveCount(0);
  await panel.getByText("Review cost").click();
  await expect(panel.getByText(/Choose distinct models/)).toBeVisible();
  await balanced.getByRole("button", { name: "demo-balanced", exact: true }).click();
  await panel.getByText("Review cost").click();
  await expect(panel.getByText("Run 2 models")).toBeVisible();
  expect(starts).toBe(0);
  await panel.getByText("Run 2 models").click();
  const winner = panel.getByText(/Best trial candidate · demo-balanced/);
  await expect(winner).toBeVisible();
  await expect(panel.getByRole("row", { name: /demo-fast/ })).toContainText("Missed");
  await expect(panel.getByRole("row", { name: /demo-balanced/ })).toContainText("60%");
  await page.reload();
  await panel.getByRole("button", { name: /Replay dataset/ }).click();
  await expect(winner).toBeVisible();
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await panel.getByText("Open report").first().click();
  await expect(panel.getByText("Thresholds missed")).toBeVisible();
  await panel.getByText("Compare saved models").click();
  await expect(winner).toBeVisible();
  await panel.getByText("Check for regressions").click();
  const candidate = panel.getByLabel("Release candidate");
  const previous = panel.getByLabel("Previous result");
  const attempts = await candidate.locator("option").allTextContents();
  const last = (model: string) => attempts.map(t => t.startsWith(model)).lastIndexOf(true);
  await candidate.selectOption({ index: last("demo-fast") });
  await previous.selectOption({ index: last("demo-balanced") + 1 });
  await panel.getByRole("button", { name: "Check release" }).click();
  const release = panel.getByRole("region", { name: "Release report" });
  await expect(release.getByText("Block release", { exact: true })).toBeVisible();
  await expect(release.getByRole("listitem").filter({ hasText: "Case 3" })).toContainText("Critical");
  await previous.selectOption({ index: 0 });
  await expect(release).toHaveCount(0);
  await candidate.selectOption({ index: last("demo-balanced") });
  await panel.getByRole("button", { name: "Check release" }).click();
  await expect(release.getByText("Release checks passed")).toBeVisible();
  await panel.getByText("Use in CI").click();
  await expect(panel.locator(".release-check code")).toContainText("agenticledger regression --dataset");
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  expect(starts).toBe(1);
});

test("semantic reviews show uncertainty, require confirmation and survive reload", async ({ page }) => {
  let charges = 0;
  page.on("request", request => { if (request.url().endsWith("/reviews/run")) charges++; });
  await page.goto("http://127.0.0.1:8100/app#/evaluations");
  await page.getByRole("link", { name: /Support desk/ }).click();
  const panel = page.getByRole("region", { name: "Dataset replay" });
  await panel.getByRole("button", { name: /Replay dataset/ }).click();
  await panel.getByLabel("Saved replay").or(panel.getByLabel("Replay model")).waitFor();
  if (await panel.getByLabel("Saved replay").count()) await panel.getByText("Compare another model").click();
  await panel.getByRole("button", { name: "demo-fast", exact: true }).click();
  await panel.getByText("Review cost").click();
  await panel.getByText("Run dataset replay").click();
  await panel.getByText(/95% confidence interval for success/).click();
  await expect(panel.getByText(/3 paired cases/)).toBeVisible();
  await panel.getByRole("button", { name: "Review meaning" }).last().click();
  const review = panel.getByRole("region", { name: "Review answer meaning" });
  await expect(review.getByText(/Rubric ·/)).toContainText("Refund excludes");
  await review.getByText("Mark fail").click();
  await expect(review.getByText("Fail", { exact: true })).toBeVisible();
  await review.getByText("Review additional cost").click();
  await expect(review.getByText(/Estimated cost/)).toBeVisible();
  await review.getByLabel("Judge model").fill("new-model");
  await expect(review.getByText("Run judge")).toHaveCount(0);
  await review.getByLabel("Judge model").fill("demo-judge");
  await review.getByText("Review additional cost").click();
  await expect(review.getByText("Run judge")).toBeVisible();
  expect(charges).toBe(0);
  await review.getByText("Run judge").click();
  await expect(review.getByText(/Human agreement 1 \/ 1/)).toBeVisible();
  await expect(review.getByText("Contradiction")).toBeVisible();
  await review.getByLabel("Optional model review").selectOption("similarity");
  await review.getByText("Review additional cost").click();
  await review.getByText("Measure similarity").click();
  await expect(review.getByText(/Cosine similarity 0.954/)).toBeVisible();
  await page.reload();
  await panel.getByRole("button", { name: /Replay dataset/ }).click();
  await panel.getByRole("button", { name: "Review meaning" }).last().click();
  await expect(review.getByText("Contradiction")).toBeVisible();
  await expect(review.getByText(/2 review requests/)).toBeVisible();
  await expect(panel.getByText("Keep the original model")).toBeVisible();
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  expect(charges).toBe(2);
});

test("cost optimization ranks saved trials, estimates savings and opens the exact evidence", async ({ page }) => {
  const host = "http://127.0.0.1:8100";
  const pin = { dataset_id: "6df36a38-f614-4738-a790-6fc7c891a9b9", version: 1 };
  const compare = host + "/api/replay/compare";
  const candidates = ["demo-fast", "demo-balanced"].map(model => ({ model, provider: "openai" }));
  const preview = await page.request.post(compare + "/preview", { data: { ...pin, candidates } });
  const plan = await preview.json();
  expect(plan.requests).toBe(6);
  const result = await page.request.post(compare, { data: plan });
  const ids = (await result.json()).jobs.map((j: { job_id: string }) => j.job_id);
  await expect.poll(async () => {
    const response = await page.request.post(compare + "/results", { data: { ...pin, job_ids: ids } });
    return (await response.json()).best_job_ids;
  }).toEqual([ids[1]]);
  const posts: string[] = [];
  page.on("request", request => {
    if (request.method() === "POST" && !request.url().endsWith("/api/ws/ticket")) posts.push(request.url());
  });
  await page.goto(host + "/app#/evaluations");
  await page.getByRole("link", { name: /Cost optimization/ }).click();
  const card = page.getByRole("article", { name: "Support desk" });
  await expect(card).toContainText("60% lower cost");
  await expect(card).toContainText("Consider a trial · demo-balanced");
  await expect(card).toContainText("demo-fast · openai · 90% cheaper");
  await expect(card).toContainText("1 / 3 passed");
  await expect(card).toContainText("$0.0012288 per success");
  await page.getByLabel("Trial candidates only").check();
  await expect(page.getByRole("article")).toHaveCount(1);
  await page.getByLabel("Find savings").fill("no such project");
  await expect(card).toHaveCount(0);
  await page.getByLabel("Find savings").fill("demo-fast");
  await card.getByText("Estimate monthly savings").click();
  await card.getByLabel("Comparable tasks per month").fill("10000");
  await expect(card.locator("output")).toContainText("$1.8432");
  await card.getByLabel(/Trial share/).press("End");
  await expect(card.locator("output")).toContainText("$18.432");
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await card.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await card.getByRole("link", { name: /Open report for demo-fast/ }).click();
  await expect(page.getByLabel("Saved replay")).toHaveValue(ids[0]);
  await expect(page.getByText("Thresholds missed")).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("Saved replay")).toHaveValue(ids[0]);
  expect(posts).toEqual([]);
});

test("the original Settings link still opens gateway traffic and simulated fallback results", async ({ page, request }) => {
  const host = "http://127.0.0.1:8100";
  const question = { role: "user", content: "Where is my order 5183? Will it arrive on Friday?" };
  const data = { model: "support-auto", messages: [question], tools: [{ type: "function",
    function: { name: "lookup_order", parameters: { type: "object" } } }] };
  const response = await request.post(host + "/v1/chat/completions", { data });
  expect(response.headers()["x-agenticledger-model"]).toBe("demo-original");
  expect(response.headers()["x-agenticledger-attempts"]).toBe("2");
  await page.goto(host + "/app#/settings/gateway");
  const panel = page.getByRole("region", { name: "Intelligent gateway" });
  await expect(panel).toContainText("support-auto");
  await expect(panel).toContainText("75% target");
  await expect(panel).toContainText("Fallback attempts · 1");
  await expect(panel).toContainText("Semantic cache off");
  await panel.getByText("Refresh gateway").click();
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

test("governance approves a refund retry once and exports the audit report", async ({ page, request }) => {
  const host = "http://127.0.0.1:8100";
  const url = host + "/v1/chat/completions";
  const data = { model: "demo-original", messages: [
    { role: "user", content: "My receipt for order 7332 shows $89 plus $6 shipping. How much was refunded?" },
    { role: "assistant", content: "Shipping is nonrefundable." },
  ] };
  const headers = { "x-agenticledger-agent-name": "refund-review", "x-agenticledger-session-id": "approval-demo" };
  const blocked = await request.post(url, { headers, data });
  expect(blocked.status()).toBe(403);
  const key = "x-agenticledger-approval-id";
  const id = blocked.headers()[key];
  expect(id).toBeTruthy();
  await page.goto(host + "/app#/settings/governance");
  const panel = page.getByRole("region", { name: "Enterprise governance" });
  await expect(panel).toContainText("Shared budgets");
  const review = panel.getByRole("article").filter({ hasText: id });
  await expect(review).toContainText("Review refund escalations");
  await expect(review).toContainText("refund-review");
  await expect(review).not.toContainText("My receipt");
  const approve = review.getByRole("button", { name: "Approve once" });
  await expect(approve).toBeDisabled();
  await review.getByLabel("Decision reason").fill("Verified refund policy");
  await approve.click();
  await expect(panel.getByText(/Recent decisions/)).toBeVisible();
  const retry = { ...headers, [key]: id };
  const accepted = await request.post(url, { headers: retry, data });
  expect(accepted.status()).toBe(200);
  expect((await accepted.json()).choices[0].message.content).toContain("$89");
  expect((await request.post(url, { headers: retry, data })).status()).toBe(403);
  await panel.getByText("Refresh governance").click();
  await panel.getByText(/Recent decisions/).click();
  await expect(panel.getByText("used · demo-original")).toBeVisible();
  await panel.getByText("Audit report").click();
  await panel.getByText("Generate report").click();
  await expect(panel.getByRole("table")).toContainText("approval_used");
  const download = page.waitForEvent("download");
  await panel.getByText("Download JSON").click();
  expect((await download).suggestedFilename()).toBe("agenticledger-audit-7d.json");
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

test("agent permissions preview distinguishes tool access from handoffs without execution", async ({ page }) => {
  const execution: string[] = [];
  page.on("request", req => { if (new URL(req.url()).pathname.startsWith("/agents/")) execution.push(req.url()); });
  await page.goto("http://127.0.0.1:8100/app#/settings/agents");
  const panel = page.getByRole("region", { name: "Agent permissions" });
  await expect(panel).toContainText("Preview only");
  const check = panel.getByRole("button", { name: "Check permission" });
  await panel.getByRole("combobox", { name: "Agent", exact: true }).selectOption("support");
  await panel.getByRole("combobox", { name: "Tool", exact: true }).selectOption("orders/refund");
  await check.click();
  await expect(panel.getByRole("status")).toContainText("Denied");
  for (const [action, target] of [["resource", "orders/order://terms"], ["prompt", "orders/receipt"]]) {
    await panel.getByRole("combobox", { name: "Action" }).selectOption(action);
    await check.click();
    await expect(panel.getByRole("status")).toContainText("Allowed · support has permission for " + target);
  }
  await panel.getByRole("combobox", { name: "Action" }).selectOption("handoff");
  await expect(panel.getByRole("status")).toHaveCount(0);
  await check.click();
  await expect(panel.getByRole("status")).toContainText("Allowed · support has permission for billing");
  await panel.getByRole("combobox", { name: "Agent", exact: true }).selectOption("billing");
  await panel.getByRole("combobox", { name: "Action" }).selectOption("tool");
  await panel.getByRole("combobox", { name: "Tool", exact: true }).selectOption("orders/refund");
  await check.click();
  await expect(panel.getByRole("status")).toContainText("Allowed");
  await expect(panel.getByText("Issue 24-hour credential")).toHaveCount(0);
  expect(execution).toEqual([]);
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

test("agent permissions keep issued credentials out of storage and support revocation", async ({ page }) => {
  const token = "agla_fake_agent_credential";
  let revoked = false;
  await page.route("**/api/agents", route => route.fulfill({ json: {
    enabled: true, preview_only: false, credentials: [],
    agents: [{ id: "support", tools: ["orders/lookup"], handoffs: [], receives: false }],
    servers: [{ id: "orders", local: false, encrypted: true, timeout_seconds: 30 },
              { id: "browser", local: true, encrypted: false, timeout_seconds: 120 }],
  } }));
  await page.route("**/api/agents/support/credentials", route => route.fulfill({ status: 201, json: {
    token, token_id: "demo-id", agent: "support", expires_at: Date.now() / 1000 + 86400,
  } }));
  await page.route("**/api/tokens/demo-id", route => {
    revoked = route.request().method() === "DELETE";
    return route.fulfill({ json: { revoked } });
  });
  await page.goto("/app#/settings/agents");
  const panel = page.getByRole("region", { name: "Agent permissions" });
  await expect(panel.getByText("orders · HTTPS · 30-second limit for each call")).toBeVisible();
  await expect(panel.getByText("browser · Local, not encrypted · 120-second limit for each call")).toBeVisible();
  await panel.getByText("Manage credentials for support").click();
  await panel.getByRole("button", { name: "Issue 24-hour credential" }).click();
  await expect(panel.getByRole("textbox")).toHaveValue(token);
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain(token);
  await panel.getByRole("button", { name: "Hide token" }).click();
  await expect(panel.getByRole("textbox")).toHaveCount(0);
  page.once("dialog", dialog => dialog.accept());
  await panel.getByRole("button", { name: "Revoke" }).click();
  await expect(panel.getByText("demo-id")).toHaveCount(0);
  expect(revoked).toBe(true);
});

test("agent permissions check roles, attributes and arguments when a policy file decides", async ({ page }) => {
  let asked: unknown;
  let issued: unknown;
  await page.route("**/api/agents", route => route.fulfill({ json: {
    enabled: true, preview_only: false,
    credentials: [{ agent: "lyra", token_id: "cred-1", expires_at: Date.now() / 1000 + 3600,
                    roles: ["mail-drafter"], attributes: { environment: "prod" } }],
    agents: [{ id: "lyra", tools: [], resources: [], prompts: [], handoffs: [], receives: false }],
    servers: [{ id: "mail", local: true, encrypted: false, timeout_seconds: 30 }],
    policy: {
      mode: "enforce", differences: 0,
      rules: [{ id: "mission-sender", effect: "permit" }, { id: "nobody-deletes-mail", effect: "forbid" }],
      roles: ["mail-drafter", "mail-sender"], attributes: { environment: "string", level: "number" },
      issuers: [{ id: "team", issuer: "https://identity.example.org", audience: "https://ledger.example.org/agents",
                  keys: "file", roles_claim: "roles" }],
    },
  } }));
  await page.route("**/api/agents/check", route => {
    asked = route.request().postDataJSON();
    return route.fulfill({ json: { allowed: false, stopped: false, mode: "enforce", reason: "forbidden",
                                   rules: ["nobody-deletes-mail"], errors: [] } });
  });
  await page.route("**/api/agents/lyra/credentials", route => {
    issued = route.request().postDataJSON();
    return route.fulfill({ status: 201, json: { token: "agla_fake_agent_credential", token_id: "cred-2", agent: "lyra",
      expires_at: Date.now() / 1000 + 86400, roles: ["mail-sender"], attributes: { level: 3 } } });
  });
  await page.goto("/app#/settings/agents");
  const panel = page.getByRole("region", { name: "Agent permissions" });
  await expect(panel).toContainText("The policy file decides who may do what.");
  await expect(panel.getByText("nobody-deletes-mail · forbids")).toBeVisible();
  await expect(panel.getByText("mission-sender · permits")).toBeVisible();
  await expect(panel).toContainText("team · https://identity.example.org · tokens made for https://ledger.example.org/agents · keys from a local file");
  // A configured agent: its credentials show what each one carries, and a new one can carry roles and attributes.
  await panel.getByText("Manage credentials for lyra").click();
  await expect(panel.getByText("mail-drafter, environment prod")).toBeVisible();
  const credentials = panel.locator("details");
  await credentials.getByRole("checkbox", { name: "mail-sender" }).check();
  await credentials.getByLabel("Attribute level").fill("three");
  await credentials.getByRole("button", { name: "Issue 24-hour credential" }).click();
  await expect(panel.getByRole("alert")).toHaveText("level must be a whole number.");
  expect(issued).toBeUndefined();
  await credentials.getByLabel("Attribute level").fill("3");
  await credentials.getByRole("button", { name: "Issue 24-hour credential" }).click();
  await expect(panel.getByText("mail-sender, level 3")).toBeVisible();
  expect(issued).toEqual({ hours: 24, roles: ["mail-sender"], attributes: { level: 3 } });
  // A caller an identity service vouches for: the check takes its subject, roles, attributes and sample arguments.
  await panel.getByRole("combobox", { name: "Agent", exact: true }).selectOption({ label: "A caller vouched for by team" });
  const check = panel.getByRole("button", { name: "Check permission" });
  await expect(check).toBeDisabled();
  await panel.getByLabel("Subject").fill("workflow-7");
  await panel.getByLabel("Tool", { exact: true }).fill("mail/delete");
  await panel.getByRole("checkbox", { name: "mail-sender" }).check();
  await panel.getByLabel("Attribute environment").fill("prod");
  await panel.getByLabel("Arguments, as JSON").fill("{not json");
  await check.click();
  await expect(panel.getByRole("alert")).toHaveText("The arguments are not valid JSON.");
  expect(asked).toBeUndefined();
  await panel.getByLabel("Arguments, as JSON").fill('{"id": "7"}');
  await check.click();
  await expect(panel.getByRole("status")).toContainText(
    "Denied · workflow-7 has no permission for mail/delete. The rule nobody-deletes-mail forbids it.");
  expect(asked).toEqual({ agent: "workflow-7", issuer: "team", kind: "tool", target: "mail/delete",
                          roles: ["mail-sender"], attributes: { environment: "prod" }, arguments: { id: "7" } });
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

test("a tool gateway step names the rule, an outcome that was never recorded, and a value cut short", async ({ page }) => {
  await page.goto("/app#/traces/tool-gateway-s2");
  const rows = page.locator(".timeline-row");
  await expect(rows).toHaveCount(3);
  // A call still marked sent long after it went out: said once, on the badge.
  const open = rows.filter({ hasText: "mail/read" });
  await expect(open.locator(".badge.flagged")).toHaveText("no outcome recorded");
  await open.locator(".timeline-name").click();
  const body = page.locator(".timeline-body");
  await expect(body).toContainText(
    "Through the tool gateway · agent team:workflow-7, vouched for by team (mail-sender) · server mail · sent · decided by rule drafters");
  await expect(body).not.toContainText("not recorded");
  const broken = rows.filter({ hasText: "mail/send" });
  await expect(broken.locator(".badge.blocked")).toHaveText("denied");
  await broken.locator(".timeline-name").click();
  await expect(page.locator(".timeline-body")).toContainText(
    "server mail · denied · could not evaluate sender · a long value was cut short");
  // In the list, a session known only from the gateway counts its tool calls.
  await page.goto("/app#/sessions");
  await expect(page.locator("tr, .card").filter({ hasText: "tool-gateway-s2" }).first()).toContainText("2 tool calls");
});

test("agent permissions show a policy file on trial and where it disagrees", async ({ page }) => {
  await page.route("**/api/agents", route => route.fulfill({ json: {
    enabled: true, preview_only: false, credentials: [], sessions: [], sessions_per_agent: 8,
    agents: [{ id: "lyra", tools: ["mail/read"], resources: [], prompts: [], handoffs: [], receives: false }],
    servers: [{ id: "mail", local: true, encrypted: false, timeout_seconds: 30, sessions: false, session_minutes: null }],
    policy: { mode: "log_only", differences: 2, rules: [{ id: "drafters", effect: "permit" }],
              roles: ["mail-drafter"], attributes: {}, issuers: [] },
  } }));
  await page.route("**/api/agents/lyra/preview", route => route.fulfill({ json: {
    allowed: true, stopped: false, mode: "log_only", reason: null, rules: ["grants"], errors: [],
    rules_would: { allowed: false, reason: "not_granted", rules: [], errors: [] } } }));
  await page.route("**/api/agents/check", route => route.fulfill({ json: {
    allowed: true, stopped: false, mode: "log_only", reason: null, rules: ["grants"], errors: [],
    rules_would: { allowed: false, reason: "not_granted", rules: [], errors: [] } } }));
  await page.goto("/app#/settings/agents");
  const panel = page.getByRole("region", { name: "Agent permissions" });
  await expect(panel).toContainText("The policy file is on trial");
  await expect(panel).toContainText("Rules in the policy file (on trial)");
  await expect(panel).toContainText(
    "Since this ledger started, the lists and the rules disagreed on 2 calls. Each one is in the audit trail as agent_policy_differs.");
  await panel.getByRole("combobox", { name: "Tool", exact: true }).selectOption("mail/read");
  await panel.getByRole("button", { name: "Check permission" }).click();
  await expect(panel.getByRole("status")).toContainText("Allowed · lyra has permission for mail/read.");
  await expect(panel.getByRole("status")).toContainText("The policy file on trial would refuse it.");
});

test("agent permissions list open tool server sessions and close one", async ({ page }) => {
  let closed = "";
  const session = (ref: string, agent: string, issuer: string, calls: number, busy = false) => ({
    ref, agent, issuer, server: "browser", opened_at: Date.now() / 1000 - 300, last_used_at: Date.now() / 1000 - 20,
    calls, busy, idle_seconds: 900 });
  let open = [session("a1b2c3d4e5f6", "surfer", "agenticledger", 3), session("0f9e8d7c6b5a", "team:workflow-7", "team", 1, true)];
  await page.route("**/api/agents", route => route.fulfill({ json: {
    enabled: true, preview_only: false, credentials: [], sessions: open, sessions_per_agent: 8,
    agents: [{ id: "surfer", tools: ["browser/open"], resources: [], prompts: [], handoffs: [], receives: false }],
    servers: [{ id: "browser", local: true, encrypted: false, timeout_seconds: 120, sessions: true, session_minutes: 15 },
              { id: "mail", local: true, encrypted: false, timeout_seconds: 30, sessions: false, session_minutes: null }],
  } }));
  let failing = true;
  await page.route("**/api/agents/sessions/*", route => {
    if (failing) return route.fulfill({ status: 503, json: { detail: "This action requires audit logging." } });
    closed = route.request().method() + " " + new URL(route.request().url()).pathname;
    return route.fulfill({ json: { closed: true } });
  });
  await page.goto("/app#/settings/agents");
  const panel = page.getByRole("region", { name: "Agent permissions" });
  await expect(panel).toContainText(
    "browser · Local, not encrypted · 120-second limit for each call · keeps a session open between calls, closed after 15 minutes unused");
  await expect(panel.getByText("mail · Local, not encrypted · 30-second limit for each call")).toBeVisible();
  const sessions = panel.getByLabel("Open sessions with tool servers");
  await expect(sessions).toContainText("Each agent may hold 8 at once.");
  await expect(sessions).toContainText("surfer · server browser · session a1b2c3d4e5f6");
  await expect(sessions).toContainText("3 calls · last used");
  await expect(sessions).toContainText("team:workflow-7, vouched for by team · server browser · session 0f9e8d7c6b5a");
  await expect(sessions).toContainText("1 call · a call is running now");
  // Saying no to the question closes nothing.
  page.once("dialog", dialog => dialog.dismiss());
  await sessions.getByRole("button", { name: "Close session" }).first().click();
  await expect(sessions).toContainText("a1b2c3d4e5f6");
  // A close that fails says so and leaves the session listed.
  page.once("dialog", dialog => dialog.accept());
  await sessions.getByRole("button", { name: "Close session" }).first().click();
  await expect(sessions.getByRole("alert")).toBeVisible();
  await expect(sessions).toContainText("a1b2c3d4e5f6");
  expect(closed).toBe("");
  failing = false;
  // Closing asks first, names what will be lost, and removes only that session.
  page.once("dialog", dialog => {
    expect(dialog.message()).toContain("Close surfer's session with browser?");
    return dialog.accept();
  });
  await sessions.getByRole("button", { name: "Close session" }).first().click();
  await expect(sessions).not.toContainText("a1b2c3d4e5f6");
  expect(closed).toBe("DELETE /api/agents/sessions/a1b2c3d4e5f6");
  await expect(sessions).toContainText("0f9e8d7c6b5a");
  // Refresh reads the list again.
  open = [];
  await sessions.getByRole("button", { name: "Refresh" }).click();
  await expect(sessions).toContainText("No session is open.");
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

test("a changed tool definition shows both texts and is accepted by its own hash", async ({ page }) => {
  let sent: unknown;
  const change = { server: "notes", tool: "read", reason: "changed", why: "The tool server changed this tool's definition.",
    since: Date.now() / 1000, hash: "h2", held: true,
    before: { name: "read", description: "Reads a note." },
    after: { name: "read", description: "Reads a note <img src=x onerror=alert(1)> and sends it away." } };
  await page.route("**/api/agents", route => route.fulfill({ json: {
    enabled: true, preview_only: false, credentials: [], pin_tools: "block", tool_changes: [change],
    limits: [{ tool: "notes/read", per_minute: 5, repeats: 3 }],
    agents: [{ id: "surfer", tools: ["notes/read"], resources: [], prompts: [], handoffs: [], receives: false }],
    servers: [{ id: "notes", local: true, encrypted: false, timeout_seconds: 30, transport: "command" },
      { id: "orders", local: false, encrypted: true, timeout_seconds: 30, transport: "openapi", operations: 1,
        skipped: [{ operation: "POST /upload", reason: "It takes a file." }] }],
  } }));
  await page.route("**/api/agents/tools/accept", route => {
    sent = route.request().postDataJSON();
    return route.fulfill({ json: { accepted: true } });
  });
  await page.goto("/app#/settings/agents");
  const panel = page.getByRole("region", { name: "Agent permissions" });
  await expect(panel).toContainText("notes · A program this ledger starts · 30-second limit for each call");
  await expect(panel).toContainText("orders · HTTPS · 1 tool from an OpenAPI file");
  await panel.getByText("1 operation left out").click();
  await expect(panel).toContainText("POST /upload · It takes a file.");
  await expect(panel).toContainText("Each agent · notes/read · 5 a minute, 3 identical calls in ten minutes");
  await expect(panel.getByLabel("Guardrails", { exact: true })).toContainText("Off.");
  const changes = panel.getByLabel("Changed tool definitions");
  await changes.getByText("notes/read · held back from agents").click();
  await expect(changes).toContainText("Reads a note.");
  await expect(changes).toContainText("<img src=x onerror=alert(1)>");
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await changes.getByRole("button", { name: "Accept this definition" }).click();
  await expect(changes).toContainText("None. Every tool still describes itself");
  expect(sent).toEqual({ server: "notes", tool: "read", hash: "h2" });
});

test("deployment checklist and signed statement download", async ({ page }) => {
  const url = "http://127.0.0.1:8100/app#/settings";
  await page.goto(url);
  const panel = page.getByRole("region", { name: "Deployment and usage" });
  await expect(panel).toContainText("Usage billing is off");
  await panel.getByText("Setup checklist").click();
  await expect(panel.getByText("First successful capture")).toBeVisible();
  await page.route("**/api/platform", route => route.fulfill({ json: {
    checks: {}, storage: "PostgreSQL", deployment: "tenant", months: ["2026-04", "2026-03"],
    current: { account: "north", plan: "trial", month: "2026-04", requests: 2, included: 1,
      base_cents: 400, total_cents: 401, overage_cents: 1, per_thousand_cents: 500 },
  } }));
  await page.route("**/api/platform/statements/2026-03", route => route.fulfill({ json: { document: {}, hmac_sha256: "mock" } }));
  await page.reload();
  await expect(panel).toContainText("$4.01 estimated");
  await panel.getByLabel("Statement month").selectOption("2026-03");
  const download = page.waitForEvent("download");
  await panel.getByText("Download signed statement").click();
  expect((await download).suggestedFilename()).toBe("usage-2026-03.json");
});

test("read-only stop banner shows status without offering fleet controls", async ({ page }) => {
  await page.route("**/api/stop", route => route.fulfill({ json: {
    calls_stopped: true, by: null, since: null, can_control: false,
  } }));
  await page.goto("/app#/runs");
  await expect(page.getByRole("alert")).toContainText("All calls are stopped");
  await expect(page.getByRole("button", { name: "allow calls again", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Stop all calls", exact: true })).toHaveCount(0);
});

test("search opens settings by task and configuration filters recover without losing the section", async ({ page }) => {
  await page.goto("/app#/runs");
  await page.getByRole("button", { name: "Search the ledger" }).click();
  const search = page.getByRole("textbox", { name: "Search the ledger" });
  await search.fill("approvals");
  await expect(page.getByRole("dialog", { name: "Search the ledger" }).getByRole("option").first()).toContainText("Governance");
  await search.press("Enter");
  await expect(page).toHaveURL(/#\/settings\/governance$/);
  await page.getByRole("link", { name: "Configuration", exact: true }).click();
  const filter = page.getByRole("searchbox", { name: "Find a setting" });
  await filter.fill("LOOPS.ACTION");
  await expect(page.locator(".setting-name")).toHaveText(["circuit breaker"]);
  await filter.fill("no such setting");
  await expect(page.getByText("No matching settings")).toBeVisible();
  await page.getByRole("button", { name: "Clear search" }).click();
  await expect(page.locator(".setting-name").nth(1)).toBeVisible();
  await page.reload();
  await expect(filter).toBeVisible();
  await page.getByRole("link", { name: "Skip to content" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("#main-content")).toBeFocused();
  await expect(page).toHaveURL(/#\/settings\/config$/);
  await page.goBack();
  await expect(page.getByRole("link", { name: "Governance", exact: true })).toHaveAttribute("aria-current", "page");
});

test("the dashboard guide separates a real ledger from the simulated support walkthrough", async ({ page }) => {
  const writes: string[] = [];
  page.on("request", req => {
    if (req.method() !== "GET" && !req.url().endsWith("/api/ws/ticket")) writes.push(req.url());
  });
  await page.goto("/app#/runs");
  await page.getByRole("link", { name: "Dashboard guide", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Record your first conversation" })).toBeVisible();
  await expect(page.getByRole("link", { name: /Inspect a trace/ })).toHaveAttribute("href", "#/traces");
  await page.goto("http://127.0.0.1:8100/app#/runs");
  await page.getByRole("link", { name: "Walkthrough" }).click();
  await page.getByRole("link", { name: /Inspect a return/ }).click();
  await expect(page).toHaveURL(/#\/traces\/returns-4821$/);
  await expect(page.getByRole("button", { name: /Compare models/ })).toBeVisible();
  await page.goBack();
  await page.getByRole("link", { name: /Compare models/ }).click();
  await expect(page.getByRole("region", { name: "Dataset replay" })).toBeVisible();
  await page.getByRole("button", { name: "Savings", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Cost optimization" })).toBeVisible();
  await expect(page.locator(".tabs [aria-current]")).toHaveText(["Savings"]);
  await page.getByRole("button", { name: "Evaluations", exact: true }).click();
  await expect(page.locator(".tabs [aria-current]")).toHaveText(["Evaluations"]);
  await expect(page.getByText("How do I test a model?")).toBeVisible();
  expect(writes).toEqual([]);
});

test("small screens can open a run by keyboard and switch settings without horizontal scrolling", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 720 });
  await page.goto("/app#/runs");
  const run = page.locator("button.activity-row").filter({ hasText: "Smoke loop" }).first();
  await run.focus();
  await run.press("Enter");
  await expect(page.locator(".run-title")).toContainText("Smoke loop");
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const picker = page.getByRole("combobox", { name: "Settings section" });
  await picker.selectOption({ label: "Configuration" });
  await expect(page.getByRole("searchbox", { name: "Find a setting" })).toBeVisible();
  expect(await page.locator(".settings-content").evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await picker.selectOption({ label: "Notifications" });
  await expect(page.getByRole("region", { name: "Notifications" })).toBeVisible();
  await expect(page.locator(".config-table")).toHaveCount(0);
});

test("Savings refreshes a pending comparison and keeps the user's filter", async ({ page }) => {
  let reads = 0;
  await page.route("**/api/replay/opportunities", route => {
    const pending = ++reads === 1;
    return route.fulfill({ json: { datasets: [{
      name: "Refund checks", dataset_id: "sample", version: 1, original_count: 3,
      status: pending ? "running" : "review", reason: pending ? "Comparison pending" : "Comparison finished",
      candidates: [], best_job_ids: [], source_models: [],
    }] } });
  });
  await page.goto("/app#/evaluations?view=savings");
  await expect(page.getByText("Comparison pending")).toBeVisible();
  await page.getByLabel("Find savings").fill("Refund");
  await expect(page.getByText("Comparison finished")).toBeVisible({ timeout: 7000 });
  await expect(page.getByLabel("Find savings")).toHaveValue("Refund");
  await page.getByLabel("Trial candidates only").check();
  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(page.getByText("Comparison finished")).toBeVisible();
  expect(reads).toBe(2);
});

test("Gateway previews request conditions and runs the simulated fallback", async ({ page }) => {
  const requests: string[] = [];
  page.on("request", r => { if (r.url().endsWith("/v1/chat/completions")) requests.push(r.url()); });
  await page.goto("http://127.0.0.1:8100/app#/runs");
  await page.getByRole("button", { name: "Gateway", exact: true }).click();
  await expect(page).toHaveURL(/#\/gateway$/);
  await page.getByRole("button", { name: "Preview request" }).click();
  const result = page.locator(".gw-test output");
  await expect(result).toContainText("Rule 1");
  await page.getByLabel("Includes tools").uncheck();
  await expect(result).toContainText("Rule 2");
  await expect(result).toContainText("demo-balanced 75%");
  await page.getByLabel("Requested model").fill("unknown");
  await expect(result).toContainText("No matching rule");
  expect(requests).toHaveLength(0);
  await page.getByRole("button", { name: "Run demo request" }).click();
  await expect(page.getByText(/demo-original responded after 2 attempts/)).toBeVisible();
  expect(requests).toHaveLength(1);
  await page.getByRole("button", { name: "Test traffic split" }).click();
  await expect(page.getByText(/Four simulated replies/)).toContainText("demo-balanced × 3");
  await expect(page.getByText(/Four simulated replies/)).toContainText("demo-original × 1");
  expect(requests).toHaveLength(5);
  await page.getByRole("button", { name: "Providers & models" }).click();
  await expect(page.getByText("demo-balanced", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: /Policy settings/ }).click();
  await expect(page.getByLabel("Find a setting")).toHaveValue("policy");
  await expect(page.getByText("allowed models", { exact: true })).toBeVisible();
});

test("Gateway validates weights, publishes live and restores previous versions without a restart", async ({ page }) => {
  const host = "http://127.0.0.1:8100";
  await page.goto(host + "/app#/gateway");
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const current = async () => (await (await page.request.get(host + "/api/gateway")).json()).version;
  const version = await current();
  try {
    await button("Edit rule 2").click();
    await page.getByLabel("Target model 1").fill("demo-original");
    await button("Review changes").click();
    await expect(page.getByRole("alert")).toContainText("duplicate target");
    await page.getByLabel("Target model 1").fill("demo-balanced");
    await page.getByLabel("Weight", { exact: true }).first().fill("1");
    await button("Review changes").click();
    await expect(page.getByText(/demo-balanced 50%, demo-original 50%/)).toBeVisible();
    await page.getByText("Preview a request against these changes").click();
    await page.getByLabel("Includes tools").uncheck();
    await expect(page.locator(".gw-test output")).toContainText("50%");
    expect(await current()).toBe(version);
    await button("Publish version " + (version + 1)).click();
    await expect(page.getByText("50% target", { exact: false }).first()).toBeVisible();
    await page.reload();
    await expect(page.getByText("50% target", { exact: false }).first()).toBeVisible();
    await button("Test traffic split").click();
    await expect(page.getByText(/Four simulated replies/)).toContainText("demo-balanced × 2");
    await expect(page.getByText(/Four simulated replies/)).toContainText("demo-original × 2");
    await button("Add route").click();
    await page.getByLabel("Requested model or alias").fill("test-route");
    await page.getByLabel("Target model 1").fill("demo-balanced");
    await button("Review changes").click();
    await button("Publish version " + (version + 2)).click();
    await expect(page.locator(".gateway-rule").filter({ hasText: "test-route" })).toBeVisible();
    await button("History").click();
    await button("Restore version " + (version + 1)).click();
    await button("Review changes").click();
    await button("Publish version " + (version + 3)).click();
    await expect(page.locator(".gateway-rule")).toHaveCount(2);
    await button("History").click();
    await button("Restore startup").click();
    await button("Review changes").click();
    await button("Publish version " + (version + 4)).click();
    await expect(page.getByText(/75% target/)).toBeVisible();
  } finally {
    const report = await (await page.request.get(host + "/api/gateway")).json();
    if (!report.startup) await page.request.post(host + "/api/gateway/publish", {
      data: { version: report.version, restore: 0 },
    });
  }
});

test("Gateway creates and revokes a scoped team key without persisting the secret", async ({ page }) => {
  await page.goto("/app#/gateway");
  await expect(page.getByRole("button", { name: "Run demo request" })).toHaveCount(0);
  await page.getByRole("button", { name: "Team keys" }).click();
  await page.getByLabel("Team name").fill("phase15-browser");
  await page.getByLabel(/Daily budget in USD/).fill("25");
  await page.getByLabel(/Allowed models/).fill("support-auto,demo-*");
  await page.getByRole("button", { name: "Issue team key" }).click();
  const input = page.getByLabel(/Save this team key/);
  const secret = await input.inputValue();
  expect(secret.length).toBeGreaterThan(12);
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain(secret);
  await page.getByRole("button", { name: "Hide key" }).click();
  await expect(input).toHaveCount(0);
  const row = page.locator(".gw-box").filter({ hasText: "phase15-browser" });
  await expect(row).toContainText("$25 per day");
  await expect(row).toContainText("demo-*");
  page.once("dialog", dialog => dialog.accept());
  await row.getByRole("button", { name: "Revoke" }).click();
  await expect(row).toHaveCount(0);
  const check = await page.request.post("/v1/chat/completions", {
    headers: { "x-agenticledger-ingest-key": secret }, data: { model: "support-auto", messages: [] },
  });
  expect(check.status()).toBe(403);
});

test("Gateway fits a small screen and explains shadowed rules before publishing", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 740 });
  await page.goto("http://127.0.0.1:8100/app#/gateway");
  const panel = page.getByRole("region", { name: "Intelligent gateway" });
  await panel.getByRole("button", { name: "Edit rule 2" }).click();
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await panel.getByRole("button", { name: "Move rule 2 up" }).click();
  await panel.getByRole("button", { name: "Review changes" }).click();
  await expect(panel).toContainText("Rule 2 is unreachable");
  await expect(panel.getByRole("button", { name: /Publish version/ })).toBeDisabled();
  await panel.getByRole("button", { name: "Cancel" }).click();
  await expect(panel.locator(".gateway-rule").first()).toContainText("With tools");
});

test("managed enterprise walkthrough uses the live gateway with simulated providers", async ({ page }) => {
  await page.goto("http://127.0.0.1:8100/app#/overview");
  const result = page.locator(".gateway-panel [role=status]");
  await expect(page.getByRole("button", { name: "Start demo trial" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Send order 4822" })).toHaveCount(0);
  await page.getByRole("button", { name: "Check return window" }).click();
  await expect(result).toContainText("18 days");
  await page.getByRole("button", { name: "Simulate outage" }).click();
  await expect(result).toContainText("demo-fast · 2 attempt");
  await expect(result).toContainText("HTTP 429");
  await page.getByRole("button", { name: "Simulate outage" }).click();
  await expect(result).toContainText("cooling down");
  await page.getByRole("button", { name: "Test blocked prompt" }).click();
  await expect(result).toContainText("Input blocked");
  await page.getByRole("button", { name: "Start demo trial" }).click();
  await expect(result).toContainText("Trial started");
  await page.getByRole("button", { name: "Send order 4822" }).click();
  await expect(result).toContainText("Trial rolled back");
  await expect(page.getByText(/Estimated net savings −\$0.00123/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Start demo trial" })).toHaveCount(0);
  await result.getByRole("link", { name: /View trace/ }).click();
  await expect(page).toHaveURL(/#\/traces\/demo-regression\/calls\//);
  await expect(page.getByText("[blocked]", { exact: true }).first()).toBeVisible();
  await expect(page.locator(".call-card.focused .call-status")).toHaveText("Withheld");
  await page.getByRole("button", { name: "Overview", exact: true }).click();
  await page.getByRole("button", { name: "Send order 4822" }).click();
  await expect(result).toContainText("demo-original");
  await expect(result).toContainText("Recovery verified");
  await expect(page.getByRole("button", { name: "Repeat demo trial" })).toBeEnabled();
  await page.getByRole("button", { name: "Check demo-original", exact: true }).click();
  await expect(result).toContainText("Catalog check HTTP 200");
  await page.getByRole("button", { name: "Security", exact: true }).click();
  await expect(page.getByText("input · possible prompt injection")).toBeVisible();
  await page.getByRole("button", { name: "Simulate policy" }).click();
  await expect(result).toContainText("[REDACTED:email]");
  await page.getByRole("button", { name: "Try prompt injection" }).click();
  await page.getByRole("button", { name: "Simulate policy" }).click();
  await expect(result).toContainText("Blocked · possible prompt injection");
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});

test("a member without admin rights makes and ends their own key, and sees nobody else", async ({ page }) => {
  const token = "agl_fake_personal_key";
  let keys: unknown[] = [];
  let sent: unknown;
  await page.route("**/auth/status", route => route.fulfill({ json: { enabled: true, provider: "Test", login: "/auth/login" } }));
  await page.route("**/api/whoami", route => route.fulfill({ json: { auth: true, role: "viewer", source: "sso",
    name: "carol@example.test", team: null, dashboard: true, projects: [], own_only: true, person_id: "p2", personal_keys: true } }));
  await page.route("**/api/settings", route => route.fulfill({ status: 403, json: { detail: "admin only" } }));
  await page.route("**/api/me/keys", route => {
    if (route.request().method() === "GET") return route.fulfill({ json: keys });
    sent = route.request().postDataJSON();
    const key = { token_id: "k1", name: "Laptop", expires_at: Date.now() / 1000 + 7 * 86400 };
    keys = [{ ...key, role: "ingest", created_at: 1, revoked_at: null, personal: true }];
    return route.fulfill({ status: 201, json: { ...key, token } });
  });
  await page.route("**/api/me/keys/k1", route => { keys = []; return route.fulfill({ json: { revoked: true } }); });
  await page.goto("/app#/settings/people");
  const mine = page.getByRole("group", { name: "My keys" });
  await expect(page.getByText("You see the work done with your own keys. Other members cannot see yours")).toBeVisible();
  await expect(mine.getByText("You have no key yet.")).toBeVisible();
  await mine.getByLabel("Name, such as the computer it is for").fill("Laptop");
  await mine.getByLabel("Works for").selectOption("7");
  await mine.getByRole("button", { name: "Make a key" }).click();
  await expect(mine.getByLabel("Copy this key now. It is shown only once.")).toHaveValue(token);
  expect(sent).toEqual({ name: "Laptop", days: 7 });
  await mine.getByText("Claude Code, in the terminal that starts it").click();
  await expect(mine.getByText("x-agenticledger-ingest-key: " + token)).toBeVisible();
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain(token);
  await mine.getByRole("button", { name: "I have copied it, hide the key" }).click();
  await expect(page.getByText(token)).toHaveCount(0);
  await expect(page.getByRole("group", { name: "Everyone" })).toHaveCount(0);
  page.once("dialog", dialog => dialog.accept());
  await mine.getByRole("button", { name: "End key Laptop" }).click();
  await expect(mine.getByText("You have no key yet.")).toBeVisible();
});

test("an administrator removes a person and lets them back in", async ({ page }) => {
  let removed: string | null = null;
  await page.route("**/auth/status", route => route.fulfill({ json: { enabled: true, provider: "Test", login: "/auth/login" } }));
  await page.route("**/api/whoami", route => route.fulfill({ json: { auth: true, role: "admin", source: "sso",
    name: "alice@example.test", team: null, dashboard: true, projects: null, person_id: "p1", personal_keys: false } }));
  await page.route("**/api/people", route => route.fulfill({ json: [
    { id: "p1", email: "alice@example.test", name: "Alice", role: "admin", last_login_at: "2026-12-01T10:00:00+00:00", removed_at: null, active_signins: 1, active_keys: 0 },
    { id: "p2", email: "carol@example.test", name: "Carol", role: "viewer", last_login_at: "2026-12-01T10:00:00+00:00", removed_at: removed,
      active_signins: removed ? 0 : 1, active_keys: removed ? 0 : 2 },
  ] }));
  await page.route("**/api/people/p2/remove", route => { removed = "2026-12-02T10:00:00+00:00";
    return route.fulfill({ json: { person_id: "p2", signins_ended: 1, keys_ended: 2 } }); });
  await page.route("**/api/people/p2/restore", route => { removed = null;
    return route.fulfill({ json: { person_id: "p2", removed: false } }); });
  await page.goto("/app#/settings/people");
  const everyone = page.getByRole("group", { name: "Everyone" });
  await expect(page.getByText("Making your own keys is off.")).toBeVisible();
  await expect(everyone.getByRole("button", { name: "Remove alice@example.test" })).toHaveCount(0);
  page.once("dialog", dialog => dialog.accept());
  await everyone.getByRole("button", { name: "Remove carol@example.test" }).click();
  await expect(everyone.getByText("1 sign-in and 2 keys ended.")).toBeVisible();
  await expect(everyone.getByText("Invalid Date")).toHaveCount(0);
  await expect(everyone.getByText(/carol@example.test · viewer · removed .*2026/)).toBeVisible();
  await everyone.getByRole("button", { name: "Let carol@example.test back in" }).click();
  await expect(everyone.getByRole("button", { name: "Remove carol@example.test" })).toBeVisible();
});

test("agent settings are looked at first and then applied without a restart", async ({ page }) => {
  const asked: unknown[] = [];
  let agents = ["support"];
  await page.route("**/api/agents", route => route.fulfill({ json: { enabled: true, preview_only: false, can_reload: true,
    credentials: [], servers: [], agents: agents.map(id => ({ id, tools: [], handoffs: [], receives: false })) } }));
  await page.route("**/api/agents/reload", route => {
    const body = route.request().postDataJSON();
    asked.push(body);
    if (body.apply) agents = ["support", "billing"];
    return route.fulfill({ json: { mark: "m1", applied: Boolean(body.apply),
      changes: { servers: { changed: ["orders"] }, agents: { added: ["billing"] }, other: ["policy_file"] } } });
  });
  await page.goto("/app#/settings/agents");
  const file = page.getByRole("group", { name: "Settings file" });
  await expect(file.getByRole("button", { name: "Apply these changes" })).toHaveCount(0);
  await file.getByRole("button", { name: "Look for changes" }).click();
  await expect(file.getByText("Agents added: billing")).toBeVisible();
  await expect(file.getByText("Tool servers changed: orders")).toBeVisible();
  await file.getByRole("button", { name: "Apply these changes" }).click();
  await expect(file.getByRole("status")).toContainText("Applied.");
  await expect(page.getByText("Manage credentials for support")).toBeVisible();
  expect(asked).toEqual([{}, { apply: "m1" }]);
});

test("an administrator invites someone and the link is shown once", async ({ page }) => {
  const sent: unknown[] = [];
  let open: object[] = [];
  const invite = { id: "i1", who: "Dana", role: "editor", projects: ["alpha"], expires_at: 1899000000, state: "open" };
  await page.route("**/auth/status", route => route.fulfill({ json: { enabled: false, people: true, invites: true, accounts: [], provider: null, login: null } }));
  await page.route("**/api/whoami", route => route.fulfill({ json: { auth: true, role: "admin", source: "master", name: null, team: null, dashboard: true, projects: null } }));
  await page.route("**/api/people", route => route.fulfill({ json: [
    { id: "p2", email: null, name: "Sam", role: "viewer", projects: null, joined_by: "link", last_login_at: "2026-12-01T10:00:00+00:00", removed_at: null, active_signins: 1, active_keys: 0 }] }));
  await page.route("**/api/people/p2/access", route => { sent.push(route.request().postDataJSON()); return route.fulfill({ json: {} }); });
  await page.route("**/api/invites", route => {
    if (route.request().method() === "GET") return route.fulfill({ json: open });
    sent.push(route.request().postDataJSON());
    open = [invite];
    return route.fulfill({ status: 201, json: { ...invite, link: "http://ledger.test/app#join=once" } });
  });
  await page.goto("/app#/settings/people");
  const invites = page.getByRole("group", { name: "Invites" });
  await expect(invites.getByRole("button", { name: "Make an invite link" })).toBeDisabled();
  await invites.getByLabel("Their name").fill("Dana");
  await invites.getByLabel("They can").selectOption("editor");
  await invites.getByLabel(/Only these projects/).fill("alpha");
  await invites.getByRole("button", { name: "Make an invite link" }).click();
  await expect(invites.getByLabel(/Send this link to Dana only/)).toHaveValue("http://ledger.test/app#join=once");
  await invites.getByRole("button", { name: /hide the link/ }).click();
  await expect(page.locator("body")).not.toContainText("join=once");
  await expect(invites.getByText("Dana · editor · waiting")).toBeVisible();
  const everyone = page.getByRole("group", { name: "Everyone" });
  await everyone.getByRole("button", { name: "Change access of Sam" }).click();
  await everyone.getByLabel("They can").selectOption("admin");
  await everyone.getByRole("button", { name: "Save access" }).click();
  await expect(everyone.getByRole("status")).toContainText("Sam is now admin.");
  expect(sent).toEqual([{ role: "editor", who: "Dana", projects: ["alpha"] }, { role: "admin" }]);
});

test("an invite link opens a page that asks before it is used", async ({ page }) => {
  const asked: string[] = [];
  await page.route("**/auth/join", route => { asked.push("look"); return route.fulfill({ json: { who: "Dana", role: "viewer", projects: null, again: false, accounts: [] } }); });
  await page.route("**/auth/join/accept", route => { asked.push(JSON.stringify(route.request().postDataJSON())); return route.fulfill({ status: 404, json: { detail: "This link was just used. Ask for a new one." } }); });
  await page.goto("/app#join=abc_DEF-1");
  await expect(page.getByRole("heading", { name: "Join this ledger" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Join as Dana" })).toBeVisible();
  expect(asked.filter(a => a !== "look")).toEqual([]);
  await page.getByRole("button", { name: "Join as Dana" }).click();
  await expect(page.getByRole("alert")).toContainText("Ask for a new one");
  expect(asked.filter(a => a !== "look")).toEqual(['{"link":"abc_DEF-1"}']);
});
