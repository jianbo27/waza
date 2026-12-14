import { expect, open, test } from "nsh/test";

test("renders waza nsh TUI banner, status rail, and clears composer on submit", async () => {
  const app = await open("./App.tsx");
  await app.waitFor("waza 0.0.0.3");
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
  version: "0.0.0.3",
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
