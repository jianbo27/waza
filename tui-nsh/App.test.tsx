import { expect, open, test } from "nsh/test";

test("renders waza nsh TUI banner, status rail, and clears composer on submit", async () => {
  const app = await open("./App.tsx");
  await app.waitFor("waza 0.0.0.5");
  await app.waitFor("█   █  ▄▀▀▄  ▀▀▀█  ▄▀▀▄");
  await app.waitFor("connecting…");
  await app.waitFor("ctx 0%");
  await app.waitFor("0 saved · ~/.waza");
  await app.waitFor("/resume");
  await app.type("id:composer", "analyze any yarn /sandbox net on");
  expect(app.value("id:composer")).toBe("analyze any yarn /sandbox net on");
  await app.submit("id:composer");
  expect(app.value("id:composer")).toBe("");
  await app.type("id:composer", "follow up");
  expect(app.value("id:composer")).toBe("follow up");
  await app.submit("id:composer");
  expect(app.value("id:composer")).toBe("");
  // Exact subcommand like `/sandbox on` must submit directly rather than completing to `/sandbox net on`.
  await app.type("id:composer", "/sandbox on");
  expect(app.value("id:composer")).toBe("/sandbox on");
  await app.submit("id:composer");
  expect(app.value("id:composer")).toBe("");
  // Repeated Up arrow must walk past slash commands in history instead of getting trapped in slash completions.
  await app.keyboard.press("up");
  expect(app.value("id:composer")).toBe("/sandbox on");
  await app.keyboard.press("up");
  expect(app.value("id:composer")).toBe("follow up");
  await app.keyboard.press("up");
  expect(app.value("id:composer")).toBe("analyze any yarn /sandbox net on");
  await app.keyboard.press("down");
  expect(app.value("id:composer")).toBe("follow up");
  await app.keyboard.press("down");
  expect(app.value("id:composer")).toBe("/sandbox on");
  await app.keyboard.press("down");
  expect(app.value("id:composer")).toBe("");
  // Unsent draft must survive Up -> Down history cycling and Ctrl-U must clear the line.
  await app.type("id:composer", "work in progress");
  await app.keyboard.press("up");
  expect(app.value("id:composer")).toBe("/sandbox on");
  await app.keyboard.press("down");
  expect(app.value("id:composer")).toBe("work in progress");
  await app.keyboard.press("ctrl+u");
  expect(app.value("id:composer")).toBe("");
  // Floating slash completion popup: /sandbox -> Up/Down/Tab/Esc
  await app.type("id:composer", "/sandbox ");
  await app.waitFor("/sandbox e2b");
  await app.keyboard.press("escape");
  await app.keyboard.press("ctrl+u");
  await app.type("id:composer", "/sandbox ");
  await app.waitFor("/sandbox e2b");
  await app.keyboard.press("up");
  await app.keyboard.press("tab");
  expect(app.value("id:composer")).toBe("/sandbox off");
  await app.keyboard.press("ctrl+u");
  await app.type("id:composer", "/sandbox ");
  await app.waitFor("/sandbox e2b");
  await app.keyboard.press("down");
  await app.keyboard.press("tab");
  expect(app.value("id:composer")).toBe("/sandbox daytona");
  await app.keyboard.press("ctrl+u");
  // Ctrl-R opens HistoryModal, Down+Enter selects "follow up", and Up right after recalls latest history cleanly.
  await app.keyboard.press("ctrl+r");
  await app.waitFor("History search ›");
  await app.keyboard.press("escape");
  await app.keyboard.press("ctrl+r");
  await app.waitFor("History search ›");
  await app.keyboard.press("down");
  await app.keyboard.press("enter");
  expect(app.value("id:composer")).toBe("follow up");
  await app.keyboard.press("up");
  expect(app.value("id:composer")).toBe("/sandbox on");
  // Ctrl+D must NOT exit while draft text is present; Ctrl+J inserts a newline cleanly.
  await app.keyboard.press("ctrl+d");
  expect(app.value("id:composer")).toBe("/sandbox on");
  await app.keyboard.press("ctrl+u");
  await app.type("id:composer", "line1");
  await app.keyboard.press("ctrl+j");
  await app.type("id:composer", "line2");
  expect(app.value("id:composer")).toBe("line1\nline2");
  await app.keyboard.press("ctrl+u");
  // Single-Enter execution on incomplete instant slash command clears composer immediately.
  await app.type("id:composer", "/hel");
  await app.waitFor("/help");
  await app.submit("id:composer");
  expect(app.value("id:composer")).toBe("");
  // Typing a URL while in no-net sandbox surfaces the inline enable-net strip.
  await app.type("id:composer", "check https://github.com/jianbo27/waza");
  await app.waitFor("enable net");
  await app.keyboard.press("ctrl+u");
});

// Server frames reach the TUI as nsh/host events in headless tests (App.tsx listens for "frame").
const STATUS = {
  version: "0.0.0.5",
  model: "anthropic/claude-opus-4-5",
  effort: "high",
  ctxPct: 3,
  tools: 0,
  toolsHome: "~/.waza",
  sandbox: "sandbox",
  sandboxDesc: "sandboxed · no network",
  sandboxed: true,
  sandboxNet: false,
  permission: "ask",
  themeLabel: "Graphite Cyan",
};

test("approval keys ignore type-ahead until armed, and typed text stays in the draft", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  await app.host.send("frame", { type: "init", status: STATUS, commands: [], dynamicSubs: {} });
  await app.host.send("frame", { type: "busy", busy: true });
  await app.type("id:composer", "ple");
  await app.host.send("frame", {
    type: "confirm_req",
    reqId: "r1",
    index: 1,
    code: "import shutil; shutil.rmtree('build')",
    folded: true,
  });
  await app.waitFor("Approve py #1 (1L)");
  await app.waitFor("keys arm after a pause in typing · typed text stays in your draft");
  // The user keeps typing (and hits Enter/Esc) before seeing the modal: nothing is answered.
  for (const key of ["a", "s", "e", "return", "y", "escape", "n", "shift+a", "backspace"]) {
    await app.keyboard.press(key);
    await app.wait(100);
  }
  expect(app.shows("Approve py #1 (1L)")).toBe(true);
  // Once typing pauses the keys arm; a bare `a` is not "auto session" and only goes to the draft (and disarms).
  await app.wait(600);
  expect(app.shows("keys arm after a pause in typing · typed text stays in your draft")).toBe(false);
  await app.keyboard.press("a");
  expect(app.shows("Approve py #1 (1L)")).toBe(true);
  await app.wait(600);
  await app.keyboard.press("shift+a");
  expect(app.shows("Approve py #1 (1L)")).toBe(false);
  expect(app.value("id:composer")).toBe("pleaseyna");
});

test("long approval code scrolls from the keyboard and says how much is left", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  await app.host.send("frame", { type: "init", status: STATUS, commands: [], dynamicSubs: {} });
  const code = Array.from({ length: 40 }, (_, i) => `print('line ${i + 1}')`).join("\n");
  await app.host.send("frame", { type: "confirm_req", reqId: "r2", index: 3, code, folded: false });
  await app.waitFor("Approve py #3 (40L)");
  const more = () => app.texts().find((t) => t.endsWith("more lines · pgdn / ↓ to scroll")) || "";
  const before = Number(more().split(" ")[1]);
  expect(before).toBeGreaterThan(0);
  await app.keyboard.press("pagedown");
  expect(Number(more().split(" ")[1])).toBeLessThan(before);
  await app.keyboard.press("end");
  expect(more()).toBe("");
  // Collapsing and re-expanding via ctrl+o remounts <Scroll> at y=0 and restores the more-lines hint.
  await app.keyboard.press("ctrl+o");
  await app.keyboard.press("ctrl+o");
  expect(Number(more().split(" ")[1])).toBeGreaterThan(0);
  await app.keyboard.press("escape");
  await app.wait(600);
  await app.keyboard.press("escape");
  expect(app.shows("Approve py #3 (40L)")).toBe(false);
});

test("URL hint stays off when the sandbox label says it has network", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  // Just after leaving bypass the host reports the saved policy: "sandbox + net".
  await app.host.send("frame", {
    type: "init",
    status: { ...STATUS, sandbox: "sandbox + net", sandboxDesc: "sandboxed · workspace + tools · network allowed" },
    commands: [],
    dynamicSubs: {},
  });
  await app.waitFor("● sandbox + net");
  await app.type("id:composer", "check https://example.com/x");
  await app.wait(50);
  expect(app.shows("enable net")).toBe(false);
});

test("hydrate shows how many entries the host left out", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  const items = Array.from({ length: 5 }, (_, i) => ({ kind: "say", text: `kept ${i}` }));
  await app.host.send("frame", { type: "hydrate", items, omitted: 300, status: STATUS });
  await app.waitFor("kept 4");
  expect(app.shows("… 300 earlier entries omitted")).toBe(true);
});

test("header shows goal round badge and /model completes reasoning effort after model spec", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  await app.host.send("frame", {
    type: "init",
    status: { ...STATUS, goalActive: true, goalRound: 2 },
    commands: [{ cmd: "/model", help: "switch model or effort" }],
    dynamicSubs: { "/model": [["anthropic/claude-opus-4-5", ""]] },
  });
  await app.waitFor("· goal r2 ×");
  await app.type("id:composer", "/model anthropic/claude-opus-4-5 ");
  await app.waitFor("/model anthropic/claude-opus-4-5 high");
  await app.keyboard.press("tab");
  expect(app.value("id:composer")).toContain("/model anthropic/claude-opus-4-5 ");
});

test("mid-stream say/dim/warn frames do not duplicate or orphan streamed text", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  await app.host.send("frame", { type: "init", status: STATUS, commands: [], dynamicSubs: {} });
  await app.host.send("frame", { type: "busy", busy: true });
  await app.host.send("frame", { type: "stream", text: "PARTIALONE" });
  await app.waitFor("PARTIALONE");
  await app.host.send("frame", { type: "say", text: "NOTEX" });
  await app.host.send("frame", { type: "dim", text: "DIMNOTE" });
  await app.host.send("frame", { type: "warn", text: "WARNNOTE" });
  await app.host.send("frame", { type: "stream", text: " MORETWO" });
  await app.waitFor("PARTIALONE MORETWO");
  await app.host.send("frame", { type: "answer", text: "PARTIALONE MORETWO" });
  await app.host.send("frame", { type: "busy", busy: false });
  const texts = app.texts();
  expect(texts.filter((t) => t.includes("PARTIALONE"))).toEqual(["PARTIALONE MORETWO"]);
  expect(texts).toContain("NOTEX");
  expect(texts).toContain("DIMNOTE");
  expect(texts).toContain("WARNNOTE");
  expect(app.shows("copy")).toBe(true);
});

test("mid-stream interjections stay clean across action, stream_clear, interrupt, and working transitions", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  await app.host.send("frame", { type: "init", status: STATUS, commands: [], dynamicSubs: {} });
  // 1) Stream prose -> working verb switch -> resumed stream -> interjected dim -> action
  await app.host.send("frame", { type: "busy", busy: true });
  await app.host.send("frame", { type: "stream", text: "Checking files" });
  await app.host.send("frame", { type: "working", verb: "Thinking", detail: "reasoning · 200 chars" });
  await app.waitFor("Thinking");
  await app.host.send("frame", { type: "stream", text: " now." });
  await app.waitFor("Streaming");
  await app.host.send("frame", { type: "dim", text: "MID_DIM" });
  await app.host.send("frame", {
    type: "action",
    id: 1,
    prose: "Checking files now.",
    code: "print('hi')",
    preview: "print('hi')",
    lines: 1,
    folded: true,
  });
  await app.waitFor("py #1");
  expect(app.texts().filter((t) => t.includes("Checking files"))).toEqual(["Checking files now."]);
  expect(app.shows("MID_DIM")).toBe(true);

  // 2) Stream -> interjected warn -> stream_clear removes draft and keeps warning
  await app.host.send("frame", { type: "stream", text: "RETRY_DRAFT" });
  await app.waitFor("RETRY_DRAFT");
  await app.host.send("frame", { type: "warn", text: "RETRY_WARN" });
  await app.host.send("frame", { type: "stream_clear" });
  expect(app.texts().filter((t) => t.includes("RETRY_DRAFT"))).toEqual([]);
  expect(app.shows("RETRY_WARN")).toBe(true);

  // 3) Stream -> interjected say -> busy:false (interrupt) preserves partial once as note
  await app.host.send("frame", { type: "stream", text: "CUT_SHORT" });
  await app.waitFor("CUT_SHORT");
  await app.host.send("frame", { type: "say", text: "MID_SAY" });
  await app.host.send("frame", { type: "busy", busy: false });
  expect(app.texts().filter((t) => t.includes("CUT_SHORT"))).toEqual(["CUT_SHORT"]);
  expect(app.shows("MID_SAY")).toBe(true);
});

test("streaming deltas stay O(1) with prior history and duplicate status frames do zero work", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  const prior = Array.from({ length: 30 }, (_, i) => ({ kind: i % 2 ? "answer" : "user", text: `item ${i}` }));
  await app.host.send("frame", { type: "hydrate", items: prior, omitted: 0, status: STATUS });
  await app.host.send("frame", { type: "busy", busy: true });
  await app.host.send("frame", { type: "stream", text: "Hello" });

  // Identical status frame must be a strict no-op.
  const beforeDup = app.workCounts();
  await app.host.send("frame", { type: "status", ...STATUS });
  const afterDup = app.workCounts();
  expect(afterDup.ops - beforeDup.ops).toBe(0);
  expect(afterDup.commits - beforeDup.commits).toBe(0);
  expect(afterDup.mountItems - beforeDup.mountItems).toBe(0);

  // Streaming deltas stay O(1) regardless of existing timeline items (no list rebuild or TextView remount).
  const beforeStream = app.workCounts();
  for (let i = 1; i <= 5; i++) {
    await app.host.send("frame", { type: "stream", text: ` w${i}` });
  }
  const afterStream = app.workCounts();
  expect(afterStream.commits - beforeStream.commits).toBe(5);
  expect(afterStream.ops - beforeStream.ops).toBeLessThanOrEqual(12);
  expect(afterStream.textMeasures - beforeStream.textMeasures).toBe(5);

  // Same-width ctxPct tick updates only the status rail with zero layout invalidation.
  await app.host.send("frame", { type: "status", ...STATUS, ctxPct: 42 });
  const beforeTick = app.workCounts();
  await app.host.send("frame", { type: "status", ...STATUS, ctxPct: 43 });
  const afterTick = app.workCounts();
  expect(afterTick.ops - beforeTick.ops).toBe(1);
  expect(afterTick.commits - beforeTick.commits).toBe(1);
  expect(afterTick.layouts - beforeTick.layouts).toBe(0);
  expect(app.shows("ctx 43%")).toBe(true);

  // Mid-stream interjection keeps subsequent stream deltas O(1) and finalizes in a single commit.
  await app.host.send("frame", { type: "say", text: "MID_STATUS" });
  const beforePostMid = app.workCounts();
  await app.host.send("frame", { type: "stream", text: " end" });
  const afterPostMid = app.workCounts();
  expect(afterPostMid.commits - beforePostMid.commits).toBe(1);
  expect(afterPostMid.ops - beforePostMid.ops).toBeLessThanOrEqual(3);

  const full = "Hello w1 w2 w3 w4 w5 end";
  const beforeFinalize = app.workCounts();
  await app.host.send("frame", { type: "answer", text: full });
  const afterFinalize = app.workCounts();
  expect(afterFinalize.commits - beforeFinalize.commits).toBe(1);
  await app.host.send("frame", { type: "busy", busy: false });
  expect(app.texts().filter((t) => t.includes("w5"))).toEqual([full]);
  expect(app.shows("MID_STATUS")).toBe(true);
});

test("approval bar displays risk summary and supports armed feedback guidance without hotkey collision", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {} });
  await app.host.send("frame", { type: "init", status: STATUS, commands: [], dynamicSubs: {} });
  await app.host.send("frame", {
    type: "confirm_req",
    reqId: "r-fb",
    index: 2,
    code: "sh('rm -rf build')",
    folded: true,
    risk: { level: "high", tags: ["runs shell", "destructive"], summary: 'sh("rm -rf build")' },
  });
  await app.waitFor("Approve py #2 (1L)");
  await app.waitFor('· sh("rm -rf build")');
  await app.waitFor("[f] guide");
  // Wait for keys to arm, press `f` to enter feedback input, then Esc to back out cleanly.
  await app.wait(600);
  await app.keyboard.press("f");
  await app.waitFor("tell waza what to do instead · enter send · esc back");
  await app.keyboard.press("escape");
  await app.waitFor("[y] run");
  // Enter feedback mode again and type text containing y/n/a/f — hotkeys must NOT fire!
  await app.keyboard.press("f");
  await app.type("id:confirm-feedback", "no, keep build and only run tests");
  expect(app.value("id:confirm-feedback")).toBe("no, keep build and only run tests");
  expect(app.shows("Approve py #2 (1L)")).toBe(true);
  await app.submit("id:confirm-feedback");
  expect(app.shows("Approve py #2 (1L)")).toBe(false);
});

test("busy composer shows steering strip, live step progress, and set_draft restores prompt on undo", async () => {
  const app = await open("./App.tsx", { host: {}, clock: {}, width: 800 });
  await app.host.send("frame", { type: "init", status: STATUS, commands: [], dynamicSubs: {} });
  await app.host.send("frame", { type: "user", text: "fix auth bug" });
  await app.host.send("frame", { type: "busy", busy: true });
  await app.host.send("frame", { type: "working", verb: "Running · step 3", detail: "pytest -q · 12 passed" });
  await app.waitFor("Running · step 3");
  await app.waitFor("pytest -q · 12 passed");
  await app.waitFor("enter steer");
  // Submit a steering prompt while busy.
  await app.type("id:composer", "check rpc.py instead");
  await app.submit("id:composer");
  await app.waitFor("↳ steering (1): check rpc.py instead");
  await app.host.send("frame", { type: "queue_pop" });
  await app.host.send("frame", { type: "user", text: "↳ check rpc.py instead" });
  await app.host.send("frame", { type: "answer", text: "Fixed rpc.py." });
  await app.host.send("frame", { type: "busy", busy: false });
  expect(app.shows("↳ steering")).toBe(false);
  // Idle double-Esc hints undo-to-draft; server `set_draft` puts undone prompt back into composer.
  await app.keyboard.press("escape");
  await app.waitFor("press esc again to edit last prompt (undo)");
  await app.keyboard.press("escape");
  expect(app.shows("press esc again to edit last prompt (undo)")).toBe(false);
  await app.host.send("frame", { type: "set_draft", text: "fix auth bug" });
  expect(app.value("id:composer")).toBe("fix auth bug");
});
