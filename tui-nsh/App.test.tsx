import { expect, open, test } from "nsh/test";

test("renders waza nsh TUI banner, status rail, and clears composer on submit", async () => {
  const app = await open("./App.tsx");
  await app.waitFor("waza 0.0.0.2");
  await app.waitFor("█   █  ▄▀▀▄  ▀▀▀█  ▄▀▀▄");
  await app.waitFor("connecting…");
  await app.waitFor("ctx 0%");
  await app.waitFor("0 tools");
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
});
