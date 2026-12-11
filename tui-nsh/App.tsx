// waza TUI frontend built on longbridge/nsh.
// Connects over loopback WebSocket (WAZA_TUI_WS) to Python's RpcUi bridge.
import { batch, cleanup, Clipboard, computed, effect, keymap, List, mount, signal, Text, View } from "nsh";
import type { InputRef, ListRef, Signal } from "nsh";
import { Button, Input, TextView } from "nsh/base";
import type { TextViewStyles } from "nsh/base";
import process from "process";

type Palette = {
  mode: string;
  accent: string;
  success: string;
  warn: string;
  alert: string;
  text: string;
  dim: string;
  faint: string;
  surface: string;
  border: string;
  userBg: string;
  selBg: string;
};

const DEFAULT_PALETTE: Palette = {
  mode: "dark",
  accent: "#22d3ee",
  success: "#4ade80",
  warn: "#facc15",
  alert: "#f87a7a",
  text: "#e6edf3",
  dim: "#adb7c4",
  faint: "#858f9c",
  surface: "#181b20",
  border: "#3f4856",
  userBg: "#21262e",
  selBg: "#2c3340",
};

function pageBg(p: Palette): string {
  // High-contrast opaque page anchor for nsh-tui-host:
  // - On the root <View>, nsh treats an opaque backgroundColor as `page = true` (renders Color::Reset / 49m, no fill).
  // - On a 1-row input group <View> with a border edge, matching the root color gives Surface::None (49m) while
  //   still setting `layer.field_group = true`, suppressing BOTH NO-OSC11 `48;5;8m` slate bars AND OSC11 `focus_band`.
  return p.mode === "light" ? "#ffffff" : "#0d0f14";
}

function buildMdStyles(p: Palette): TextViewStyles {
  const strongColor = p.mode === "light" ? "#000000" : "#ffffff";
  return {
    root: { color: p.text },
    heading1: { color: p.accent, fontWeight: "bold" },
    heading2: { color: p.accent, fontWeight: "bold" },
    heading3: { color: strongColor, fontWeight: "bold" },
    strong: { color: strongColor, fontWeight: "bold" },
    code: { color: p.accent, backgroundColor: p.surface },
    codeBlock: { backgroundColor: pageBg(p) },
    blockquote: { color: p.dim, borderLeftColor: p.accent },
    listMarker: { color: p.accent },
    link: { color: p.accent, textDecorationLine: "underline" },
    rule: { borderColor: p.border },
    tableGrid: { borderColor: p.border },
    tableHeaderCell: { color: p.accent, fontWeight: "bold" },
  };
}

const BRAILLE_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"] as const;
const RULE_LINE = "─".repeat(400);

function shortPath(raw: string): string {
  if (!raw) return "";
  return raw.replace(/^\/(?:Users|home)\/[^/]+/, "~");
}

// Isolated streaming answer view: mounted once when streamActive flips true so Rust <TextView options={{ streaming: true }} />
// receives incremental markdown updates in-place instead of destroying & remounting host views on every 33ms flush.
function StreamingAnswer(props: {
  text: () => string;
  palette: () => Palette;
  mdStyles: () => TextViewStyles;
}) {
  return (
    <View style={{ flexDirection: "column", paddingTop: 16, paddingRight: 16 }}>
      <View style={{ flexDirection: "row", gap: 8 }}>
        <Text style={{ color: props.palette().accent, fontWeight: "bold", flexShrink: 0 }}>●</Text>
        <View style={{ flex: 1 }}>
          <TextView markdown={props.text()} options={{ streaming: true }} styles={props.mdStyles()} />
        </View>
      </View>
    </View>
  );
}

// Isolated working strip: single-node Braille spinner stays mounted smoothly across Thinking -> Running -> Streaming.
function WorkingStrip(props: {
  frame: () => number;
  palette: () => Palette;
  verb: () => string;
  detail: () => string;
  elapsed: () => number;
  onStop: () => void;
}) {
  return (
    <View style={{ flexDirection: "row", gap: 8, paddingHorizontal: 8, flexShrink: 0 }}>
      <Text style={{ color: props.palette().accent, fontWeight: "bold", flexShrink: 0 }}>
        {() => BRAILLE_FRAMES[props.frame() % BRAILLE_FRAMES.length]}
      </Text>
      <Text style={{ color: props.palette().text, fontWeight: "bold", flexShrink: 0 }}>
        {() => props.verb() || "Streaming"}
      </Text>
      <Text style={{ color: props.palette().dim, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
        {() => {
          const detail = props.detail();
          if (detail) return detail;
          const verb = props.verb();
          if ((verb === "Thinking" || verb === "Working") && props.elapsed() >= 3) {
            return "waiting for first token…";
          }
          return "";
        }}
      </Text>
      <Text style={{ color: props.palette().faint, flexShrink: 0 }}>{() => `${props.elapsed()}s`}</Text>
      <Button
        testID="working-stop-btn"
        onPress={props.onStop}
        hoverStyle={{ backgroundColor: props.palette().selBg }}
        activeStyle={{ backgroundColor: props.palette().surface }}
      >
        <Text style={{ color: props.palette().warn, flexShrink: 0 }}>esc stop</Text>
      </Button>
    </View>
  );
}

type Status = {
  version: string;
  model: string;
  effort: string;
  ctxPct: number;
  tools: number;
  toolsHome: string;
  sandbox: string;
  sandboxDesc: string;
  sandboxed: boolean;
  permission: string;
  themeLabel: string;
  cwd?: string;
  updateLatest?: string;
};

const RENDERED_STATUS_KEYS: readonly (keyof Status)[] = [
  "version",
  "model",
  "effort",
  "ctxPct",
  "tools",
  "toolsHome",
  "sandbox",
  "sandboxDesc",
  "sandboxed",
  "permission",
  "themeLabel",
  "cwd",
  "updateLatest",
];

type RecentSession = {
  id: string;
  title: string;
  age: string;
};

type TimelineItem =
  | { id: string; kind: "user" | "say" | "dim" | "warn" | "note" | "made" | "footer"; text: string }
  | { id: string; kind: "output"; preview: string; full: string; extraLines: number; expanded: Signal<boolean> }
  | { id: string; kind: "sandbox_net_hint"; text: string; acted: Signal<boolean> }
  | { id: string; kind: "answer"; answerId: number; text: string; copied: Signal<boolean>; isLatest: Signal<boolean> }
  | { id: string; kind: "diff"; text: string; fenced?: string; copied: Signal<boolean> }
  | {
      id: string;
      kind: "action";
      blockId: number;
      prose: string;
      code: string;
      fenced?: string;
      preview: string;
      lines: number;
      open: Signal<boolean>;
      copied: Signal<boolean>;
      isLatest: Signal<boolean>;
    };

type CmdEntry = { cmd: string; low: string; help: string; helpLow: string };
type FileEntry = { rel: string; low: string };

type PickOpt = {
  title: string;
  value: unknown;
  group: string;
  mark: string;
  note: string;
  hint?: string;
  palette?: Palette | null;
  levels: string[] | null;
  level: string | null;
};

type PickReq = {
  reqId: string;
  label: string;
  options: PickOpt[];
  current: unknown;
  hint: string;
  keys: Record<string, string>;
};
type ConfirmReq = { reqId: string; index: number; code: string; folded: boolean };
type LineReq = { reqId: string; prompt: string; secret: boolean };

const STATIC_SUBCOMMANDS: Record<string, [string, string][]> = {
  "/sandbox": [
    ["e2b", "switch to remote E2B cloud microVM sandbox"],
    ["daytona", "switch to remote Daytona cloud workspace sandbox"],
    ["sync", "upload workspace files into active cloud sandbox"],
    ["pull", "download a file from active cloud sandbox"],
    ["net on", "enable local OS sandbox with network access"],
    ["net off", "enable local OS sandbox without network access"],
    ["on", "enable local OS sandbox"],
    ["off", "disable sandbox (full host access)"],
  ],
  "/permission": [
    ["ask", "ask before each code block"],
    ["auto", "run without asking (keeps sandbox)"],
    ["bypass", "bypass prompts and OS sandbox"],
  ],
  "/permissions": [
    ["ask", "ask before each code block"],
    ["auto", "run without asking (keeps sandbox)"],
    ["bypass", "bypass prompts and OS sandbox"],
  ],
  "/code": [
    ["fold", "collapse Python blocks while running"],
    ["expand", "show full Python blocks while running"],
    ["list", "pick any previous Python block to view"],
  ],
  "/goal": [["clear", "drop the active goal"]],
  "/resume": [["last", "resume the most recent saved session"]],
  "/jobs": [["cancel all", "cancel all running background REPL jobs"]],
  "/import": [
    ["claude", "import a Claude Code session"],
    ["codex", "import a Codex CLI session"],
    ["last", "import most recent Claude/Codex session"],
  ],
  "/learn": [
    ["now", "extract a tested tool from recent work"],
    ["auto on", "enable automatic post-task tool reflection"],
    ["auto off", "only run tool reflection on /learn"],
  ],
  "/copy": [
    ["answer", "copy the latest answer to clipboard"],
    ["code", "copy the latest Python block to clipboard"],
  ],
  "/share": [
    ["answer", "copy shareable Q&A Markdown card to clipboard"],
    ["html", "export standalone dark/light HTML report"],
    ["gist", "publish secret GitHub Gist and copy URL"],
  ],
  "/pin": [
    ["list", "list pinned session notes"],
    ["clear", "remove all pinned notes"],
  ],
  "/rewind": [["--files", "also restore tracked git files from checkpoint"]],
  "/test": [["--fix", "run tests and ask waza to fix failures automatically"]],
  "/diff": [
    ["--stat", "compact git diff summary"],
    ["--cached", "staged changes"],
  ],
  "/tools": [
    ["show", "print a saved tool's source and tests"],
    ["test", "run fresh-namespace tests for one or all saved tools"],
    ["rm", "retire a saved tool"],
    ["export", "export a saved tool to a portable .py file"],
    ["import", "verify a .py tool in the sandbox and keep it"],
  ],
  "/plan": [
    ["go", "execute the active approved plan"],
    ["clear", "drop the active plan"],
  ],
  "/review": [
    ["--staged", "review staged git changes only"],
    ["HEAD~1", "review changes since previous commit"],
  ],
  "/commit": [
    ["-a", "include tracked modifications when drafting and committing"],
    ["--all", "include tracked modifications when drafting and committing"],
  ],
  "/init": [
    ["WAZA.md", "generate project instructions in WAZA.md"],
    ["AGENTS.md", "generate project instructions in AGENTS.md"],
    ["--force", "overwrite an existing instructions file"],
  ],
  "/update": [
    ["check", "check latest release without installing"],
    ["now", "check and upgrade immediately"],
  ],
};

function mapKeyName(raw: string): string {
  const low = raw.toLowerCase();
  if (low.startsWith("c-") && low.length === 3) return `ctrl+${low[2]}`;
  return low;
}

function samePalette(a: Palette, b: Palette): boolean {
  return (
    a.mode === b.mode &&
    a.accent === b.accent &&
    a.success === b.success &&
    a.warn === b.warn &&
    a.alert === b.alert &&
    a.text === b.text &&
    a.dim === b.dim &&
    a.faint === b.faint &&
    a.surface === b.surface &&
    a.border === b.border &&
    a.userBg === b.userBg &&
    a.selBg === b.selBg
  );
}

function compactModelLabel(raw: string): string {
  if (raw.length <= 22) return raw;
  const slash = raw.indexOf("/");
  if (slash > 0 && raw.length - slash - 1 >= 6) {
    const prov = raw.slice(0, slash);
    if (prov === "anthropic" || prov === "openai") {
      const rest = raw.slice(slash + 1);
      return rest.length > 24 ? `${rest.slice(0, 23)}…` : rest;
    }
  }
  return `${raw.slice(0, 21)}…`;
}

function fencedMarkdown(lang: string, body: string): string {
  let run = 3;
  let cur = 0;
  for (let i = 0; i < body.length; i++) {
    if (body.charCodeAt(i) === 96) {
      cur++;
      if (cur >= run) run = cur + 1;
    } else {
      cur = 0;
    }
  }
  const fence = "`".repeat(run);
  return `${fence}${lang}\n${body}\n${fence}`;
}

function formatOutputRail(raw: string): { preview: string; full: string; extraLines: number } {
  const lines = raw.split("\n");
  const render = (arr: string[]) => arr.map((ln, idx) => (idx === 0 ? `⎿ ${ln}` : `│ ${ln}`)).join("\n");
  const full = render(lines);
  if (lines.length <= 16) {
    return { preview: full, full, extraLines: 0 };
  }
  return { preview: render(lines.slice(0, 16)), full, extraLines: lines.length - 16 };
}

const WELCOME_QUICK_ACTIONS: readonly string[] = ["/resume", "/model", "/skills", "/theme", "/help"];

function WorkbenchBanner(props: {
  status: () => Status;
  palette: () => Palette;
  recentSession: () => RecentSession | null;
  onRunCmd: (cmd: string) => void;
}) {
  return (
    <View style={{ flexDirection: "column", paddingTop: 32, paddingHorizontal: 16, gap: 16 }}>
      <View style={{ flexDirection: "column", gap: 0 }}>
        <View style={{ flexDirection: "row", gap: 24 }}>
          <Text style={{ fontWeight: "bold", color: props.palette().accent, flexShrink: 0 }}>█   █  ▄▀▀▄  ▀▀▀█  ▄▀▀▄</Text>
          <Text style={{ color: props.palette().text, fontWeight: "bold", numberOfLines: 1 }}>python-first coding agent</Text>
        </View>
        <View style={{ flexDirection: "row", gap: 24 }}>
          <Text style={{ fontWeight: "bold", color: props.palette().accent, flexShrink: 0 }}>█ █ █  █▄▄█   ▄▀   █▄▄█</Text>
          <Text style={{ color: props.palette().faint, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
            {() => shortPath(props.status().cwd || "") || "~/.waza"}
          </Text>
        </View>
        <View style={{ flexDirection: "row", gap: 24 }}>
          <Text style={{ fontWeight: "bold", color: props.palette().accent, flexShrink: 0 }}>▀▄▀▄▀  █  █  █▄▄▄  █  █</Text>
          <Text style={{ color: props.palette().faint, numberOfLines: 1 }}>!shell · /py · @file</Text>
        </View>
      </View>

      <View style={{ flexDirection: "column", gap: 0 }}>
        <View style={{ flexDirection: "row", gap: 16 }}>
          <Text style={{ color: props.palette().faint, width: 72, flexShrink: 0 }}>model</Text>
          <Button
            onPress={() => props.onRunCmd("/model")}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
            style={{ flex: 1, minWidth: 0 }}
          >
            <Text style={{ color: props.palette().text, fontWeight: "bold", numberOfLines: 1, textOverflow: "ellipsis" }}>
              {() => {
                const s = props.status();
                return `${s.model}${s.effort ? ` · ${s.effort}` : ""}`;
              }}
            </Text>
          </Button>
        </View>
        <View style={{ flexDirection: "row", gap: 16 }}>
          <Text style={{ color: props.palette().faint, width: 72, flexShrink: 0 }}>sandbox</Text>
          <Button
            onPress={() => props.onRunCmd("/sandbox")}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
            style={{ flex: 1, minWidth: 0 }}
          >
            <Text
              style={{
                color: props.status().sandboxed ? props.palette().success : props.palette().warn,
                numberOfLines: 1,
                textOverflow: "ellipsis",
              }}
            >
              {() => {
                const s = props.status();
                return `${s.sandboxed ? "●" : "○"} ${s.sandboxDesc || s.sandbox}`;
              }}
            </Text>
          </Button>
        </View>
        <View style={{ flexDirection: "row", gap: 16 }}>
          <Text style={{ color: props.palette().faint, width: 72, flexShrink: 0 }}>tools</Text>
          <Button
            onPress={() => props.onRunCmd("/tools")}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
            style={{ flex: 1, minWidth: 0 }}
          >
            <Text style={{ color: props.palette().dim, numberOfLines: 1, textOverflow: "ellipsis" }}>
              {() => {
                const s = props.status();
                return `${s.tools} saved · ${s.toolsHome || "~/.waza"}`;
              }}
            </Text>
          </Button>
        </View>
      </View>

      {() => {
        const rec = props.recentSession();
        if (!rec) return null;
        const p = props.palette();
        return (
          <Button
            testID="welcome-resume-btn"
            onPress={() => props.onRunCmd(`/resume ${rec.id}`)}
            hoverStyle={{ backgroundColor: p.selBg }}
            activeStyle={{ backgroundColor: p.userBg }}
          >
            <View style={{ flexDirection: "row", gap: 16 }}>
              <Text style={{ color: p.accent, fontWeight: "bold", width: 72, flexShrink: 0 }}>↺ resume</Text>
              <Text style={{ color: p.dim, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
                {`${rec.title} · ${rec.age}`}
              </Text>
            </View>
          </Button>
        );
      }}

      {() => {
        const s = props.status();
        if (!s.updateLatest) return null;
        const p = props.palette();
        return (
          <Button
            testID="welcome-update-btn"
            onPress={() => props.onRunCmd("/update")}
            hoverStyle={{ backgroundColor: p.selBg }}
            activeStyle={{ backgroundColor: p.userBg }}
          >
            <View style={{ flexDirection: "row", gap: 16 }}>
              <Text style={{ color: p.warn, fontWeight: "bold", width: 72, flexShrink: 0 }}>↑ update</Text>
              <Text style={{ color: p.text, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
                {`waza ${s.version} → ${s.updateLatest} · run /update`}
              </Text>
            </View>
          </Button>
        );
      }}

      <View style={{ flexDirection: "row", gap: 24, overflow: "hidden" }}>
        {WELCOME_QUICK_ACTIONS.map((cmd) => (
          <Button
            onPress={() => props.onRunCmd(cmd)}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
            activeStyle={{ backgroundColor: props.palette().surface }}
          >
            <Text style={{ color: props.palette().faint, flexShrink: 0 }}>{cmd}</Text>
          </Button>
        ))}
      </View>
    </View>
  );
}

function TimelineRow(props: {
  item: () => TimelineItem;
  palette: () => Palette;
  mdStyles: () => TextViewStyles;
  onToggle: (openSig: Signal<boolean>) => void;
  onCopy: (text: string, copiedSig: Signal<boolean>, label: string) => void;
  onRetry: () => void;
  onEnableNetRetry: (actedSig: Signal<boolean>) => void;
}) {
  return (
    <View style={{ paddingRight: 16 }}>
      {() => {
        const it = props.item();
        const p = props.palette();
        if (it.kind === "user") {
          return (
            <View style={{ paddingTop: 16 }}>
              <View
                style={{
                  flexDirection: "row",
                  gap: 8,
                  paddingRight: 8,
                }}
              >
                <Text style={{ fontWeight: "bold", color: p.accent, flexShrink: 0 }}>▎</Text>
                <Text style={{ color: p.mode === "light" ? "#000000" : "#ffffff", fontWeight: "bold", flex: 1, userSelect: "text" }}>
                  {it.text}
                </Text>
              </View>
            </View>
          );
        }
        if (it.kind === "answer") {
          const mds = props.mdStyles();
          return (
            <View style={{ flexDirection: "column", paddingTop: 16 }}>
              <View style={{ flexDirection: "row", gap: 8 }}>
                <Text style={{ color: p.accent, fontWeight: "bold", flexShrink: 0 }}>●</Text>
                <View style={{ flex: 1, userSelect: "text" }}>
                  <TextView markdown={it.text} styles={mds} />
                </View>
              </View>
              <View style={{ flexDirection: "row", gap: 8 }}>
                <View style={{ width: 8, flexShrink: 0 }} />
                <View style={{ flexDirection: "row", gap: 8 }}>
                  <Button
                    testID={`copy-answer-${it.answerId}`}
                    onPress={() => props.onCopy(it.text, it.copied, "answer")}
                    hoverStyle={{ backgroundColor: p.surface }}
                    activeStyle={{ backgroundColor: p.selBg }}
                  >
                    {() => {
                      const isCopied = it.copied();
                      return (
                        <Text style={{ color: isCopied ? p.success : p.faint, fontWeight: isCopied ? "bold" : "normal" }}>
                          {isCopied ? "✓ copied" : "copy"}
                        </Text>
                      );
                    }}
                  </Button>
                  {() =>
                    it.isLatest() ? (
                      <View style={{ flexDirection: "row", gap: 8 }}>
                        <Text style={{ color: p.border, flexShrink: 0 }}>·</Text>
                        <Button
                          testID={`retry-answer-${it.answerId}`}
                          onPress={props.onRetry}
                          hoverStyle={{ backgroundColor: p.surface }}
                          activeStyle={{ backgroundColor: p.selBg }}
                        >
                          <Text style={{ color: p.faint }}>retry</Text>
                        </Button>
                      </View>
                    ) : null
                  }
                </View>
              </View>
            </View>
          );
        }
        if (it.kind === "action") {
          const openSig = it.open;
          return (
            <View style={{ flexDirection: "column", paddingTop: 16 }}>
              {it.prose ? (
                <View style={{ flexDirection: "row", gap: 8 }}>
                  <View style={{ width: 8, flexShrink: 0 }} />
                  <Text style={{ color: p.dim, flex: 1 }}>{it.prose}</Text>
                </View>
              ) : null}
              <Button
                onPress={() => props.onToggle(openSig)}
                hoverStyle={{ backgroundColor: p.surface }}
                activeStyle={{ backgroundColor: p.selBg }}
              >
                <View style={{ flexDirection: "row", gap: 8 }}>
                  <Text style={{ color: p.accent, fontWeight: "bold", flexShrink: 0 }}>
                    {() => (openSig() ? "▾" : "▸")}
                  </Text>
                  <Text style={{ color: p.text, fontWeight: "bold", flexShrink: 0 }}>{`py #${it.blockId}`}</Text>
                  {it.preview ? (
                    <Text style={{ color: p.dim, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
                      {`· ${it.preview}`}
                    </Text>
                  ) : null}
                  <Text style={{ color: p.faint, flexShrink: 0 }}>
                    {() => (it.isLatest() ? `${it.lines}L · Ctrl-O` : `${it.lines}L`)}
                  </Text>
                </View>
              </Button>
              {() =>
                openSig() ? (
                  <View
                    style={{
                      marginLeft: 16,
                      paddingHorizontal: 8,
                      borderWidth: 1,
                      borderColor: p.border,
                      borderRadius: 6,
                      userSelect: "text",
                    }}
                  >
                    <TextView markdown={(it.fenced ??= fencedMarkdown("python", it.code))} styles={props.mdStyles()} />
                    <View style={{ flexDirection: "row" }}>
                      <Button
                        testID={`copy-code-${it.blockId}`}
                        onPress={() => props.onCopy(it.code, it.copied, `py #${it.blockId}`)}
                        hoverStyle={{ backgroundColor: p.surface }}
                        activeStyle={{ backgroundColor: p.selBg }}
                      >
                        {() => {
                          const isCopied = it.copied();
                          return (
                            <Text style={{ color: isCopied ? p.success : p.faint, fontWeight: isCopied ? "bold" : "normal" }}>
                              {isCopied ? "✓ copied code" : "copy code"}
                            </Text>
                          );
                        }}
                      </Button>
                    </View>
                  </View>
                ) : null
              }
            </View>
          );
        }
        if (it.kind === "output") {
          return (
            <View style={{ flexDirection: "column" }}>
              <View style={{ flexDirection: "row", gap: 8 }}>
                <View style={{ width: 8, flexShrink: 0 }} />
                <Text style={{ color: p.dim, flex: 1, userSelect: "text" }}>
                  {() => (it.expanded() ? it.full : it.preview)}
                </Text>
              </View>
              {it.extraLines > 0 ? (
                <View style={{ flexDirection: "row", paddingLeft: 16 }}>
                  <Button
                    onPress={() => props.onToggle(it.expanded)}
                    hoverStyle={{ backgroundColor: p.surface }}
                    activeStyle={{ backgroundColor: p.selBg }}
                  >
                    <Text style={{ color: p.faint }}>
                      {() => (it.expanded() ? "▾ collapse output" : `▸ show +${it.extraLines} more lines`)}
                    </Text>
                  </Button>
                </View>
              ) : null}
            </View>
          );
        }
        if (it.kind === "footer") {
          return (
            <View style={{ flexDirection: "row", gap: 8 }}>
              <View style={{ width: 8, flexShrink: 0 }} />
              <Text style={{ color: p.faint, flex: 1 }}>{it.text}</Text>
            </View>
          );
        }
        if (it.kind === "sandbox_net_hint") {
          return (
            <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingTop: 16 }}>
              <View style={{ flex: 1, minWidth: 0, flexDirection: "row", gap: 8, overflow: "hidden" }}>
                <Text style={{ color: p.warn, fontWeight: "bold", flexShrink: 0 }}>▲</Text>
                <Text style={{ color: p.warn, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
                  {`${it.text} · /sandbox net on`}
                </Text>
              </View>
              <Button
                testID="enable-net-retry-btn"
                onPress={() => props.onEnableNetRetry(it.acted)}
                hoverStyle={{ backgroundColor: p.selBg }}
                activeStyle={{ backgroundColor: p.surface }}
              >
                <Text style={{ color: it.acted() ? p.success : p.accent, fontWeight: "bold", flexShrink: 0 }}>
                  {() => (it.acted() ? "✓ enabling net & retrying…" : "enable net & retry")}
                </Text>
              </Button>
            </View>
          );
        }
        if (it.kind === "warn") {
          const canRetry = /^(interrupted|error:|stopped after )/i.test(it.text);
          return (
            <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingTop: 16 }}>
              <View style={{ flex: 1, minWidth: 0, flexDirection: "row", gap: 8 }}>
                <Text style={{ color: p.warn, fontWeight: "bold", flexShrink: 0 }}>▲</Text>
                <Text style={{ color: p.warn, flex: 1 }}>{it.text}</Text>
              </View>
              {canRetry ? (
                <Button
                  onPress={props.onRetry}
                  hoverStyle={{ backgroundColor: p.selBg }}
                  activeStyle={{ backgroundColor: p.surface }}
                >
                  <Text style={{ color: p.accent, fontWeight: "bold", flexShrink: 0 }}>retry</Text>
                </Button>
              ) : null}
            </View>
          );
        }
        if (it.kind === "made") {
          const clean = it.text.replace(/^\+\s*/, "");
          return (
            <View style={{ flexDirection: "row", gap: 8 }}>
              <Text style={{ color: p.success, fontWeight: "bold", flexShrink: 0 }}>◆</Text>
              <Text style={{ color: p.success, fontWeight: "bold", flex: 1 }}>{clean}</Text>
            </View>
          );
        }
        if (it.kind === "diff") {
          return (
            <View style={{ flexDirection: "column", paddingTop: 16 }}>
              <View
                style={{
                  marginLeft: 16,
                  paddingHorizontal: 8,
                  borderWidth: 1,
                  borderColor: p.border,
                  borderRadius: 6,
                  userSelect: "text",
                }}
              >
                <TextView markdown={(it.fenced ??= fencedMarkdown("diff", it.text))} styles={props.mdStyles()} />
                <View style={{ flexDirection: "row" }}>
                  <Button
                    onPress={() => props.onCopy(it.text, it.copied, "diff")}
                    hoverStyle={{ backgroundColor: p.surface }}
                    activeStyle={{ backgroundColor: p.selBg }}
                  >
                    {() => {
                      const isCopied = it.copied();
                      return (
                        <Text style={{ color: isCopied ? p.success : p.faint, fontWeight: isCopied ? "bold" : "normal" }}>
                          {isCopied ? "✓ copied diff" : "copy diff"}
                        </Text>
                      );
                    }}
                  </Button>
                </View>
              </View>
            </View>
          );
        }
        return (
          <View style={{ flexDirection: "row", gap: 8 }}>
            <View style={{ width: 8, flexShrink: 0 }} />
            <Text style={{ color: it.kind === "say" ? p.text : p.faint, flex: 1, userSelect: "text" }}>
              {it.text}
            </Text>
          </View>
        );
      }}
    </View>
  );
}

function ConfirmBar(props: {
  req: ConfirmReq;
  palette: () => Palette;
  mdStyles: () => TextViewStyles;
  expanded: Signal<boolean>;
  onResolve: (d: "y" | "n" | "a") => void;
  onCopyLatest: () => void;
}) {
  keymap.bind({
    y: () => props.onResolve("y"),
    n: () => props.onResolve("n"),
    a: () => props.onResolve("a"),
    return: () => props.onResolve("y"),
    escape: () => props.onResolve("n"),
    "ctrl+y": () => props.onCopyLatest(),
  });

  const p = props.palette();
  return (
    <View
      style={{
        flexDirection: "column",
        flexShrink: 0,
        gap: 0,
        paddingHorizontal: 16,
        borderWidth: 1,
        borderColor: p.warn,
        borderRadius: 6,
      }}
    >
      <Text style={{ fontWeight: "bold", color: p.warn }}>{`Approve py #${props.req.index}`}</Text>
      {() => (props.expanded() ? <TextView markdown={fencedMarkdown("python", props.req.code)} styles={props.mdStyles()} /> : null)}
      <View style={{ flexDirection: "row", gap: 16 }}>
        <Button
          onPress={() => props.onResolve("y")}
          hoverStyle={{ backgroundColor: p.selBg }}
          activeStyle={{ backgroundColor: p.surface }}
        >
          <Text style={{ color: p.success, fontWeight: "bold" }}>[Y] Run block</Text>
        </Button>
        <Button
          onPress={() => props.onResolve("n")}
          hoverStyle={{ backgroundColor: p.selBg }}
          activeStyle={{ backgroundColor: p.surface }}
        >
          <Text style={{ color: p.dim }}>[N] Skip</Text>
        </Button>
        <Button
          onPress={() => props.onResolve("a")}
          hoverStyle={{ backgroundColor: p.selBg }}
          activeStyle={{ backgroundColor: p.surface }}
        >
          <Text style={{ color: p.accent }}>[A] Auto session</Text>
        </Button>
        <Button
          onPress={() => props.expanded.update((v) => !v)}
          hoverStyle={{ backgroundColor: p.selBg }}
          activeStyle={{ backgroundColor: p.surface }}
        >
          <Text style={{ color: p.faint }}>{() => (props.expanded() ? "[Ctrl-O] Hide code" : "[Ctrl-O] View code")}</Text>
        </Button>
      </View>
    </View>
  );
}

function PickerModal(props: {
  req: PickReq;
  palette: () => Palette;
  onResolve: (action: string | null, origIdx: number, level: string | null) => void;
}) {
  const initIdx = Math.max(
    0,
    props.req.options.findIndex((o) => o.value === props.req.current)
  );
  const filter = signal("");
  const pickIndex = signal(initIdx);
  const levelOverrides = signal<Record<number, string>>({});

  const indexed = props.req.options.map((opt, origIdx) => ({
    opt,
    origIdx,
    hay: `${opt.title} ${String(opt.value ?? "")} ${opt.group} ${opt.note}`.toLowerCase(),
  }));

  const filtered = computed(() => {
    const q = filter().trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!q.length) return indexed;
    return indexed.filter((row) => q.every((w) => row.hay.includes(w)));
  });

  const activeLevel = (origIdx: number, fallback: string | null) => levelOverrides()[origIdx] ?? fallback;
  const hasLevels = props.req.options.some((o) => Boolean(o.levels && o.levels.length > 1));

  const selectedRow = computed(() => {
    const rows = filtered();
    if (!rows.length) return null;
    return rows[Math.min(pickIndex(), rows.length - 1)] ?? null;
  });

  const activePalette = computed(() => selectedRow()?.opt.palette ?? props.palette());

  const stepLevel = (delta: number) => {
    const row = selectedRow();
    if (!row || !row.opt.levels || row.opt.levels.length < 2) return;
    const levels = row.opt.levels;
    const cur = activeLevel(row.origIdx, row.opt.level) ?? levels[0];
    const idx = Math.max(0, levels.indexOf(cur));
    const next = levels[(idx + delta + levels.length) % levels.length];
    levelOverrides.update((prev) => ({ ...prev, [row.origIdx]: next }));
  };

  const submit = (action: string) => {
    const row = selectedRow();
    if (!row) {
      props.onResolve(null, -1, null);
    } else {
      props.onResolve(action, row.origIdx, activeLevel(row.origIdx, row.opt.level));
    }
  };

  const PAGE = 7;
  const movePick = (delta: number, wrap: boolean) => {
    const len = filtered().length;
    if (len <= 0) return;
    pickIndex.update((i) => {
      const cur = Math.max(0, Math.min(i, len - 1));
      if (wrap) return (cur + delta + len) % len;
      return Math.max(0, Math.min(len - 1, cur + delta));
    });
  };
  const bindings: Record<string, () => void> = {
    up: () => movePick(-1, true),
    "ctrl+p": () => movePick(-1, true),
    down: () => movePick(1, true),
    "ctrl+n": () => movePick(1, true),
    pageup: () => movePick(-PAGE, false),
    pagedown: () => movePick(PAGE, false),
    escape: () => props.onResolve(null, -1, null),
  };
  if (hasLevels) {
    bindings.left = () => stepLevel(-1);
    bindings.right = () => stepLevel(1);
  }
  for (const [rawKey, actionName] of Object.entries(props.req.keys || {})) {
    bindings[mapKeyName(rawKey)] = () => submit(actionName);
  }
  keymap.bind(bindings, { when: "always", repeat: true });

  const hasAnyPal = props.req.options.some((o) => Boolean(o.palette));
  const hasAnyGroup = props.req.options.some((o) => Boolean(o.group));
  const titleColWidth = Math.min(200, Math.max(112, Math.max(...props.req.options.map((o) => o.title.length), 10) * 8 + 8));

  return (
    <View
      style={{
        flexDirection: "column",
        flexShrink: 0,
        gap: 0,
        paddingHorizontal: 16,
        borderWidth: 1,
        borderColor: activePalette().accent,
        borderRadius: 6,
      }}
    >
      <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8 }}>
        <Text style={{ fontWeight: "bold", color: activePalette().accent }}>{`${props.req.label} ›`}</Text>
        {() => {
          const rows = filtered();
          const curIdx = Math.min(pickIndex(), Math.max(0, rows.length - 1));
          return rows.length > PAGE ? <Text style={{ color: activePalette().faint }}>{`${curIdx + 1}/${rows.length}`}</Text> : null;
        }}
      </View>
      <View
        style={{
          height: 16,
          flexDirection: "row",
          alignItems: "center",
          gap: 8,
        }}
      >
        <View
          style={{
            height: 16,
            flex: 1,
            flexDirection: "row",
            alignItems: "center",
            gap: 8,
            paddingRight: 8,
            backgroundColor: pageBg(props.palette()),
            borderRightWidth: 1,
            borderRightColor: activePalette().border,
          }}
        >
          <Text style={{ color: activePalette().accent, fontWeight: "bold", flexShrink: 0 }}>/</Text>
          <View style={{ flex: 1, height: 16 }}>
            <Input
              role="adjustable"
              scrollbar={false}
              autoFocus
              autoCorrect={false}
              autoCapitalize="none"
              defaultValue=""
              onChange={({ value }) => {
                batch(() => {
                  filter.set(value);
                  pickIndex.set(0);
                });
              }}
              onSubmit={() => submit("take")}
              submitBehavior="submit"
              placeholder="type to filter"
              style={{
                flex: 1,
                height: 16,
                color: activePalette().mode === "light" ? "#000000" : "#ffffff",
                placeholderColor: activePalette().dim,
                caretColor: activePalette().accent,
              }}
            />
          </View>
        </View>
        <Text style={{ color: activePalette().faint, flexShrink: 0 }}>esc</Text>
      </View>
      {() => {
        const p = activePalette();
        const rows = filtered();
        const curIdx = Math.min(pickIndex(), Math.max(0, rows.length - 1));
        const top = Math.max(0, Math.min(curIdx - Math.floor(PAGE / 2), Math.max(0, rows.length - PAGE)));
        const visible = rows.slice(top, top + PAGE);
        const curHint = selectedRow()?.opt.hint || props.req.hint;
        const above = top;
        const below = Math.max(0, rows.length - (top + visible.length));
        return (
          <View style={{ flexDirection: "column", gap: 0 }}>
            {above > 0 ? <Text style={{ color: p.faint, paddingLeft: 8 }}>{`↑ ${above} more`}</Text> : null}
            {visible.map((row, relIdx) => {
              const absIdx = top + relIdx;
              const active = absIdx === curIdx;
              const lvl = activeLevel(row.origIdx, row.opt.level);
              const pal = row.opt.palette;
              const markCh = row.opt.mark.trim() || " ";
              return (
                <Button
                  onPress={() => {
                    pickIndex.set(absIdx);
                    submit("take");
                  }}
                  hoverStyle={{ backgroundColor: p.selBg }}
                >
                  <View
                    style={{
                      height: 16,
                      flexDirection: "row",
                      gap: 8,
                      paddingHorizontal: 8,
                    }}
                  >
                    <Text
                      style={{
                        width: 24,
                        color: active || markCh !== " " ? p.accent : p.faint,
                        fontWeight: active ? "bold" : "normal",
                        flexShrink: 0,
                      }}
                    >
                      {`${active ? "›" : " "} ${markCh}`}
                    </Text>
                    <Text
                      style={{
                        width: titleColWidth,
                        color: active ? p.accent : p.text,
                        fontWeight: active ? "bold" : "normal",
                        flexShrink: 0,
                        numberOfLines: 1,
                        textOverflow: "ellipsis",
                      }}
                    >
                      {row.opt.title}
                    </Text>
                    {hasAnyPal ? (
                      pal ? (
                        <View style={{ width: 32, flexDirection: "row", gap: 0, flexShrink: 0 }}>
                          <Text style={{ color: pal.accent }}>●</Text>
                          <Text style={{ color: pal.success }}>●</Text>
                          <Text style={{ color: pal.warn }}>●</Text>
                          <Text style={{ color: pal.alert }}>●</Text>
                        </View>
                      ) : (
                        <View style={{ width: 32, flexShrink: 0 }} />
                      )
                    ) : null}
                    {lvl ? <Text style={{ color: p.accent, flexShrink: 0 }}>{`[${lvl}]`}</Text> : null}
                    {hasAnyGroup ? (
                      <Text style={{ width: 48, color: p.faint, flexShrink: 0, numberOfLines: 1 }}>
                        {row.opt.group || ""}
                      </Text>
                    ) : null}
                    {row.opt.note ? (
                      <Text style={{ color: p.dim, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
                        {row.opt.note}
                      </Text>
                    ) : null}
                  </View>
                </Button>
              );
            })}
            {visible.length === 0 ? <Text style={{ color: p.faint, paddingLeft: 8 }}>(no matches)</Text> : null}
            {below > 0 ? <Text style={{ color: p.faint, paddingLeft: 8 }}>{`↓ ${below} more`}</Text> : null}
            <Text style={{ color: p.faint, numberOfLines: 1, textOverflow: "ellipsis" }}>{curHint}</Text>
          </View>
        );
      }}
    </View>
  );
}

type CompletionEntry = { kind: "slash" | "file"; insert: string; label: string; help: string; atStart?: number };

const COMP_SLOTS = [0, 1, 2, 3, 4, 5, 6, 7];

function CompletionPopup(props: {
  entries: () => CompletionEntry[];
  index: Signal<number>;
  lineCount: () => number;
  palette: () => Palette;
  onSelect: (entry: CompletionEntry) => void;
}) {
  let prevStart = 0;
  const win = computed(() => {
    const list = props.entries();
    const total = list.length;
    const visible = Math.min(COMP_SLOTS.length, total);
    const active = total > 0 ? Math.max(0, Math.min(props.index(), total - 1)) : 0;
    let start = prevStart;
    if (active < start) start = active;
    else if (active >= start + visible) start = active - visible + 1;
    const maxStart = Math.max(0, total - visible);
    if (start > maxStart) start = maxStart;
    if (start < 0) start = 0;
    prevStart = start;
    return { total, active, start, visible };
  });

  keymap.bind(
    {
      pageup: () => {
        const total = props.entries().length;
        if (total <= 0) return;
        props.index.update((i) => Math.max(0, Math.min(i, total - 1) - COMP_SLOTS.length));
      },
      pagedown: () => {
        const total = props.entries().length;
        if (total <= 0) return;
        props.index.update((i) => Math.min(total - 1, Math.max(0, i) + COMP_SLOTS.length));
      },
    },
    { when: "always", repeat: true }
  );

  const layoutInfo = computed(() => {
    const list = props.entries();
    const hasHelp = list.some((e) => Boolean(e.help));
    let maxLen = 8;
    for (let i = 0; i < list.length; i++) {
      if (list[i].label.length > maxLen) maxLen = list[i].label.length;
    }
    const labelColWidth = hasHelp ? Math.min(168, Math.max(88, maxLen * 8 + 8)) : 0;
    return { hasHelp, labelColWidth };
  });

  return (
    <View
      style={{
        position: "absolute",
        left: 0,
        right: 0,
        bottom: 48 + props.lineCount() * 16,
        zIndex: 20,
        flexDirection: "column",
        gap: 0,
        borderWidth: 1,
        borderColor: props.palette().border,
        borderRadius: 6,
      }}
    >
      <View
        style={{
          flexDirection: "column",
          gap: 0,
          paddingHorizontal: 8,
          backgroundColor: pageBg(props.palette()),
        }}
      >
        {COMP_SLOTS.map((slotIdx) => {
          const itemIdx = () => win().start + slotIdx;
          const entry = () => (slotIdx < win().visible ? props.entries()[itemIdx()] : undefined);
          const isActive = () => slotIdx < win().visible && itemIdx() === win().active;
          return (
            <View style={{ display: entry() ? "flex" : "none" }}>
              <Button
                onPress={() => {
                  const e = entry();
                  if (e) props.onSelect(e);
                }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
              >
                <View
                  style={{
                    height: 16,
                    flexDirection: "row",
                    gap: 0,
                    paddingHorizontal: 8,
                  }}
                >
                  <Text
                    style={{
                      width: 16,
                      color: isActive() ? props.palette().accent : props.palette().faint,
                      fontWeight: "bold",
                      flexShrink: 0,
                    }}
                  >
                    {() => (isActive() ? "›\u00a0" : "\u00a0\u00a0")}
                  </Text>
                  <Text
                    style={{
                      width: layoutInfo().hasHelp ? layoutInfo().labelColWidth : undefined,
                      flex: layoutInfo().hasHelp ? undefined : 1,
                      flexShrink: layoutInfo().hasHelp ? 0 : 1,
                      color: isActive() ? props.palette().accent : props.palette().text,
                      fontWeight: isActive() ? "bold" : "normal",
                      numberOfLines: 1,
                      textOverflow: "ellipsis",
                    }}
                  >
                    {() => entry()?.label ?? ""}
                  </Text>
                  <Text
                    style={{
                      display: layoutInfo().hasHelp ? "flex" : "none",
                      color: props.palette().dim,
                      flex: 1,
                      paddingLeft: 8,
                      numberOfLines: 1,
                      textOverflow: "ellipsis",
                    }}
                  >
                    {() => entry()?.help ?? ""}
                  </Text>
                </View>
              </Button>
            </View>
          );
        })}
        <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingHorizontal: 8 }}>
          <Text style={{ color: props.palette().faint, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
            ↑↓ select · Tab/Enter insert · Esc close
          </Text>
          <Text
            style={{
              display: win().total > COMP_SLOTS.length ? "flex" : "none",
              color: props.palette().faint,
              flexShrink: 0,
              numberOfLines: 1,
            }}
          >
            {() => `${win().active + 1}/${win().total}`}
          </Text>
        </View>
      </View>
    </View>
  );
}

function LineModal(props: { req: LineReq; palette: () => Palette; onResolve: (ok: boolean, text: string) => void }) {
  let draft = "";
  keymap.bind({ escape: () => props.onResolve(false, "") }, { when: "always" });
  const p = props.palette();
  return (
    <View
      style={{
        flexDirection: "column",
        flexShrink: 0,
        gap: 0,
        paddingHorizontal: 16,
        borderWidth: 1,
        borderColor: p.accent,
        borderRadius: 6,
      }}
    >
      <Text style={{ fontWeight: "bold", color: p.accent }}>{props.req.prompt}</Text>
      <View style={{ height: 16, flexDirection: "row", alignItems: "center", gap: 8 }}>
        <View
          style={{
            height: 16,
            flex: 1,
            flexDirection: "row",
            alignItems: "center",
            gap: 8,
            paddingRight: 8,
            backgroundColor: pageBg(p),
            borderRightWidth: 1,
            borderRightColor: p.border,
          }}
        >
          <Text style={{ color: p.accent, fontWeight: "bold", flexShrink: 0 }}>›</Text>
          <View style={{ flex: 1, height: 16 }}>
            <Input
              role="adjustable"
              scrollbar={false}
              autoFocus
              autoCorrect={false}
              autoCapitalize="none"
              defaultValue=""
              onChange={({ value }) => {
                draft = value;
              }}
              onSubmit={({ text }) => props.onResolve(true, text ?? draft)}
              submitBehavior="submit"
              masked={Boolean(props.req.secret)}
              placeholder="enter to submit · esc to cancel"
              style={{
                flex: 1,
                height: 16,
                color: p.mode === "light" ? "#000000" : "#ffffff",
                placeholderColor: p.dim,
                caretColor: p.accent,
              }}
            />
          </View>
        </View>
        <Text style={{ color: p.faint, flexShrink: 0 }}>⏎</Text>
      </View>
    </View>
  );
}

function HistoryModal(props: {
  entries: string[];
  palette: () => Palette;
  onSelect: (text: string | null) => void;
}) {
  const filter = signal("");
  const pickIndex = signal(0);
  // Deduplicate keeping the newest occurrence first.
  const ordered: { text: string; preview: string; low: string }[] = [];
  const seen = new Set<string>();
  for (let i = props.entries.length - 1; i >= 0; i--) {
    const raw = props.entries[i];
    if (!raw || seen.has(raw)) continue;
    seen.add(raw);
    const preview = raw.replace(/\s+/g, " ").trim();
    ordered.push({ text: raw, preview, low: preview.toLowerCase() });
  }

  const filtered = computed(() => {
    const words = filter().trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return ordered;
    return ordered.filter((row) => words.every((w) => row.low.includes(w)));
  });

  const submit = () => {
    const rows = filtered();
    if (!rows.length) {
      props.onSelect(null);
      return;
    }
    const idx = Math.min(pickIndex(), rows.length - 1);
    props.onSelect(rows[idx]?.text ?? null);
  };

  const PAGE = 7;
  const moveHist = (delta: number, wrap: boolean) => {
    const len = filtered().length;
    if (len <= 0) return;
    pickIndex.update((i) => {
      const cur = Math.max(0, Math.min(i, len - 1));
      if (wrap) return (cur + delta + len) % len;
      return Math.max(0, Math.min(len - 1, cur + delta));
    });
  };
  keymap.bind(
    {
      up: () => moveHist(-1, true),
      "ctrl+p": () => moveHist(-1, true),
      down: () => moveHist(1, true),
      "ctrl+n": () => moveHist(1, true),
      "ctrl+r": () => moveHist(1, true),
      pageup: () => moveHist(-PAGE, false),
      pagedown: () => moveHist(PAGE, false),
      escape: () => props.onSelect(null),
    },
    { when: "always", repeat: true }
  );

  const p = props.palette();
  return (
    <View
      style={{
        flexDirection: "column",
        flexShrink: 0,
        gap: 0,
        paddingHorizontal: 16,
        borderWidth: 1,
        borderColor: p.accent,
        borderRadius: 6,
      }}
    >
      <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8 }}>
        <Text style={{ fontWeight: "bold", color: p.accent }}>History search ›</Text>
        <Text style={{ color: p.faint }}>{() => `${filtered().length} prompts`}</Text>
      </View>
      <View style={{ height: 16, flexDirection: "row", alignItems: "center", gap: 8 }}>
        <View
          style={{
            height: 16,
            flex: 1,
            flexDirection: "row",
            alignItems: "center",
            gap: 8,
            paddingRight: 8,
            backgroundColor: pageBg(p),
            borderRightWidth: 1,
            borderRightColor: p.border,
          }}
        >
          <Text style={{ color: p.accent, fontWeight: "bold", flexShrink: 0 }}>/</Text>
          <View style={{ flex: 1, height: 16 }}>
            <Input
              testID="history-filter"
              role="adjustable"
              scrollbar={false}
              autoFocus
              autoCorrect={false}
              autoCapitalize="none"
              defaultValue=""
              onChange={({ value }) => {
                batch(() => {
                  filter.set(value);
                  pickIndex.set(0);
                });
              }}
              onSubmit={submit}
              submitBehavior="submit"
              placeholder="type keywords to search past prompts"
              style={{
                flex: 1,
                height: 16,
                color: p.mode === "light" ? "#000000" : "#ffffff",
                placeholderColor: p.dim,
                caretColor: p.accent,
              }}
            />
          </View>
        </View>
        <Text style={{ color: p.faint, flexShrink: 0 }}>esc</Text>
      </View>
      {() => {
        const rows = filtered();
        const curIdx = Math.min(pickIndex(), Math.max(0, rows.length - 1));
        const top = Math.max(0, Math.min(curIdx - Math.floor(PAGE / 2), Math.max(0, rows.length - PAGE)));
        const visible = rows.slice(top, top + PAGE);
        const above = top;
        const below = Math.max(0, rows.length - (top + visible.length));
        return (
          <View style={{ flexDirection: "column", gap: 0 }}>
            {above > 0 ? <Text style={{ color: p.faint, paddingLeft: 8 }}>{`↑ ${above} newer`}</Text> : null}
            {visible.map((row, relIdx) => {
              const absIdx = top + relIdx;
              const active = absIdx === curIdx;
              return (
                <Button
                  onPress={() => props.onSelect(row.text)}
                  hoverStyle={{ backgroundColor: p.selBg }}
                >
                  <View
                    style={{
                      height: 16,
                      flexDirection: "row",
                      gap: 0,
                      paddingHorizontal: 8,
                    }}
                  >
                    <Text style={{ width: 16, color: active ? p.accent : p.faint, fontWeight: "bold", flexShrink: 0 }}>
                      {active ? "›\u00a0" : "\u00a0\u00a0"}
                    </Text>
                    <Text
                      style={{
                        color: active ? p.accent : p.dim,
                        fontWeight: active ? "bold" : "normal",
                        flex: 1,
                        numberOfLines: 1,
                        textOverflow: "ellipsis",
                      }}
                    >
                      {row.preview}
                    </Text>
                  </View>
                </Button>
              );
            })}
            {visible.length === 0 ? <Text style={{ color: p.faint, paddingLeft: 8 }}>(no matching prompts)</Text> : null}
            {below > 0 ? <Text style={{ color: p.faint, paddingLeft: 8 }}>{`↓ ${below} older`}</Text> : null}
            <Text style={{ color: p.faint, numberOfLines: 1 }}>↑↓ select · Enter fill composer · Esc cancel</Text>
          </View>
        );
      }}
    </View>
  );
}

function SingleLineNav(props: { onUp: () => void; onDown: () => void }) {
  keymap.bind({ up: props.onUp, down: props.onDown }, { when: "always", repeat: true });
  return null;
}

function ComposerBox(props: {
  progDraft: Signal<string>;
  getDraft: () => string;
  lineCount: () => number;
  useSingleNav: () => boolean;
  palette: () => Palette;
  busy: () => boolean;
  placeholder: () => string;
  placeholderTone: () => string;
  promptTone: () => string;
  hasPrediction: () => boolean;
  queued: () => number;
  modelText: () => string;
  ctxPctText: () => string;
  ctxTone: () => string;
  showCompactBtn: () => boolean;
  toolsText: () => string;
  sandboxText: () => string;
  sandboxTone: () => string;
  permText: () => string;
  permTone: () => string;
  onRunCmd: (cmd: string) => void;
  onCyclePerm: () => void;
  onRef: (r: InputRef | null) => void;
  onChange: (value: string) => void;
  onContentHeight: (height: number) => void;
  onSubmit: (value?: string) => void;
  onUp: () => void;
  onDown: () => void;
  onTab: () => void;
  onEscape: () => void;
  onCopyLatest: () => void;
  onClearLine: () => void;
  onHistorySearch: () => void;
}) {
  keymap.bind(
    {
      "ctrl+p": props.onUp,
      "ctrl+n": props.onDown,
      tab: props.onTab,
      escape: props.onEscape,
      "ctrl+y": props.onCopyLatest,
      "ctrl+u": props.onClearLine,
      "ctrl+r": props.onHistorySearch,
    },
    { when: "always", repeat: true }
  );

  return (
    <View
      style={{
        height: 48 + props.lineCount() * 16,
        flexShrink: 0,
        flexDirection: "column",
        gap: 0,
        borderTopWidth: 1,
        borderTopColor: props.busy() ? props.palette().warn : props.palette().border,
      }}
    >
      {() => (props.useSingleNav() ? <SingleLineNav onUp={props.onUp} onDown={props.onDown} /> : null)}
      <View
        style={{
          height: props.lineCount() * 16,
          flexDirection: "row",
          alignItems: "flex-start",
          paddingLeft: 8,
        }}
      >
        <View
          style={{
            height: props.lineCount() * 16,
            flex: 1,
            flexDirection: "row",
            alignItems: "flex-start",
            gap: 8,
            paddingRight: 8,
            backgroundColor: pageBg(props.palette()),
            borderRightWidth: 1,
            borderRightColor: props.palette().border,
          }}
        >
          <Text
            style={{
              fontWeight: "bold",
              color: props.promptTone(),
              flexShrink: 0,
            }}
          >
            {() => (props.busy() ? "↳" : ">")}
          </Text>
          <View style={{ flex: 1, height: props.lineCount() * 16 }}>
            <Input
              ref={(r) => {
                props.onRef(r);
                if (r) {
                  const cur = props.getDraft();
                  if (cur) r.setSelection(cur.length, cur.length);
                }
              }}
              testID="composer"
              role="adjustable"
              scrollbar={false}
              autoFocus
              multiline
              autoCorrect={false}
              autoCapitalize="none"
              value={props.progDraft()}
              onChange={({ value }) => props.onChange(value)}
              onContentSizeChange={({ size }) => props.onContentHeight(size.height)}
              onSubmit={({ text }) => props.onSubmit(text)}
              submitBehavior="submit"
              placeholder={props.placeholder()}
              style={{
                flex: 1,
                height: props.lineCount() * 16,
                color: props.palette().mode === "light" ? "#000000" : "#ffffff",
                placeholderColor: props.placeholderTone(),
                caretColor: props.promptTone(),
              }}
            />
          </View>
        </View>
      </View>
      <View style={{ height: 16, overflow: "hidden" }}>
        <Text style={{ color: props.palette().border, numberOfLines: 1, textOverflow: "clip" }}>
          {RULE_LINE}
        </Text>
      </View>
      <View
        style={{
          height: 16,
          flexDirection: "row",
          justifyContent: "space-between",
          gap: 16,
          paddingHorizontal: 8,
        }}
      >
        <View style={{ flex: 1, minWidth: 0, flexDirection: "row", gap: 8, overflow: "hidden" }}>
          <Button
            onPress={() => props.onRunCmd("/model")}
            style={{ flexShrink: 1, minWidth: 0 }}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
          >
            <Text style={{ color: props.palette().dim, fontWeight: "bold", numberOfLines: 1, textOverflow: "ellipsis" }}>
              {props.modelText}
            </Text>
          </Button>
          <Text style={{ color: props.palette().faint, flexShrink: 0 }}>·</Text>
          <Button
            onPress={() => props.onRunCmd("/context")}
            style={{ flexShrink: 0 }}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
          >
            <Text style={{ color: props.ctxTone(), flexShrink: 0, numberOfLines: 1 }}>{props.ctxPctText}</Text>
          </Button>
          {() =>
            props.showCompactBtn() ? (
              <Button
                testID="status-compact-btn"
                onPress={() => props.onRunCmd("/compact")}
                style={{ flexShrink: 0 }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
              >
                <Text style={{ color: props.palette().warn, fontWeight: "bold", flexShrink: 0 }}>compact</Text>
              </Button>
            ) : null
          }
          <Text style={{ color: props.palette().faint, flexShrink: 0 }}>·</Text>
          <Button
            onPress={() => props.onRunCmd("/tools")}
            style={{ flexShrink: 0 }}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
          >
            <Text style={{ color: props.palette().faint, flexShrink: 0, numberOfLines: 1 }}>{props.toolsText}</Text>
          </Button>
          <Text style={{ color: props.palette().faint, flexShrink: 0 }}>·</Text>
          <Button
            onPress={() => props.onRunCmd("/sandbox")}
            style={{ flexShrink: 0 }}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
          >
            <Text style={{ color: props.sandboxTone(), flexShrink: 0, numberOfLines: 1 }}>{props.sandboxText}</Text>
          </Button>
          <Button
            onPress={props.onCyclePerm}
            style={{ flexShrink: 0 }}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
          >
            <Text
              style={{
                color: props.permTone(),
                fontWeight: props.permText() === "bypass" ? "bold" : "normal",
                flexShrink: 0,
                numberOfLines: 1,
              }}
            >
              {() => `(${props.permText()})`}
            </Text>
          </Button>
        </View>
        <Text
          style={{
            color:
              props.queued() > 0
                ? props.palette().warn
                : props.hasPrediction()
                  ? props.palette().accent
                  : props.busy()
                    ? props.palette().warn
                    : props.palette().faint,
            fontWeight: props.queued() > 0 ? "bold" : "normal",
            flexShrink: 0,
          }}
        >
          {() =>
            props.queued() > 0
              ? `+${props.queued()} queued`
              : props.hasPrediction()
                ? "tab apply"
                : props.busy()
                  ? "esc stop"
                  : "ctrl+r · /help"
          }
        </Text>
      </View>
    </View>
  );
}

function parseAtFragment(text: string): { start: number; frag: string } | null {
  if (!text || !text.includes("@") || text.includes("\n")) return null;
  const at = text.lastIndexOf("@");
  if (at > 0 && !/\s/.test(text[at - 1])) return null;
  const frag = text.slice(at + 1);
  if (/\s/.test(frag)) return null;
  return { start: at, frag };
}

const MAX_PROMPT_HISTORY = 2000;

function App() {
  const items = signal<TimelineItem[]>([]);
  const paletteSig = signal<Palette>(DEFAULT_PALETTE);
  const skillsSig = signal<string[]>([]);
  const versionSig = signal("0.0.0.2");
  const updateLatestSig = signal("");
  const status = signal<Status>({
    version: "0.0.0.2",
    model: "connecting…",
    effort: "",
    ctxPct: 0,
    tools: 0,
    toolsHome: "~/.waza",
    sandbox: "sandbox",
    sandboxDesc: "sandboxed · no network",
    sandboxed: true,
    permission: "ask",
    themeLabel: "Graphite Cyan",
  });
  const commands = signal<CmdEntry[]>([]);
  const dynamicSubs = signal<Record<string, [string, string][]>>({});
  const workspaceFiles = signal<FileEntry[]>([]);
  const busy = signal(false);
  const workingActive = signal(false);
  const workingVerb = signal("");
  const workingDetail = signal("");
  const streamActive = signal(false);
  const streamText = signal("");
  const spinFrame = signal(0);
  const elapsed = signal(0);
  const queuedPrompts = signal<string[]>([]);
  const queuedCount = computed(() => queuedPrompts().length);
  const recentSession = signal<RecentSession | null>(null);
  const historyOpen = signal(false);
  const slashQuery = signal("");
  const atQuery = signal<{ start: number; frag: string } | null>(null);
  const compDismissed = signal(false);
  const compIndex = signal(0);
  const ctrlCHint = signal(false);
  const toastMsg = signal<{ text: string; tone: "success" | "warn" | "dim" } | null>(null);
  const prediction = signal("");
  const pickReq = signal<PickReq | null>(null);
  const confirmReq = signal<ConfirmReq | null>(null);
  const confirmExpanded = signal(false);
  const lineReq = signal<LineReq | null>(null);
  const connected = signal(false);
  // Updated ONLY on programmatic text replacement (Enter/Tab/History/Ctrl-C/Modal), NEVER on user keystrokes.
  const progDraft = signal("");
  const lineCount = signal(1);
  const histActive = signal(false);

  let draftText = "";
  let savedDraft = "";
  let activePred = "";
  let compActive = false;
  let compNavigated = false;
  let explicitLines = 1;
  let wrappedLines = 1;
  let lastLineCount = 1;
  let lastMeasuredHeight = 0;
  let workingStartedAt = 0;
  let inputRef: InputRef | null = null;
  let listRef: ListRef | null = null;
  let streamBuf = "";
  let streamDirty = false;
  let streamTimer: ReturnType<typeof setTimeout> | null = null;
  const promptHistory: string[] = [];
  let histCursor = -1;
  let lastCtrlCAt = 0;
  let ctrlCTimer: ReturnType<typeof setTimeout> | null = null;
  let toastTimer: ReturnType<typeof setTimeout> | null = null;
  let compTimer: ReturnType<typeof setTimeout> | null = null;
  let seq = 0;
  let answerSeq = 0;
  let latestAnswer: { text: string; copied: Signal<boolean> } | null = null;
  let latestAnswerFlag: Signal<boolean> | null = null;
  let latestBlockFlag: Signal<boolean> | null = null;
  const blockSignals = new Map<number, Signal<boolean>>();
  let latestBlockId = 0;

  const nextId = () => `i-${++seq}`;
  let ws: WebSocket | null = null;

  const send = (obj: Record<string, unknown>) => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(obj));
    }
  };

  const showToast = (msg: string, ms = 1800, tone: "success" | "warn" | "dim" = "success") => {
    toastMsg.set({ text: msg, tone });
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastTimer = null;
      toastMsg.set(null);
    }, ms);
  };

  const copyTimers = new WeakMap<Signal<boolean>, ReturnType<typeof setTimeout>>();
  const activeCopyTimers = new Set<ReturnType<typeof setTimeout>>();

  cleanup(() => {
    if (streamTimer) {
      clearTimeout(streamTimer);
      streamTimer = null;
    }
    if (compTimer) {
      clearTimeout(compTimer);
      compTimer = null;
    }
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    if (ctrlCTimer) {
      clearTimeout(ctrlCTimer);
      ctrlCTimer = null;
    }
    for (const id of activeCopyTimers) clearTimeout(id);
    activeCopyTimers.clear();
    if (ws) {
      ws.onclose = null;
      ws.close();
      ws = null;
    }
  });

  const refocusComposer = () => {
    if (!modalOpen()) inputRef?.focus();
  };

  const copyContent = (text: string, copiedSig: Signal<boolean> | null, label: string) => {
    if (!text) return;
    void Clipboard.writeText(text);
    send({ type: "copy_text", text });
    if (copiedSig) {
      copiedSig.set(true);
      const prevTimer = copyTimers.get(copiedSig);
      if (prevTimer) {
        clearTimeout(prevTimer);
        activeCopyTimers.delete(prevTimer);
      }
      const tid = setTimeout(() => {
        activeCopyTimers.delete(tid);
        copiedSig.set(false);
      }, 1800);
      activeCopyTimers.add(tid);
      copyTimers.set(copiedSig, tid);
    }
    showToast(`✓ copied ${label} (${text.length} chars)`);
    refocusComposer();
  };

  const mergeStatus = (raw: Record<string, unknown>) => {
    const rawPal = raw.palette as Palette | undefined;
    if (rawPal && !samePalette(paletteSig(), rawPal)) {
      paletteSig.set(rawPal);
    }
    if (typeof raw.version === "string" && raw.version !== versionSig()) {
      versionSig.set(raw.version);
    }
    if (typeof raw.updateLatest === "string" && raw.updateLatest !== updateLatestSig()) {
      updateLatestSig.set(raw.updateLatest);
    }
    if (Array.isArray(raw.skills)) {
      const nextSkills = raw.skills.filter((x): x is string => typeof x === "string");
      const cur = skillsSig();
      if (nextSkills.length !== cur.length || nextSkills.some((v, i) => v !== cur[i])) {
        skillsSig.set(nextSkills);
      }
    }
    const prev = status();
    let changed = false;
    let next: Record<string, unknown> | null = null;
    for (const k of RENDERED_STATUS_KEYS) {
      if (!(k in raw)) continue;
      const val = raw[k];
      if ((prev as Record<string, unknown>)[k] !== val) {
        if (!changed) {
          changed = true;
          next = { ...prev };
        }
        next![k] = val;
      }
    }
    if (changed && next) {
      status.set(next as Status);
    }
  };

  const setWorkingState = (verb: string | null, detail = "") => {
    if (!verb) {
      if (workingActive()) {
        batch(() => {
          workingActive.set(false);
          workingVerb.set("");
          workingDetail.set("");
        });
      }
      workingStartedAt = 0;
      return;
    }
    if (!workingActive()) {
      workingStartedAt = Date.now();
    }
    batch(() => {
      if (workingVerb() !== verb) workingVerb.set(verb);
      if (workingDetail() !== detail) workingDetail.set(detail);
      if (!workingActive()) workingActive.set(true);
    });
  };

  const clearStream = () => {
    if (streamTimer) {
      clearTimeout(streamTimer);
      streamTimer = null;
    }
    streamBuf = "";
    streamDirty = false;
    if (streamActive() || streamText() !== "") {
      batch(() => {
        streamActive.set(false);
        streamText.set("");
      });
    }
  };

  const flushStreamUi = () => {
    if (streamTimer) {
      clearTimeout(streamTimer);
      streamTimer = null;
    }
    if (!streamDirty) return;
    streamDirty = false;
    streamText.set(streamBuf);
  };

  // Zero-List-diff streaming: renders into `<List footer>` via Rust incremental `<TextView options={{ streaming: true }} />`.
  const appendStream = (delta: string) => {
    if (!delta) return;
    streamBuf += delta;
    if (!streamActive()) {
      streamDirty = false;
      if (!workingStartedAt) workingStartedAt = Date.now();
      batch(() => {
        if (workingVerb() !== "Streaming") workingVerb.set("Streaming");
        if (workingDetail() !== "") workingDetail.set("");
        if (!workingActive()) workingActive.set(true);
        streamActive.set(true);
        streamText.set(streamBuf);
      });
      return;
    }
    streamDirty = true;
    if (!streamTimer) {
      streamTimer = setTimeout(flushStreamUi, 33);
    }
  };

  const pruneEvictedBlocks = (dropped: TimelineItem[]) => {
    for (const it of dropped) {
      if (it.kind === "action") blockSignals.delete(it.blockId);
    }
  };

  const push = (item: TimelineItem) => {
    items.update((list) => {
      if (list.length >= 1500) {
        const cut = list.length - 1200;
        pruneEvictedBlocks(list.slice(0, cut));
        return [...list.slice(cut), item];
      }
      return [...list, item];
    });
  };

  const replaceStreamWith = (item: TimelineItem) => {
    clearStream();
    push(item);
  };

  const toggleBlockSig = (openSig: Signal<boolean>) => {
    openSig.update((v) => !v);
    refocusComposer();
  };

  const toggleBlock = (blockId?: number) => {
    const targetId = blockId ?? latestBlockId;
    const sig = blockSignals.get(targetId);
    if (sig) {
      sig.update((v) => !v);
    } else if (blockId === undefined) {
      send({ type: "expand_latest_code" });
    }
    refocusComposer();
  };

  const syncCompletionsNow = (text: string) => {
    const nextSlash = text.charCodeAt(0) === 47 && !text.includes("\n") ? text : "";
    let changed = false;
    if (slashQuery() !== nextSlash) {
      slashQuery.set(nextSlash);
      changed = true;
    }
    const nextAt = nextSlash ? null : parseAtFragment(text);
    const curAt = atQuery();
    if (curAt?.start !== nextAt?.start || curAt?.frag !== nextAt?.frag) {
      atQuery.set(nextAt);
      changed = true;
    }
    if (changed && compIndex() !== 0) {
      compIndex.set(0);
    }
  };

  const updateLineCount = () => {
    const next = draftText.length === 0 ? 1 : Math.max(1, Math.min(4, Math.max(explicitLines, wrappedLines)));
    if (next !== lastLineCount) {
      lastLineCount = next;
      lineCount.set(next);
    }
  };

  const syncLineCount = (value: string) => {
    let lines = 1;
    for (let i = 0; i < value.length; i++) {
      if (value.charCodeAt(i) === 10) {
        lines += 1;
        if (lines >= 4) break;
      }
    }
    explicitLines = lines;
    if (!value) wrappedLines = 1;
    updateLineCount();
  };

  let baseLineHeight = 16;

  const handleComposerContentHeight = (height: number) => {
    if (draftText.length === 0) {
      if (height >= 12 && height <= 28) baseLineHeight = height;
      lastMeasuredHeight = 0;
      wrappedLines = 1;
      updateLineCount();
      return;
    }
    if (explicitLines === 1 && draftText.length < 24 && height >= 12 && height <= 28 && height > baseLineHeight) {
      baseLineHeight = height;
    }
    if (height === lastMeasuredHeight) return;
    lastMeasuredHeight = height;
    const unit = Math.max(12, baseLineHeight);
    wrappedLines = Math.max(1, Math.min(4, Math.floor(((height || unit) + unit * 0.25) / unit)));
    updateLineCount();
  };

  const handleComposerChange = (value: string) => {
    // Zero-op fast path: keep user typing 100% native inside Rust <Input> without echoing SetProp("value") back!
    draftText = value;
    compNavigated = false;
    if (histCursor >= 0 && value !== promptHistory[histCursor]) {
      histCursor = -1;
      savedDraft = "";
      histActive.set(false);
    }
    if (value.indexOf("\n") !== -1 || lastLineCount !== 1) {
      syncLineCount(value);
    }
    if (activePred && value && !activePred.toLowerCase().startsWith(value.toLowerCase())) {
      activePred = "";
      prediction.set("");
    }
    const isSlash = value.charCodeAt(0) === 47;
    const hasAt = !isSlash && value.indexOf("@") !== -1;
    if (!isSlash && !hasAt) {
      if (!compActive) return;
      compActive = false;
      if (compTimer) {
        clearTimeout(compTimer);
        compTimer = null;
      }
      batch(() => {
        if (slashQuery() !== "") slashQuery.set("");
        if (atQuery() !== null) atQuery.set(null);
        if (compDismissed()) compDismissed.set(false);
      });
      return;
    }
    compActive = true;
    if (compTimer) {
      clearTimeout(compTimer);
      compTimer = null;
    }
    if (compDismissed()) compDismissed.set(false);
    // Pre-sorted zero-sort matching finishes in <50us for <=1000 files; update synchronously with 0ms delay.
    if (isSlash || workspaceFiles().length <= 1000) {
      syncCompletionsNow(value);
    } else {
      compTimer = setTimeout(() => {
        compTimer = null;
        syncCompletionsNow(draftText);
      }, 20);
    }
  };

  const setComposerText = (next: string, opts?: { suppressCompletions?: boolean; focus?: boolean }) => {
    if (compTimer) {
      clearTimeout(compTimer);
      compTimer = null;
    }
    const suppress = Boolean(opts?.suppressCompletions);
    const prevText = draftText;
    draftText = next;
    wrappedLines = 1;
    lastMeasuredHeight = 0;
    compActive = !suppress && (next.charCodeAt(0) === 47 || next.indexOf("@") !== -1);
    // Force SetProp("value", next) when native Rust buffer diverged from progDraft's last programmatic value.
    if (progDraft() === next && prevText !== next) {
      progDraft.set(prevText || "\u200b");
    }
    batch(() => {
      progDraft.set(next);
      syncLineCount(next);
      if (suppress) {
        compNavigated = false;
        if (slashQuery() !== "") slashQuery.set("");
        if (atQuery() !== null) atQuery.set(null);
        compDismissed.set(true);
      } else {
        compDismissed.set(false);
        syncCompletionsNow(next);
      }
    });
    if (inputRef) {
      if (opts?.focus) inputRef.focus();
      inputRef.setSelection(next.length, next.length);
    }
  };

  const applyCompletion = (entry: CompletionEntry) => {
    if (entry.kind === "file" && entry.atStart !== undefined) {
      const prefix = draftText.slice(0, Math.min(entry.atStart, draftText.length));
      setComposerText(`${prefix}${entry.insert}`);
    } else {
      setComposerText(entry.insert);
    }
  };

  effect(() => {
    if (!workingActive() && !streamActive()) {
      elapsed.set(0);
      spinFrame.set(0);
      return;
    }
    const started = workingStartedAt || Date.now();
    elapsed.set(Math.max(0, Math.floor((Date.now() - started) / 1000)));
    const id = setInterval(() => {
      batch(() => {
        spinFrame.update((f) => (f + 1) & 0x3fffffff);
        const sec = Math.max(0, Math.floor((Date.now() - (workingStartedAt || started)) / 1000));
        if (sec !== elapsed()) elapsed.set(sec);
      });
    }, 100);
    cleanup(() => clearInterval(id));
  });

  const ingestFiles = (raw: unknown) => {
    if (!Array.isArray(raw)) return;
    const mapped: FileEntry[] = [];
    for (const f of raw) {
      if (typeof f === "string") mapped.push({ rel: f, low: f.toLowerCase() });
    }
    // Pre-sort once by path length so @file completion can single-pass early-exit without sorting on keystrokes.
    mapped.sort((a, b) => a.rel.length - b.rel.length);
    workspaceFiles.set(mapped);
  };

  const wsUrl = (process.env as Record<string, string | undefined>).WAZA_TUI_WS;
  if (wsUrl) {
    ws = new WebSocket(wsUrl);
    ws.onopen = () => connected.set(true);
    ws.onclose = () => {
      connected.set(false);
      process.exit(0);
    };
    ws.onmessage = (ev) => {
      let msg: Record<string, unknown>;
      try {
        msg = JSON.parse(typeof ev.data === "string" ? ev.data : "");
      } catch {
        return;
      }
      const t = String(msg.type || "");
      batch(() => {
        if (t === "init") {
          if (msg.status) mergeStatus(msg.status as Record<string, unknown>);
          if (Array.isArray(msg.commands)) {
            commands.set(
              (msg.commands as { cmd: string; help: string }[]).map((c) => {
                const help = c.help.split("  ").slice(-1)[0];
                return {
                  cmd: c.cmd,
                  low: c.cmd.toLowerCase(),
                  help,
                  helpLow: help.toLowerCase(),
                };
              })
            );
          }
          if (msg.dynamicSubs && typeof msg.dynamicSubs === "object") {
            dynamicSubs.set(msg.dynamicSubs as Record<string, [string, string][]>);
          }
          if (Array.isArray(msg.history)) {
            promptHistory.length = 0;
            for (const h of msg.history) {
              if (typeof h === "string" && h.trim()) promptHistory.push(h);
            }
          }
        } else if (t === "init_extra") {
          if (Array.isArray(msg.history)) {
            const loaded: string[] = [];
            for (const h of msg.history) {
              if (typeof h === "string" && h.trim()) loaded.push(h);
            }
            if (loaded.length && promptHistory.length && loaded[loaded.length - 1] === promptHistory[0]) {
              loaded.pop();
            }
            if (loaded.length) {
              promptHistory.unshift(...loaded);
              if (histCursor >= 0) histCursor += loaded.length;
              if (promptHistory.length > MAX_PROMPT_HISTORY) {
                const dropped = promptHistory.length - MAX_PROMPT_HISTORY;
                promptHistory.splice(0, dropped);
                if (histCursor >= 0) {
                  histCursor = Math.max(-1, histCursor - dropped);
                  histActive.set(histCursor >= 0);
                }
              }
            }
          }
          if (msg.dynamicSubs && typeof msg.dynamicSubs === "object") {
            dynamicSubs.update((prev) => ({ ...prev, ...(msg.dynamicSubs as Record<string, [string, string][]>) }));
          }
          if (msg.files) ingestFiles(msg.files);
          if (msg.recentSession && typeof msg.recentSession === "object") {
            const rs = msg.recentSession as Record<string, unknown>;
            if (rs.id && rs.title) {
              recentSession.set({
                id: String(rs.id),
                title: String(rs.title),
                age: String(rs.age || ""),
              });
            }
          }
        } else if (t === "files") {
          ingestFiles(msg.files);
        } else if (t === "dynamic_subs") {
          if (msg.dynamicSubs && typeof msg.dynamicSubs === "object") {
            dynamicSubs.update((prev) => ({ ...prev, ...(msg.dynamicSubs as Record<string, [string, string][]>) }));
          }
        } else if (t === "status") {
          mergeStatus(msg);
        } else if (t === "busy") {
          const isBusy = Boolean(msg.busy);
          busy.set(isBusy);
          if (!isBusy) {
            clearStream();
            setWorkingState(null);
          } else if (!workingActive() && !streamActive()) {
            setWorkingState("Working", "");
          }
        } else if (t === "working") {
          setWorkingState(String(msg.verb || "Working"), String(msg.detail || ""));
        } else if (t === "stream") {
          appendStream(String(msg.text || ""));
        } else if (t === "stream_clear") {
          clearStream();
        } else if (t === "copy") {
          void Clipboard.writeText(String(msg.text || ""));
        } else if (t === "toast") {
          const text = String(msg.text || "");
          const rawTone = String(msg.tone || "success");
          const tone = rawTone === "warn" || rawTone === "dim" ? rawTone : "success";
          if (text) showToast(text, typeof msg.ms === "number" && msg.ms > 0 ? msg.ms : 4500, tone);
        } else if (t === "confirm_close") {
          confirmReq.set(null);
        } else if (t === "pick_close") {
          pickReq.set(null);
        } else if (t === "line_close") {
          lineReq.set(null);
        } else if (t === "sync_state") {
          blockSignals.clear();
          latestBlockId = 0;
          latestBlockFlag?.set(false);
          latestBlockFlag = null;
          latestAnswer = null;
          latestAnswerFlag?.set(false);
          latestAnswerFlag = null;
        } else if (t === "action") {
          if (!busy()) setWorkingState(null);
          const blockId = Number(msg.id || 1);
          const openSig = signal(!Boolean(msg.folded ?? true));
          const isLatestSig = signal(true);
          latestBlockFlag?.set(false);
          latestBlockFlag = isLatestSig;
          blockSignals.set(blockId, openSig);
          latestBlockId = blockId;
          replaceStreamWith({
            id: nextId(),
            kind: "action",
            blockId,
            prose: String(msg.prose || ""),
            code: String(msg.code || ""),
            preview: String(msg.preview || ""),
            lines: Number(msg.lines || 1),
            open: openSig,
            copied: signal(false),
            isLatest: isLatestSig,
          });
        } else if (t === "expand_code") {
          const id = Number(msg.id || 0);
          const sig = blockSignals.get(id);
          if (sig) {
            sig.set(true);
          } else if (msg.code) {
            const src = String(msg.code);
            const openSig = signal(true);
            const bid = id || ++latestBlockId;
            const isNewLatest = bid >= latestBlockId;
            const isLatestSig = signal(isNewLatest);
            if (isNewLatest) {
              latestBlockFlag?.set(false);
              latestBlockFlag = isLatestSig;
            }
            blockSignals.set(bid, openSig);
            latestBlockId = Math.max(latestBlockId, bid);
            const preview =
              typeof msg.preview === "string" && msg.preview
                ? msg.preview
                : (
                    src
                      .split("\n")
                      .map((l) => l.trim())
                      .find((l) => l && !l.startsWith("#")) || ""
                  ).slice(0, 72);
            push({
              id: nextId(),
              kind: "action",
              blockId: bid,
              prose: "",
              code: src,
              preview,
              lines: Number(msg.lines || Math.max(1, src.split("\n").length)),
              open: openSig,
              copied: signal(false),
              isLatest: isLatestSig,
            });
          }
        } else if (t === "answer") {
          if (!busy()) setWorkingState(null);
          const ansText = String(msg.text || "");
          const aid = ++answerSeq;
          const copiedSig = signal(false);
          const isLatestSig = signal(true);
          latestAnswerFlag?.set(false);
          latestAnswerFlag = isLatestSig;
          latestAnswer = { text: ansText, copied: copiedSig };
          replaceStreamWith({ id: nextId(), kind: "answer", answerId: aid, text: ansText, copied: copiedSig, isLatest: isLatestSig });
        } else if (t === "diff") {
          if (!busy()) setWorkingState(null);
          push({ id: nextId(), kind: "diff", text: String(msg.text || ""), copied: signal(false) });
        } else if (t === "output") {
          const rail = formatOutputRail(String(msg.text || ""));
          push({ id: nextId(), kind: "output", ...rail, expanded: signal(false) });
        } else if (t === "sandbox_net_hint") {
          push({ id: nextId(), kind: "sandbox_net_hint", text: String(msg.text || "network blocked by sandbox"), acted: signal(false) });
        } else if (
          t === "user" ||
          t === "say" ||
          t === "dim" ||
          t === "warn" ||
          t === "note" ||
          t === "made" ||
          t === "footer"
        ) {
          if (t === "user" && queuedPrompts().length > 0) {
            queuedPrompts.update((q) => q.slice(1));
          }
          if (!busy()) setWorkingState(null);
          const entry: TimelineItem = { id: nextId(), kind: t, text: String(msg.text || "") };
          if (t === "note") replaceStreamWith(entry);
          else push(entry);
        } else if (t === "prediction") {
          const nextPred = String(msg.text || "");
          if (!draftText || !nextPred || nextPred.toLowerCase().startsWith(draftText.toLowerCase())) {
            activePred = nextPred;
            prediction.set(nextPred);
          }
        } else if (t === "confirm_req") {
          clearStream();
          setWorkingState(null);
          if (progDraft() !== draftText) progDraft.set(draftText);
          confirmExpanded.set(!Boolean(msg.folded ?? true));
          confirmReq.set(msg as unknown as ConfirmReq);
        } else if (t === "pick_req") {
          clearStream();
          setWorkingState(null);
          if (progDraft() !== draftText) progDraft.set(draftText);
          pickReq.set(msg as unknown as PickReq);
        } else if (t === "line_req") {
          clearStream();
          setWorkingState(null);
          if (progDraft() !== draftText) progDraft.set(draftText);
          lineReq.set(msg as unknown as LineReq);
        } else if (t === "clear") {
          clearStream();
          setWorkingState(null);
          items.set([]);
          blockSignals.clear();
          latestBlockId = 0;
          latestBlockFlag = null;
          latestAnswer = null;
          latestAnswerFlag = null;
          activePred = "";
          prediction.set("");
          if (msg.status) mergeStatus(msg.status as Record<string, unknown>);
        } else if (t === "exit") {
          process.exit(0);
        }
      });
    };
  }

  const slashMatches = computed((): CompletionEntry[] => {
    const text = slashQuery();
    if (!text) return [];
    const low = text.toLowerCase();
    const space = low.indexOf(" ");
    if (space === -1) {
      const frag = low.slice(1);
      const b0: CompletionEntry[] = [];
      const b1: CompletionEntry[] = [];
      const b2: CompletionEntry[] = [];
      for (const c of commands()) {
        if (c.low.startsWith(low)) {
          b0.push({ kind: "slash", insert: `${c.cmd} `, label: c.cmd, help: c.help });
        } else if (frag && c.low.includes(frag)) {
          b1.push({ kind: "slash", insert: `${c.cmd} `, label: c.cmd, help: c.help });
        } else if (frag.length >= 2 && c.helpLow.includes(frag)) {
          b2.push({ kind: "slash", insert: `${c.cmd} `, label: c.cmd, help: c.help });
        }
      }
      return [...b0, ...b1, ...b2];
    }
    const base = low.slice(0, space);
    const typed = low.slice(space + 1);
    const subs = dynamicSubs()[base] ?? STATIC_SUBCOMMANDS[base];
    if (!subs) return [];
    const words = typed.split(" ").filter(Boolean);
    const ranked: { entry: CompletionEntry; rank: number }[] = [];
    for (const [sub, help] of subs) {
      const sl = sub.toLowerCase();
      let rank = -1;
      if (sl === typed) rank = 0;
      else if (sl.startsWith(typed)) rank = 1;
      else if (words.every((w) => sl.includes(w))) rank = 2;
      if (rank >= 0) {
        ranked.push({
          rank,
          entry: { kind: "slash", insert: `${base} ${sub}`, label: `${base} ${sub}`, help },
        });
      }
    }
    ranked.sort((a, b) => a.rank - b.rank);
    return ranked.map((r) => r.entry);
  });

  const fileMatches = computed((): CompletionEntry[] => {
    const q = atQuery();
    if (!q) return [];
    const files = workspaceFiles();
    if (!files.length) return [];
    const low = q.frag.toLowerCase();
    const slashLow = `/${low}`;
    // `files` is pre-sorted by rel.length: 3-bucket single pass preserves (rank, length) order across all workspace files.
    const r0: string[] = [];
    const r1: string[] = [];
    const r2: string[] = [];
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      if (!low || f.low.startsWith(low)) {
        r0.push(f.rel);
      } else if (f.low.includes(slashLow)) {
        r1.push(f.rel);
      } else if (f.low.includes(low)) {
        r2.push(f.rel);
      }
    }
    const picked = r0.concat(r1, r2);
    return picked.map((rel) => ({
      kind: "file",
      insert: `@${rel} `,
      label: `@${rel}`,
      help: "file",
      atStart: q.start,
    }));
  });

  let prevCompEntries: CompletionEntry[] = [];
  const completionMatches = computed(() => {
    const next = compDismissed() ? [] : slashMatches().length > 0 ? slashMatches() : fileMatches();
    if (
      next.length === prevCompEntries.length &&
      next.every((e, i) => e.label === prevCompEntries[i].label && e.insert === prevCompEntries[i].insert)
    ) {
      return prevCompEntries;
    }
    prevCompEntries = next;
    return next;
  });

  const submitDraft = (submittedValue?: string) => {
    if (typeof submittedValue === "string") {
      draftText = submittedValue;
    }
    const raw = draftText;
    if (compTimer) {
      clearTimeout(compTimer);
      compTimer = null;
    }
    syncCompletionsNow(raw);
    const val = raw.trim();
    if (!val) {
      if (draftText) setComposerText("");
      return;
    }
    const valLow = val.toLowerCase();
    const matches = completionMatches();
    if (matches.length > 0) {
      const exactSlash = matches.some((m) => m.kind === "slash" && m.insert.trim().toLowerCase() === valLow);
      // Do not hijack bare `/goal ` / `/theme ` / `/jobs ` into subcommand #0 on Enter unless the user arrow-selected one.
      const bareCmdTrailingSpace =
        raw.charCodeAt(0) === 47 &&
        raw.endsWith(" ") &&
        valLow.indexOf(" ") === -1 &&
        !compNavigated &&
        commands().some((c) => c.low === valLow);
      if (!exactSlash && !bareCmdTrailingSpace) {
        const picked = matches[Math.min(compIndex(), matches.length - 1)];
        const exactFile =
          picked.kind === "file" &&
          raw
            .slice(picked.atStart ?? 0)
            .trim()
            .toLowerCase() === picked.insert.trim().toLowerCase();
        if (!exactFile && valLow !== picked.insert.trim().toLowerCase()) {
          applyCompletion(picked);
          return;
        }
      }
    }
    compNavigated = false;
    if (!valLow.startsWith("/connect")) {
      if (promptHistory[promptHistory.length - 1] !== val) {
        promptHistory.push(val);
        if (promptHistory.length > MAX_PROMPT_HISTORY) promptHistory.shift();
      }
    }
    histCursor = -1;
    histActive.set(false);
    savedDraft = "";
    activePred = "";
    setComposerText("");
    prediction.set("");
    if (busy() || workingActive() || streamActive()) {
      queuedPrompts.update((q) => [...q, val]);
    }
    send({ type: "submit", text: val });
    listRef?.scrollToEnd({ animated: false });
  };

  const runQuickCmd = (cmd: string) => {
    if (busy() || workingActive() || streamActive() || modalOpen()) return;
    send({ type: "submit", text: cmd });
    refocusComposer();
  };

  const handleClearQueue = () => {
    if (queuedPrompts().length === 0) return;
    queuedPrompts.set([]);
    send({ type: "clear_queue" });
    refocusComposer();
  };

  const handleEnableNetRetry = (actedSig: Signal<boolean>) => {
    if (actedSig()) return;
    actedSig.set(true);
    if (busy() || workingActive() || streamActive()) {
      send({ type: "interrupt" });
    }
    send({ type: "enable_net_and_retry" });
    showToast("enabling sandbox network & retrying…", 2600, "success");
    refocusComposer();
  };

  const handleClearLine = () => {
    histCursor = -1;
    histActive.set(false);
    savedDraft = "";
    setComposerText("");
  };

  const handleOpenHistory = () => {
    if (modalOpen()) return;
    if (!promptHistory.length) {
      showToast("no prompt history yet", 1800, "dim");
      return;
    }
    if (progDraft() !== draftText) progDraft.set(draftText);
    historyOpen.set(true);
  };

  const applyPrediction = () => {
    const pred = prediction();
    if (!pred) return;
    if (!draftText || pred.toLowerCase().startsWith(draftText.toLowerCase())) {
      activePred = "";
      histCursor = -1;
      histActive.set(false);
      savedDraft = "";
      setComposerText(pred);
      prediction.set("");
    }
  };

  const handleComposerUp = () => {
    if (histCursor < 0) {
      const matches = completionMatches();
      if (matches.length > 0) {
        compNavigated = true;
        compIndex.update((i) => {
          const cur = Math.max(0, Math.min(i, matches.length - 1));
          return cur <= 0 ? matches.length - 1 : cur - 1;
        });
        return;
      }
    }
    if (!promptHistory.length) return;
    if (histCursor < 0) {
      savedDraft = draftText;
      histCursor = promptHistory.length - 1;
    } else if (histCursor > 0) {
      histCursor -= 1;
    } else {
      return;
    }
    histActive.set(histCursor >= 0);
    setComposerText(promptHistory[histCursor], { suppressCompletions: true });
  };

  const handleComposerDown = () => {
    if (histCursor < 0) {
      const matches = completionMatches();
      if (matches.length > 0) {
        compNavigated = true;
        compIndex.update((i) => {
          const cur = Math.max(0, Math.min(i, matches.length - 1));
          return (cur + 1) % matches.length;
        });
        return;
      }
      return;
    }
    if (histCursor >= promptHistory.length - 1) {
      histCursor = -1;
      histActive.set(false);
      const restore = savedDraft;
      savedDraft = "";
      setComposerText(restore);
    } else {
      histCursor += 1;
      histActive.set(true);
      setComposerText(promptHistory[histCursor], { suppressCompletions: true });
    }
  };

  const handleComposerTab = () => {
    const matches = completionMatches();
    if (matches.length > 0) {
      const picked = matches[Math.min(compIndex(), matches.length - 1)];
      applyCompletion(picked);
      return;
    }
    applyPrediction();
  };

  const handleComposerEscape = () => {
    if (completionMatches().length > 0) {
      compDismissed.set(true);
      return;
    }
    if (busy() || workingActive() || streamActive()) {
      send({ type: "interrupt" });
    }
  };

  const handleCopyLatest = () => {
    if (latestAnswer) {
      copyContent(latestAnswer.text, latestAnswer.copied, "answer");
    } else if (connected()) {
      send({ type: "copy_latest_answer" });
    } else {
      showToast("no answer to copy yet", 2000, "warn");
    }
  };

  keymap.bind(
    {
      "ctrl+o": () => {
        if (confirmReq()) {
          confirmExpanded.update((v) => !v);
        } else {
          toggleBlock();
        }
      },
      "shift+tab": () => {
        if (pickReq() || lineReq() || historyOpen()) return;
        send({ type: "cycle_permission" });
      },
      "ctrl+c": () => {
        if (historyOpen()) {
          historyOpen.set(false);
          refocusComposer();
          return;
        }
        if (pickReq()) {
          const req = pickReq()!;
          pickReq.set(null);
          send({ type: "pick_res", reqId: req.reqId, result: null });
          return;
        }
        if (confirmReq()) {
          const req = confirmReq()!;
          confirmReq.set(null);
          send({ type: "confirm_res", reqId: req.reqId, decision: "n" });
          return;
        }
        if (lineReq()) {
          const req = lineReq()!;
          lineReq.set(null);
          send({ type: "line_res", reqId: req.reqId, text: "", cancelled: true });
          return;
        }
        if (busy() || workingActive() || streamActive()) {
          send({ type: "interrupt" });
          return;
        }
        if (draftText.length > 0) {
          histCursor = -1;
          histActive.set(false);
          savedDraft = "";
          setComposerText("");
          return;
        }
        const now = Date.now();
        if (now - lastCtrlCAt < 1500) {
          send({ type: "quit" });
          process.exit(0);
        }
        lastCtrlCAt = now;
        ctrlCHint.set(true);
        if (ctrlCTimer) clearTimeout(ctrlCTimer);
        ctrlCTimer = setTimeout(() => ctrlCHint.set(false), 1500);
      },
      "ctrl+d": () => {
        send({ type: "quit" });
        process.exit(0);
      },
    },
    { when: "always" }
  );

  const hasPrediction = computed(() => Boolean(prediction()));
  const placeholderText = computed(() => {
    if (ctrlCHint()) return "Press Ctrl-C again (or Ctrl-D) to quit";
    const pred = prediction();
    if (pred) return pred;
    if (busy() || workingActive()) return "Type ahead to queue next prompt… (enter to queue, esc to stop)";
    const perm = status().permission;
    if (perm === "ask") return "Ask mode: approve every block before running (shift+tab to cycle)";
    if (perm === "bypass") return "Bypass mode: unsandboxed & auto-approved (shift+tab to cycle)";
    return "Auto mode: sandboxed code auto-approved (shift+tab to cycle)";
  });
  const promptTone = computed(() => {
    const p = paletteSig();
    if (busy() || workingActive()) return p.warn;
    const perm = status().permission;
    if (perm === "bypass") return p.alert;
    if (perm === "ask") return p.warn;
    return p.accent;
  });
  const placeholderTone = computed(() => {
    const p = paletteSig();
    if (ctrlCHint() || busy() || workingActive()) return p.warn;
    if (prediction()) return p.accent;
    const perm = status().permission;
    if (perm === "bypass") return p.alert;
    if (perm === "ask") return p.warn;
    return p.mode === "light" ? "#0c665f" : "#22d3ee";
  });

  const mdStyles = computed(() => buildMdStyles(paletteSig()));
  const hasTimeline = computed(() => items().length > 0);
  const modalOpen = computed(() => Boolean(pickReq() || confirmReq() || lineReq() || historyOpen()));
  const hasCompletions = computed(() => !modalOpen() && completionMatches().length > 0);
  const useSingleNav = computed(() => lineCount() <= 1 || histActive() || hasCompletions());
  const isComposerBusy = computed(() => busy() || workingActive() || streamActive());
  const showWorking = computed(() => workingActive() || streamActive());

  // Fine-grained status rail memos so token/ctx ticks never re-evaluate unrelated buttons or styles.
  const modelText = computed(() => {
    const s = status();
    return `${compactModelLabel(s.model)}${s.effort ? ` ${s.effort}` : ""}`;
  });
  const ctxPctText = computed(() => `ctx ${status().ctxPct}%`);
  const ctxTone = computed(() => {
    const pct = status().ctxPct;
    const p = paletteSig();
    return pct >= 90 ? p.alert : pct >= 70 ? p.warn : p.faint;
  });
  const showCompactBtn = computed(() => status().ctxPct >= 80 && !isComposerBusy() && !modalOpen());
  const toolsText = computed(() => {
    const n = status().tools;
    return n === 1 ? "1 tool" : `${n} tools`;
  });
  const sandboxText = computed(() => {
    const s = status();
    return `${s.sandboxed ? "●" : "○"} ${s.sandbox}`;
  });
  const sandboxTone = computed(() => (status().sandboxed ? paletteSig().faint : paletteSig().warn));
  const permText = computed(() => status().permission);
  const permTone = computed(() => {
    const perm = status().permission;
    const p = paletteSig();
    return perm === "bypass" ? p.alert : perm === "ask" ? p.warn : p.faint;
  });

  return (
    <View style={{ flex: 1, flexDirection: "column", paddingHorizontal: 8, gap: 0, backgroundColor: pageBg(paletteSig()) }}>
      <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingHorizontal: 8, flexShrink: 0 }}>
        <View style={{ flex: 1, minWidth: 0, flexDirection: "row", gap: 8, overflow: "hidden" }}>
          <Text style={{ fontWeight: "bold", color: hasTimeline() ? paletteSig().accent : paletteSig().faint, flexShrink: 0 }}>
            {() => `waza ${versionSig()}`}
          </Text>
          {() =>
            hasTimeline() && status().cwd ? (
              <Text style={{ color: paletteSig().faint, flexShrink: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
                {() => `· ${shortPath(status().cwd || "")}`}
              </Text>
            ) : null
          }
          {() =>
            updateLatestSig() && hasTimeline() ? (
              <Text style={{ color: paletteSig().warn, fontWeight: "bold", flexShrink: 0, numberOfLines: 1 }}>
                {() => `↑ ${updateLatestSig()} · /update`}
              </Text>
            ) : null
          }
          {() =>
            skillsSig().length > 0 ? (
              <Text style={{ color: paletteSig().success, flexShrink: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
                {() => `· ${skillsSig().join(",")}`}
              </Text>
            ) : null
          }
        </View>
        {() => {
          const toast = toastMsg();
          const p = paletteSig();
          if (toast) {
            return (
              <Text
                style={{
                  color: toast.tone === "warn" ? p.warn : toast.tone === "dim" ? p.dim : p.success,
                  flexShrink: 1,
                  numberOfLines: 1,
                  textOverflow: "ellipsis",
                }}
              >
                {toast.text}
              </Text>
            );
          }
          if (!connected()) {
            return <Text style={{ color: p.faint, flexShrink: 0 }}>connecting…</Text>;
          }
          return (
            <Button onPress={() => runQuickCmd("/theme")} hoverStyle={{ backgroundColor: p.selBg }}>
              <Text style={{ color: p.faint, flexShrink: 0, numberOfLines: 1 }}>{() => status().themeLabel}</Text>
            </Button>
          );
        }}
      </View>

      <List
        ref={(r) => {
          listRef = r;
        }}
        each={items()}
        keyExtractor={(it) => it.id}
        empty={
          <WorkbenchBanner
            status={status}
            palette={paletteSig}
            recentSession={recentSession}
            onRunCmd={runQuickCmd}
          />
        }
        footer={
          <View>
            {() =>
              streamActive() ? (
                <StreamingAnswer text={streamText} palette={paletteSig} mdStyles={mdStyles} />
              ) : null
            }
          </View>
        }
        initialScrollAtEnd
        maintainVisibleContentPosition={{ autoscrollToBottomThreshold: 160 }}
        estimatedItemSize={40}
        style={{ flex: 1 }}
        contentStyle={{ gap: 0, paddingBottom: 16 }}
      >
        {(it) => (
          <TimelineRow
            item={it}
            palette={paletteSig}
            mdStyles={mdStyles}
            onToggle={toggleBlockSig}
            onCopy={copyContent}
            onRetry={() => runQuickCmd("/retry")}
            onEnableNetRetry={handleEnableNetRetry}
          />
        )}
      </List>

      {() =>
        showWorking() ? (
          <WorkingStrip
            frame={spinFrame}
            palette={paletteSig}
            verb={workingVerb}
            detail={workingDetail}
            elapsed={elapsed}
            onStop={() => {
              send({ type: "interrupt" });
              refocusComposer();
            }}
          />
        ) : null
      }

      {confirmReq() ? (
        <ConfirmBar
          req={confirmReq()!}
          palette={paletteSig}
          mdStyles={mdStyles}
          expanded={confirmExpanded}
          onCopyLatest={handleCopyLatest}
          onResolve={(decision) => {
            const req = confirmReq();
            if (!req) return;
            confirmReq.set(null);
            send({ type: "confirm_res", reqId: req.reqId, decision });
          }}
        />
      ) : null}

      {pickReq() ? (
        <PickerModal
          req={pickReq()!}
          palette={paletteSig}
          onResolve={(action, origIdx, level) => {
            const req = pickReq();
            if (!req) return;
            pickReq.set(null);
            if (!action || origIdx < 0) {
              send({ type: "pick_res", reqId: req.reqId, result: null });
            } else {
              send({ type: "pick_res", reqId: req.reqId, result: [action, origIdx], level });
            }
          }}
        />
      ) : null}

      {lineReq() ? (
        <LineModal
          req={lineReq()!}
          palette={paletteSig}
          onResolve={(ok, text) => {
            const req = lineReq();
            if (!req) return;
            lineReq.set(null);
            send({ type: "line_res", reqId: req.reqId, text: ok ? text : "", cancelled: !ok });
          }}
        />
      ) : null}

      {historyOpen() ? (
        <HistoryModal
          entries={promptHistory}
          palette={paletteSig}
          onSelect={(chosen) => {
            historyOpen.set(false);
            if (chosen !== null) {
              histCursor = -1;
              histActive.set(false);
              savedDraft = "";
              setComposerText(chosen, { suppressCompletions: true, focus: true });
            } else {
              refocusComposer();
            }
          }}
        />
      ) : null}

      {() => {
        const q = queuedPrompts();
        if (!q.length || modalOpen()) return null;
        const p = paletteSig();
        const head = q[0].replace(/\s+/g, " ").trim();
        return (
          <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingHorizontal: 8, flexShrink: 0 }}>
            <Text style={{ color: p.warn, flex: 1, numberOfLines: 1, textOverflow: "ellipsis" }}>
              {`↳ queued (${q.length}): ${head}`}
            </Text>
            <Button
              testID="clear-queue-btn"
              onPress={handleClearQueue}
              hoverStyle={{ backgroundColor: p.selBg }}
              activeStyle={{ backgroundColor: p.surface }}
            >
              <Text style={{ color: p.dim, flexShrink: 0 }}>clear</Text>
            </Button>
          </View>
        );
      }}

      {!modalOpen() ? (
        <View style={{ position: "relative", flexShrink: 0 }}>
          {hasCompletions() ? (
            <CompletionPopup
              entries={completionMatches}
              index={compIndex}
              lineCount={lineCount}
              palette={paletteSig}
              onSelect={(entry) => {
                applyCompletion(entry);
                refocusComposer();
              }}
            />
          ) : null}
          <ComposerBox
            progDraft={progDraft}
            getDraft={() => draftText}
            lineCount={lineCount}
            useSingleNav={useSingleNav}
            palette={paletteSig}
            busy={isComposerBusy}
            placeholder={placeholderText}
            placeholderTone={placeholderTone}
            promptTone={promptTone}
            hasPrediction={hasPrediction}
            queued={queuedCount}
            modelText={modelText}
            ctxPctText={ctxPctText}
            ctxTone={ctxTone}
            showCompactBtn={showCompactBtn}
            toolsText={toolsText}
            sandboxText={sandboxText}
            sandboxTone={sandboxTone}
            permText={permText}
            permTone={permTone}
            onRunCmd={runQuickCmd}
            onCyclePerm={() => {
              if (!modalOpen()) send({ type: "cycle_permission" });
              refocusComposer();
            }}
            onRef={(r) => {
              inputRef = r;
            }}
            onChange={handleComposerChange}
            onContentHeight={handleComposerContentHeight}
            onSubmit={submitDraft}
            onUp={handleComposerUp}
            onDown={handleComposerDown}
            onTab={handleComposerTab}
            onEscape={handleComposerEscape}
            onCopyLatest={handleCopyLatest}
            onClearLine={handleClearLine}
            onHistorySearch={handleOpenHistory}
          />
        </View>
      ) : null}
    </View>
  );
}

mount(App);
