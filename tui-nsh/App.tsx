// waza TUI frontend built on longbridge/nsh.
// Connects over loopback WebSocket (WAZA_TUI_WS) to Python's RpcUi bridge.
import { batch, cleanup, Clipboard, computed, effect, host, keymap, List, mount, Scroll, signal, Text, View } from "nsh";
import type { InputRef, JSX, ListRef, ScrollRef, Signal } from "nsh";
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

function inkColor(p: Palette): string {
  return p.mode === "light" ? "#000000" : "#ffffff";
}

function buildMdStyles(p: Palette, dimBody = false): TextViewStyles {
  const strongColor = inkColor(p);
  return {
    root: { color: dimBody ? p.dim : p.text },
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

function shortPath(raw: string): string {
  if (!raw) return "";
  return raw.replace(/^\/(?:Users|home)\/[^/]+/, "~");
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
      <Text style={{ color: props.palette().dim, flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
        {() => {
          const detail = props.detail();
          if (detail) return detail;
          const verb = props.verb();
          if ((verb.startsWith("Thinking") || verb === "Working") && props.elapsed() >= 3) {
            return "waiting for first token…";
          }
          return "";
        }}
      </Text>
      <Text style={{ color: props.palette().faint, flexShrink: 0 }}>{() => `${props.elapsed()}s`}</Text>
      <Button
        testID="working-stop-btn"
        onPress={props.onStop}
        style={{ flexShrink: 0 }}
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
  sandboxNet?: boolean;
  permission: string;
  themeLabel: string;
  cwd?: string;
  updateLatest?: string;
  goalActive?: boolean;
  goalRound?: number;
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
  "sandboxNet",
  "permission",
  "themeLabel",
  "cwd",
  "updateLatest",
  "goalActive",
  "goalRound",
];

type RecentSession = {
  id: string;
  title: string;
  age: string;
};

type AnswerTimelineItem = {
  id: string;
  kind: "answer";
  answerId: number;
  text: Signal<string>;
  streaming: Signal<boolean>;
  isProse: Signal<boolean>;
  copied: Signal<boolean>;
  isLatest: Signal<boolean>;
};

type TimelineItem =
  | { id: string; kind: "user" | "say" | "dim" | "warn" | "note" | "made" | "footer"; text: string }
  | { id: string; kind: "output"; raw: string; preview: string; full?: string; extraLines: number; expanded: Signal<boolean> }
  | { id: string; kind: "sandbox_net_hint"; text: string; acted: Signal<boolean> }
  | AnswerTimelineItem
  | { id: string; kind: "diff"; text: string; fenced?: string; copied: Signal<boolean> }
  | {
      id: string;
      kind: "action";
      blockId: number;
      prose: string;
      compactTop?: boolean;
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
type ConfirmRisk = { level: "low" | "medium" | "high"; tags: string[]; summary: string };
type ConfirmReq = { reqId: string; index: number; code: string; risk?: ConfirmRisk };
type LineReq = { reqId: string; prompt: string; secret: boolean; default?: string };

const STATIC_SUBCOMMANDS: Record<string, [string, string][]> = {
  "/sandbox": [
    ["e2b", "switch to remote E2B cloud microVM sandbox"],
    ["daytona", "switch to remote Daytona cloud workspace sandbox"],
    ["sync", "upload workspace files into active cloud sandbox"],
    ["pull", "download a file from active cloud sandbox"],
    ["net on", "enable local OS sandbox with network access"],
    ["net off", "disable network inside local OS sandbox"],
    ["on", "enable local OS sandbox"],
    ["read-only", "OS-enforced read-only local sandbox (workspace writes blocked)"],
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
    ["rm", "remove a pinned note by number"],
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
    ["history", "show the tool mutation journal (versions & retirements)"],
    ["rollback", "restore a prior verified version of a tool"],
    ["approve", "approve a saved tool to run outside the sandbox"],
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
  "/memory": [
    ["list", "list project and global saved memories"],
    ["add", "save a project-scoped memory across sessions"],
    ["global", "save a global user memory across all projects"],
    ["search", "search saved memories"],
    ["rm", "remove a memory by ID (e.g. p1 or g1)"],
    ["clear", "clear saved memories (project, global, or all)"],
  ],
  "/mcp": [
    ["list", "list configured external stdio MCP servers"],
    ["tools", "inspect tools exposed by configured MCP servers"],
    ["trust", "approve a project MCP server from .waza/mcp.json"],
    ["add", "register an external stdio MCP server"],
    ["rm", "remove an external MCP server"],
    ["reload", "restart and reload configured MCP servers"],
  ],
  "/worktree": [
    ["list", "list active git worktrees"],
    ["new", "create and switch to an isolated git worktree"],
    ["switch", "switch to another worktree or main"],
    ["rm", "remove an inactive git worktree"],
  ],
  "/update": [
    ["check", "check latest release without installing"],
    ["now", "check and upgrade immediately"],
  ],
};
STATIC_SUBCOMMANDS["/mem"] = STATIC_SUBCOMMANDS["/memory"];
STATIC_SUBCOMMANDS["/wt"] = STATIC_SUBCOMMANDS["/worktree"];
STATIC_SUBCOMMANDS["/pins"] = STATIC_SUBCOMMANDS["/pin"];

function CopyButton(props: {
  testID?: string;
  copied: Signal<boolean>;
  label: string;
  copiedLabel: string;
  palette: Palette;
  onPress: () => void;
}) {
  return (
    <Button
      testID={props.testID}
      onPress={props.onPress}
      hoverStyle={{ backgroundColor: props.palette.surface }}
      activeStyle={{ backgroundColor: props.palette.selBg }}
    >
      {() => {
        const isCopied = props.copied();
        return (
          <Text style={{ color: isCopied ? props.palette.success : props.palette.faint, fontWeight: isCopied ? "bold" : "normal" }}>
            {isCopied ? props.copiedLabel : props.label}
          </Text>
        );
      }}
    </Button>
  );
}

function ModalFrame(props: { borderColor: () => string; children: JSX.Element }) {
  return (
    <View
      style={{
        flexDirection: "column",
        flexShrink: 0,
        gap: 0,
        paddingHorizontal: 16,
        borderWidth: 1,
        borderColor: props.borderColor(),
        borderRadius: 6,
      }}
    >
      {props.children}
    </View>
  );
}

function ModalInputRow(props: {
  testID?: string;
  glyph: string;
  placeholder: string;
  defaultValue?: string;
  masked?: boolean;
  canvasPalette: () => Palette;
  accentPalette: () => Palette;
  onChange: (value: string) => void;
  onSubmit: (text?: string) => void;
}) {
  const initVal = props.defaultValue || "";
  return (
    <View style={{ height: 16, flexDirection: "row", alignItems: "center", gap: 8 }}>
      <View
        style={{
          height: 16,
          flex: 1,
          minWidth: 0,
          flexDirection: "row",
          alignItems: "center",
          gap: 8,
          paddingRight: 8,
          backgroundColor: pageBg(props.canvasPalette()),
          borderRightWidth: 1,
          borderRightColor: pageBg(props.canvasPalette()),
        }}
      >
        <Text style={{ color: props.accentPalette().accent, fontWeight: "bold", flexShrink: 0 }}>{props.glyph}</Text>
        <View style={{ flex: 1, minWidth: 0, height: 16 }}>
          <Input
            ref={(r) => {
              if (r && initVal) r.setSelection(initVal.length, initVal.length);
            }}
            testID={props.testID}
            role="adjustable"
            scrollbar={false}
            autoFocus
            autoCorrect={false}
            autoCapitalize="none"
            defaultValue={initVal}
            onChange={({ value }) => props.onChange(value)}
            onSubmit={({ text }) => props.onSubmit(text)}
            submitBehavior="submit"
            masked={Boolean(props.masked)}
            placeholder={props.placeholder}
            style={{
              flex: 1,
              height: 16,
              color: inkColor(props.canvasPalette()),
              placeholderColor: props.canvasPalette().dim,
              caretColor: props.accentPalette().accent,
            }}
          />
        </View>
      </View>
    </View>
  );
}

const MODAL_SLOTS = [0, 1, 2, 3, 4, 5, 6];

function createWindowedList<T>(rows: () => T[], index: Signal<number>, pageSize = MODAL_SLOTS.length) {
  const move = (delta: number, wrap: boolean) => {
    const len = rows().length;
    if (len <= 0) return;
    index.update((i) => {
      const cur = Math.max(0, Math.min(i, len - 1));
      if (wrap) return (cur + delta + len) % len;
      return Math.max(0, Math.min(len - 1, cur + delta));
    });
  };
  const win = computed(() => {
    const list = rows();
    const total = list.length;
    const cur = total > 0 ? Math.max(0, Math.min(index(), total - 1)) : 0;
    const top = Math.max(0, Math.min(cur - Math.floor(pageSize / 2), Math.max(0, total - pageSize)));
    const visible = Math.min(pageSize, Math.max(0, total - top));
    return { total, cur, top, visible, above: top, below: Math.max(0, total - (top + visible)) };
  });
  return {
    move,
    total: computed(() => win().total),
    cur: computed(() => win().cur),
    top: computed(() => win().top),
    visible: computed(() => win().visible),
    above: computed(() => win().above),
    below: computed(() => win().below),
  };
}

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
  // Strip any leading provider/ (and openrouter/<vendor>/) prefix + gateway " → served" suffix for compact status rail display.
  const arrow = raw.indexOf(" → ");
  const head = arrow > 0 ? raw.slice(arrow + 3).trim() : raw;
  const lastSlash = head.lastIndexOf("/");
  if (lastSlash > 0 && head.length - lastSlash - 1 >= 4) {
    return head.slice(lastSlash + 1);
  }
  return head;
}

const DRAFT_URL_RE = /https?:\/\/\S/i;

function maskQueuedPrompt(raw: string): string {
  const s = raw.replace(/\s+/g, " ").trim();
  const m = /^(\/connect\s+\S+)\s+(.+)$/i.exec(s);
  if (m) return `${m[1]} ••••`;
  return s;
}

const INSTANT_SLASH_CMDS = new Set([
  "/help",
  "/cost",
  "/usage",
  "/clear",
  "/doctor",
  "/perf",
  "/speed",
  "/undo",
  "/retry",
  "/exit",
  "/quit",
  "/stop",
  "/cancel",
  "/model",
  "/connect",
  "/permission",
  "/permissions",
  "/import",
  "/theme",
  "/resume",
  "/compact",
  "/goal",
  "/test",
  "/fix",
  "/copy",
  "/share",
  "/export",
  "/fork",
  "/init",
  "/learn",
  "/diff",
  "/context",
  "/tools",
  "/memory",
  "/mem",
  "/mcp",
  "/worktree",
  "/wt",
  "/plan",
  "/review",
  "/commit",
  "/sandbox",
  "/skills",
  "/skill",
  "/checkpoint",
  "/rewind",
  "/pin",
  "/pins",
  "/vars",
  "/var",
  "/jobs",
  "/update",
]);

const EFFORT_LEVELS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"] as const;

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

function renderOutputRail(raw: string): string {
  const lines = raw.split("\n");
  return lines.map((ln, idx) => (idx === 0 ? `⎿ ${ln}` : `│ ${ln}`)).join("\n");
}

function formatOutputRail(raw: string): { raw: string; preview: string; full?: string; extraLines: number } {
  const lines = raw.split("\n");
  if (lines.length <= 16) {
    const rendered = lines.map((ln, idx) => (idx === 0 ? `⎿ ${ln}` : `│ ${ln}`)).join("\n");
    return { raw, preview: rendered, full: rendered, extraLines: 0 };
  }
  const preview = lines
    .slice(0, 16)
    .map((ln, idx) => (idx === 0 ? `⎿ ${ln}` : `│ ${ln}`))
    .join("\n");
  return { raw, preview, extraLines: lines.length - 16 };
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
          <Text style={{ color: props.palette().text, fontWeight: "bold", flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
            python-first coding agent
          </Text>
        </View>
        <View style={{ flexDirection: "row", gap: 24 }}>
          <Text style={{ fontWeight: "bold", color: props.palette().accent, flexShrink: 0 }}>█ █ █  █▄▄█   ▄▀   █▄▄█</Text>
          <Text style={{ color: props.palette().faint, flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
            {() => shortPath(props.status().cwd || "") || "~/.waza"}
          </Text>
        </View>
        <View style={{ flexDirection: "row", gap: 24 }}>
          <Text style={{ fontWeight: "bold", color: props.palette().accent, flexShrink: 0 }}>▀▄▀▄▀  █  █  █▄▄▄  █  █</Text>
          <Text style={{ color: props.palette().faint, flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
            !shell · /py · @file
          </Text>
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

// Isolated reactive answer row: streams deltas in-place on the tail List item and finalizes without unmounting TextView.
function AnswerItemRow(props: {
  item: AnswerTimelineItem;
  palette: () => Palette;
  mdStyles: () => TextViewStyles;
  proseMdStyles: () => TextViewStyles;
  onCopy: (text: string, copiedSig: Signal<boolean>, label: string) => void;
  onRetry: () => void;
}) {
  return (
    <View style={{ flexDirection: "column", paddingTop: 16 }}>
      <View style={{ flexDirection: "row", gap: 8 }}>
        <Text
          style={{
            color: props.item.isProse() ? "transparent" : props.palette().accent,
            fontWeight: "bold",
            flexShrink: 0,
            width: 8,
          }}
        >
          {() => (props.item.isProse() ? " " : "●")}
        </Text>
        <View style={{ flex: 1, minWidth: 0, userSelect: "text" }}>
          <TextView
            markdown={props.item.text()}
            options={{ streaming: props.item.streaming() }}
            styles={props.item.isProse() ? props.proseMdStyles() : props.mdStyles()}
          />
        </View>
      </View>
      {() =>
        !props.item.streaming() && !props.item.isProse() ? (
          <View style={{ flexDirection: "row", gap: 8 }}>
            <View style={{ width: 8, flexShrink: 0 }} />
            <View style={{ flexDirection: "row", gap: 8 }}>
              <CopyButton
                testID={`copy-answer-${props.item.answerId}`}
                copied={props.item.copied}
                label="copy"
                copiedLabel="✓ copied"
                palette={props.palette()}
                onPress={() => props.onCopy(props.item.text(), props.item.copied, "answer")}
              />
              {() =>
                props.item.isLatest() ? (
                  <View style={{ flexDirection: "row", gap: 8 }}>
                    <Text style={{ color: props.palette().border, flexShrink: 0 }}>·</Text>
                    <Button
                      testID={`retry-answer-${props.item.answerId}`}
                      onPress={props.onRetry}
                      hoverStyle={{ backgroundColor: props.palette().surface }}
                      activeStyle={{ backgroundColor: props.palette().selBg }}
                    >
                      <Text style={{ color: props.palette().faint }}>retry</Text>
                    </Button>
                  </View>
                ) : null
              }
            </View>
          </View>
        ) : null
      }
    </View>
  );
}

function TimelineRow(props: {
  item: () => TimelineItem;
  palette: () => Palette;
  mdStyles: () => TextViewStyles;
  proseMdStyles: () => TextViewStyles;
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
                <Text style={{ color: inkColor(p), fontWeight: "bold", flex: 1, minWidth: 0, userSelect: "text" }}>
                  {it.text}
                </Text>
              </View>
            </View>
          );
        }
        if (it.kind === "answer") {
          return (
            <AnswerItemRow
              item={it}
              palette={props.palette}
              mdStyles={props.mdStyles}
              proseMdStyles={props.proseMdStyles}
              onCopy={props.onCopy}
              onRetry={props.onRetry}
            />
          );
        }
        if (it.kind === "action") {
          const openSig = it.open;
          const proseMds = props.proseMdStyles();
          return (
            <View style={{ flexDirection: "column", paddingTop: it.compactTop ? 0 : 16 }}>
              {it.prose ? (
                <View style={{ flexDirection: "row", gap: 8 }}>
                  <View style={{ width: 8, flexShrink: 0 }} />
                  <View style={{ flex: 1, minWidth: 0, userSelect: "text" }}>
                    <TextView markdown={it.prose} styles={proseMds} />
                  </View>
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
                  <Text style={{ color: p.dim, flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
                    {it.preview ? `· ${it.preview}` : ""}
                  </Text>
                  <Text style={{ color: p.faint, flexShrink: 0 }}>
                    {() => (it.isLatest() ? `${it.lines}L · ctrl+o` : `${it.lines}L`)}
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
                      <CopyButton
                        testID={`copy-code-${it.blockId}`}
                        copied={it.copied}
                        label="copy code"
                        copiedLabel="✓ copied code"
                        palette={p}
                        onPress={() => props.onCopy(it.code, it.copied, `py #${it.blockId}`)}
                      />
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
                <Text style={{ color: p.dim, flex: 1, minWidth: 0, userSelect: "text" }}>
                  {() => (it.expanded() ? (it.full ??= renderOutputRail(it.raw)) : it.preview)}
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
              <Text style={{ color: p.faint, flex: 1, minWidth: 0 }}>{it.text}</Text>
            </View>
          );
        }
        if (it.kind === "sandbox_net_hint") {
          return (
            <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingTop: 16 }}>
              <View style={{ flex: 1, minWidth: 0, flexDirection: "row", gap: 8, overflow: "hidden" }}>
                <Text style={{ color: p.warn, fontWeight: "bold", flexShrink: 0 }}>▲</Text>
                <Text style={{ color: p.warn, flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
                  {`${it.text} · /sandbox net on`}
                </Text>
              </View>
              <Button
                testID="enable-net-retry-btn"
                onPress={() => props.onEnableNetRetry(it.acted)}
                style={{ flexShrink: 0 }}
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
                <Text style={{ color: p.warn, flex: 1, minWidth: 0 }}>{it.text}</Text>
              </View>
              {canRetry ? (
                <Button
                  onPress={props.onRetry}
                  style={{ flexShrink: 0 }}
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
              <Text style={{ color: p.success, fontWeight: "bold", flex: 1, minWidth: 0 }}>{clean}</Text>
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
                  <CopyButton
                    copied={it.copied}
                    label="copy diff"
                    copiedLabel="✓ copied diff"
                    palette={p}
                    onPress={() => props.onCopy(it.text, it.copied, "diff")}
                  />
                </View>
              </View>
            </View>
          );
        }
        if (it.kind === "note") {
          const proseMds = props.proseMdStyles();
          return (
            <View style={{ flexDirection: "row", gap: 8, paddingTop: 8 }}>
              <View style={{ width: 8, flexShrink: 0 }} />
              <View style={{ flex: 1, minWidth: 0, userSelect: "text" }}>
                <TextView markdown={it.text} styles={proseMds} />
              </View>
            </View>
          );
        }
        return (
          <View style={{ flexDirection: "row", gap: 8 }}>
            <View style={{ width: 8, flexShrink: 0 }} />
            <Text style={{ color: it.kind === "say" ? p.text : p.faint, flex: 1, minWidth: 0, userSelect: "text" }}>
              {it.text}
            </Text>
          </View>
        );
      }}
    </View>
  );
}

// ConfirmBar hotkeys arm only after this long without a keystroke, so type-ahead can't answer a block nobody has seen.
const CONFIRM_ARM_MS = 500;
const CONFIRM_CODE_MAX_H = 240;

// Every printable keystroke as nsh/keymap names it (US layout, as the terminal host reports keys) and the text it types:
// while a ConfirmBar is up the composer is hidden, so these carry type-ahead back into the draft.
const TYPE_AHEAD_KEYS: [string, string][] = (() => {
  const out: [string, string][] = [["space", " "]];
  for (const c of "abcdefghijklmnopqrstuvwxyz") out.push([c, c], [`shift+${c}`, c.toUpperCase()]);
  const shiftedDigits = ")!@#$%^&*(";
  for (let d = 0; d < 10; d++) out.push([String(d), String(d)], [`shift+${d}`, shiftedDigits[d]]);
  const punct: [string, string, string][] = [
    ["`", "`", "~"],
    ["minus", "-", "_"],
    ["plus", "=", "+"],
    ["[", "[", "{"],
    ["]", "]", "}"],
    ["\\", "\\", "|"],
    [";", ";", ":"],
    ["'", "'", '"'],
    [",", ",", "<"],
    [".", ".", ">"],
    ["/", "/", "?"],
  ];
  for (const [k, plain, shifted] of punct) out.push([k, plain], [`shift+${k}`, shifted]);
  return out;
})();

function ConfirmHotkeys(props: {
  armed: () => boolean;
  onResolve: (d: "y" | "n" | "a" | "cancel") => void;
  onOpenFeedback: () => void;
  onTypeAhead: (text: string | null) => void;
  onCopy: () => void;
  onScrollDelta: (delta: number) => void;
  onScrollPage: (dir: -1 | 1) => void;
  onScrollHome: () => void;
  onScrollEnd: () => void;
}) {
  const answer = (decision: "y" | "n" | "a" | "cancel", text: string) => () => {
    if (props.armed()) props.onResolve(decision);
    else props.onTypeAhead(text);
  };
  const bindings: Record<string, () => void> = {};
  for (const [keystroke, text] of TYPE_AHEAD_KEYS) bindings[keystroke] = () => props.onTypeAhead(text);
  Object.assign(bindings, {
    y: answer("y", "y"),
    n: answer("n", "n"),
    f: () => {
      if (props.armed()) props.onOpenFeedback();
      else props.onTypeAhead("f");
    },
    "shift+a": answer("a", "A"),
    return: answer("y", ""),
    escape: answer("cancel", ""),
    "ctrl+y": props.onCopy,
  });
  keymap.bind(bindings, { when: "always" });
  keymap.bind(
    {
      backspace: () => props.onTypeAhead(null),
      up: () => props.onScrollDelta(-16),
      down: () => props.onScrollDelta(16),
      pageup: () => props.onScrollPage(-1),
      pagedown: () => props.onScrollPage(1),
      home: props.onScrollHome,
      end: props.onScrollEnd,
    },
    { when: "always", repeat: true }
  );
  return null;
}

function ConfirmFeedbackEscape(props: { onBack: () => void }) {
  keymap.bind({ escape: props.onBack }, { when: "always" });
  return null;
}

function ConfirmBar(props: {
  req: ConfirmReq;
  palette: () => Palette;
  mdStyles: () => TextViewStyles;
  expanded: Signal<boolean>;
  feedbackMode: Signal<boolean>;
  armed: () => boolean;
  onResolve: (d: "y" | "n" | "a" | "cancel" | "feedback", feedback?: string) => void;
  // A key that did not answer: `text` goes into the composer draft (null: backspace) and the arming window restarts.
  onTypeAhead: (text: string | null) => void;
  onCopyCode: (code: string, blockIndex: number) => void;
}) {
  let scrollRef: ScrollRef | null = null;
  let feedbackDraft = "";
  const feedbackMode = props.feedbackMode;
  const scrollY = signal(0);
  const viewH = signal(0);
  const contentH = signal(0);
  const maxScroll = () => Math.max(0, contentH() - viewH());
  const scrollTo = (y: number) => {
    if (!scrollRef || !props.expanded()) return;
    const next = Math.max(0, Math.min(maxScroll(), y));
    scrollRef.scrollTo({ y: next, animated: false });
    scrollY.set(next);
  };
  const page = () => Math.max(16, viewH() - 16);
  const moreLines = computed(() => (props.expanded() ? Math.ceil((maxScroll() - scrollY()) / 16) : 0));

  effect(() => {
    // Toggling expanded remounts <Scroll> at y=0, so keep scrollY in sync.
    props.expanded();
    scrollY.set(0);
  });

  const codeLines = props.req.code.split("\n");
  const risk = props.req.risk;
  const isHighRisk = risk?.level === "high";
  return (
    <ModalFrame borderColor={() => (isHighRisk ? props.palette().alert : props.palette().warn)}>
      {() =>
        feedbackMode() ? (
          <ConfirmFeedbackEscape onBack={() => feedbackMode.set(false)} />
        ) : (
          <ConfirmHotkeys
            armed={props.armed}
            onResolve={(d) => props.onResolve(d)}
            onOpenFeedback={() => {
              feedbackDraft = "";
              feedbackMode.set(true);
            }}
            onTypeAhead={props.onTypeAhead}
            onCopy={() => props.onCopyCode(props.req.code, props.req.index)}
            onScrollDelta={(delta) => scrollTo(scrollY() + delta)}
            onScrollPage={(dir) => scrollTo(scrollY() + dir * page())}
            onScrollHome={() => scrollTo(0)}
            onScrollEnd={() => scrollTo(maxScroll())}
          />
        )
      }
      <View style={{ flexDirection: "row", gap: 8, overflow: "hidden" }}>
        <Text style={{ fontWeight: "bold", color: isHighRisk ? props.palette().alert : props.palette().warn, flexShrink: 0 }}>
          {`Approve py #${props.req.index} (${codeLines.length}L)`}
        </Text>
        {risk?.summary ? (
          <Text
            style={{
              color:
                risk.level === "high"
                  ? props.palette().alert
                  : risk.level === "low"
                    ? props.palette().success
                    : props.palette().dim,
              fontWeight: risk.level === "high" ? "bold" : "normal",
              flex: 1,
              minWidth: 0,
              numberOfLines: 1,
              textOverflow: "ellipsis",
            }}
          >
            {`· ${risk.summary}`}
          </Text>
        ) : null}
      </View>
      {() =>
        props.expanded() ? (
          <Scroll
            ref={(r) => {
              scrollRef = r;
            }}
            style={{ maxHeight: CONFIRM_CODE_MAX_H }}
            onLayout={({ bounds }) => viewH.set(bounds.size.height)}
            onScroll={({ offset, contentSize, size }) => {
              scrollY.set(offset.y);
              contentH.set(contentSize.height);
              viewH.set(size.height);
            }}
          >
            <View onLayout={({ bounds }) => contentH.set(bounds.size.height)}>
              <TextView markdown={fencedMarkdown("python", props.req.code)} styles={props.mdStyles()} />
            </View>
          </Scroll>
        ) : null
      }
      {() =>
        moreLines() > 0 ? (
          <Text style={{ color: props.palette().faint }}>{`↓ ${moreLines()} more lines · pgdn / ↓ to scroll`}</Text>
        ) : null
      }
      {() =>
        feedbackMode() ? (
          <ModalInputRow
            testID="confirm-feedback"
            glyph="›"
            placeholder="tell waza what to do instead · enter send · esc back"
            canvasPalette={props.palette}
            accentPalette={props.palette}
            onChange={(value) => {
              feedbackDraft = value;
            }}
            onSubmit={(text) => {
              const fb = (text ?? feedbackDraft).trim();
              if (fb) props.onResolve("feedback", fb);
              else feedbackMode.set(false);
            }}
          />
        ) : (
          <View style={{ flexDirection: "column", gap: 0 }}>
            {() =>
              props.armed() ? null : (
                <Text style={{ color: props.palette().faint }}>keys arm after a pause in typing · typed text stays in your draft</Text>
              )
            }
            <View style={{ flexDirection: "row", flexWrap: "wrap", gap: 16 }}>
              <Button
                onPress={() => props.onResolve("y")}
                style={{ flexShrink: 0 }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
                activeStyle={{ backgroundColor: props.palette().surface }}
              >
                <Text style={{ color: props.palette().success, fontWeight: "bold", flexShrink: 0 }}>[y] run</Text>
              </Button>
              <Button
                onPress={() => props.onResolve("n")}
                style={{ flexShrink: 0 }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
                activeStyle={{ backgroundColor: props.palette().surface }}
              >
                <Text style={{ color: props.palette().dim, flexShrink: 0 }}>[n] skip</Text>
              </Button>
              <Button
                onPress={() => {
                  feedbackDraft = "";
                  feedbackMode.set(true);
                }}
                style={{ flexShrink: 0 }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
                activeStyle={{ backgroundColor: props.palette().surface }}
              >
                <Text style={{ color: props.palette().warn, flexShrink: 0 }}>[f] guide</Text>
              </Button>
              <Button
                onPress={() => props.onResolve("a")}
                style={{ flexShrink: 0 }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
                activeStyle={{ backgroundColor: props.palette().surface }}
              >
                <Text style={{ color: props.palette().accent, flexShrink: 0 }}>[shift+a] auto session</Text>
              </Button>
              <Button
                onPress={() => props.onResolve("cancel")}
                style={{ flexShrink: 0 }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
                activeStyle={{ backgroundColor: props.palette().surface }}
              >
                <Text style={{ color: props.palette().alert, flexShrink: 0 }}>[esc] stop</Text>
              </Button>
              <Button
                onPress={() => props.expanded.update((v) => !v)}
                style={{ flexShrink: 0 }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
                activeStyle={{ backgroundColor: props.palette().surface }}
              >
                <Text style={{ color: props.palette().faint, flexShrink: 0 }}>{() => (props.expanded() ? "[ctrl+o] hide code" : "[ctrl+o] view code")}</Text>
              </Button>
              <Button
                onPress={() => props.onCopyCode(props.req.code, props.req.index)}
                style={{ flexShrink: 0 }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
                activeStyle={{ backgroundColor: props.palette().surface }}
              >
                <Text style={{ color: props.palette().faint, flexShrink: 0 }}>[ctrl+y] copy</Text>
              </Button>
            </View>
          </View>
        )
      }
    </ModalFrame>
  );
}

function EffortLevelNav(props: { onStep: (delta: number) => void }) {
  keymap.bind(
    {
      left: () => props.onStep(-1),
      right: () => props.onStep(1),
    },
    { when: "always", repeat: true }
  );
  return null;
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
    titleLow: opt.title.toLowerCase(),
    hay: `${opt.title} ${String(opt.value ?? "")} ${opt.group} ${opt.note}`.toLowerCase(),
  }));

  const filtered = computed(() => {
    const q = filter().trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!q.length) return indexed;
    const lead = q[0];
    const r0: typeof indexed = [];
    const r1: typeof indexed = [];
    const r2: typeof indexed = [];
    for (const row of indexed) {
      if (!q.every((w) => row.hay.includes(w))) continue;
      if (row.titleLow.startsWith(lead)) r0.push(row);
      else if (row.titleLow.includes(lead)) r1.push(row);
      else r2.push(row);
    }
    return [...r0, ...r1, ...r2];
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

  const PAGE = MODAL_SLOTS.length;
  const win = createWindowedList(filtered, pickIndex, PAGE);
  const bindings: Record<string, () => void> = {
    up: () => win.move(-1, true),
    "ctrl+p": () => win.move(-1, true),
    down: () => win.move(1, true),
    "ctrl+n": () => win.move(1, true),
    pageup: () => win.move(-PAGE, false),
    pagedown: () => win.move(PAGE, false),
    escape: () => props.onResolve(null, -1, null),
  };
  if (hasLevels) {
    bindings.tab = () => stepLevel(1);
    bindings["shift+tab"] = () => stepLevel(-1);
  }
  for (const [rawKey, actionName] of Object.entries(props.req.keys || {})) {
    bindings[mapKeyName(rawKey)] = () => submit(actionName);
  }
  keymap.bind(bindings, { when: "always", repeat: true });

  const hasAnyPal = props.req.options.some((o) => Boolean(o.palette));
  const hasAnyGroup = props.req.options.some((o) => Boolean(o.group));
  const titleColWidth = Math.min(200, Math.max(112, Math.max(...props.req.options.map((o) => o.title.length), 10) * 8 + 8));
  const groupColWidth = Math.min(96, Math.max(48, Math.max(...props.req.options.map((o) => (o.group || "").length), 4) * 8 + 8));

  const curHint = computed(() => {
    const raw = selectedRow()?.opt.hint || props.req.hint;
    if (filter().length > 0) return raw.replace(/←→/g, "tab");
    return raw;
  });

  return (
    <ModalFrame borderColor={() => activePalette().accent}>
      {() => (hasLevels && filter().length === 0 ? <EffortLevelNav onStep={stepLevel} /> : null)}
      <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8 }}>
        <Text style={{ fontWeight: "bold", color: activePalette().accent }}>{`${props.req.label} ›`}</Text>
        <Text
          style={{
            display: win.total() > PAGE ? "flex" : "none",
            color: props.palette().faint,
            flexShrink: 0,
          }}
        >
          {() => `${win.cur() + 1}/${win.total()}`}
        </Text>
      </View>
      <ModalInputRow
        glyph="/"
        placeholder="type to filter"
        canvasPalette={props.palette}
        accentPalette={activePalette}
        onChange={(value) => {
          batch(() => {
            filter.set(value);
            pickIndex.set(0);
          });
        }}
        onSubmit={() => submit("take")}
      />
      <View style={{ flexDirection: "column", gap: 0 }}>
        <Text
          style={{
            display: win.above() > 0 ? "flex" : "none",
            color: props.palette().faint,
            paddingLeft: 8,
          }}
        >
          {() => `↑ ${win.above()} more`}
        </Text>
        {MODAL_SLOTS.map((slotIdx) => {
          const slotAbs = computed(() => win.top() + slotIdx);
          const slotRow = computed(() => (slotIdx < win.visible() ? filtered()[slotAbs()] : undefined));
          const slotActive = computed(() => slotIdx < win.visible() && slotAbs() === win.cur());
          const slotMark = computed(() => slotRow()?.opt.mark.trim() || " ");
          const slotLvl = computed(() => {
            const r = slotRow();
            return r ? activeLevel(r.origIdx, r.opt.level) : null;
          });
          const slotPal = computed(() => slotRow()?.opt.palette ?? null);
          return (
            <View style={{ display: slotRow() ? "flex" : "none" }}>
              <Button
                onPress={() => {
                  const r = slotRow();
                  if (!r) return;
                  pickIndex.set(slotAbs());
                  submit("take");
                }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
              >
                <View
                  style={{
                    height: 16,
                    overflow: "hidden",
                    flexDirection: "row",
                    gap: 8,
                    paddingHorizontal: 8,
                  }}
                >
                  <Text
                    style={{
                      width: 24,
                      color: slotActive()
                        ? activePalette().accent
                        : slotMark() !== " "
                          ? props.palette().accent
                          : props.palette().faint,
                      fontWeight: slotActive() ? "bold" : "normal",
                      flexShrink: 0,
                    }}
                  >
                    {() => `${slotActive() ? "›" : " "} ${slotMark()}`}
                  </Text>
                  <Text
                    style={{
                      width: titleColWidth,
                      color: slotActive() ? activePalette().accent : props.palette().text,
                      fontWeight: slotActive() ? "bold" : "normal",
                      flexShrink: 0,
                      numberOfLines: 1,
                      textOverflow: "ellipsis",
                    }}
                  >
                    {() => slotRow()?.opt.title ?? ""}
                  </Text>
                  {hasAnyPal ? (
                    <View style={{ width: 32, flexDirection: "row", gap: 0, flexShrink: 0 }}>
                      <Text style={{ color: slotPal()?.accent ?? "transparent" }}>{() => (slotPal() ? "●" : " ")}</Text>
                      <Text style={{ color: slotPal()?.success ?? "transparent" }}>{() => (slotPal() ? "●" : " ")}</Text>
                      <Text style={{ color: slotPal()?.warn ?? "transparent" }}>{() => (slotPal() ? "●" : " ")}</Text>
                      <Text style={{ color: slotPal()?.alert ?? "transparent" }}>{() => (slotPal() ? "●" : " ")}</Text>
                    </View>
                  ) : null}
                  {hasLevels ? (
                    <Text
                      style={{
                        display: slotLvl() ? "flex" : "none",
                        color: slotActive() ? activePalette().accent : props.palette().accent,
                        flexShrink: 0,
                      }}
                    >
                      {() => (slotLvl() ? `[${slotLvl()}]` : "")}
                    </Text>
                  ) : null}
                  {hasAnyGroup ? (
                    <Text style={{ width: groupColWidth, color: props.palette().faint, flexShrink: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
                      {() => slotRow()?.opt.group || ""}
                    </Text>
                  ) : null}
                  <Text
                    style={{
                      display: slotRow()?.opt.note ? "flex" : "none",
                      color: props.palette().dim,
                      flex: 1,
                      minWidth: 0,
                      numberOfLines: 1,
                      textOverflow: "ellipsis",
                    }}
                  >
                    {() => slotRow()?.opt.note ?? ""}
                  </Text>
                </View>
              </Button>
            </View>
          );
        })}
        <Text
          style={{
            display: win.visible() === 0 ? "flex" : "none",
            color: props.palette().faint,
            paddingLeft: 8,
          }}
        >
          (no matches)
        </Text>
        <Text
          style={{
            display: win.below() > 0 ? "flex" : "none",
            color: props.palette().faint,
            paddingLeft: 8,
          }}
        >
          {() => `↓ ${win.below()} more`}
        </Text>
        <Text style={{ color: props.palette().faint, numberOfLines: 1, textOverflow: "ellipsis" }}>
          {() => curHint()}
        </Text>
      </View>
    </ModalFrame>
  );
}

type CompletionEntry = {
  kind: "slash" | "file";
  insert: string;
  label: string;
  help: string;
  atStart?: number;
  atEnd?: number;
};

const COMP_SLOTS = [0, 1, 2, 3, 4, 5, 6, 7];

function CompPageNav(props: { entries: () => CompletionEntry[]; index: Signal<number> }) {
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
  return null;
}

function CompletionPopup(props: {
  visible: () => boolean;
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
  const winTotal = computed(() => win().total);
  const winVisible = computed(() => win().visible);
  const winActive = computed(() => win().active);
  const winStart = computed(() => win().start);

  const layoutInfo = computed(() => {
    const list = props.entries();
    if (!list.length || list[0].kind === "file") {
      return { hasHelp: false, labelColWidth: 0 };
    }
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
        display: props.visible() ? "flex" : "none",
        position: "absolute",
        left: 0,
        right: 0,
        bottom: 32 + props.lineCount() * 16,
        zIndex: 20,
        flexDirection: "column",
        gap: 0,
        borderWidth: 1,
        borderColor: props.palette().border,
        borderRadius: 6,
      }}
    >
      {() => (props.visible() ? <CompPageNav entries={props.entries} index={props.index} /> : null)}
      <View
        style={{
          flexDirection: "column",
          gap: 0,
          paddingHorizontal: 8,
          backgroundColor: pageBg(props.palette()),
        }}
      >
        {COMP_SLOTS.map((slotIdx) => {
          const itemIdx = computed(() => winStart() + slotIdx);
          const entry = computed(() => (slotIdx < winVisible() ? props.entries()[itemIdx()] : undefined));
          const isActive = computed(() => slotIdx < winVisible() && itemIdx() === winActive());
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
                    overflow: "hidden",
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
                      minWidth: layoutInfo().hasHelp ? undefined : 0,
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
                      minWidth: 0,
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
          <Text style={{ color: props.palette().faint, flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
            ↑↓ select · tab insert · esc close
          </Text>
          <Text
            style={{
              display: winTotal() > COMP_SLOTS.length ? "flex" : "none",
              color: props.palette().faint,
              flexShrink: 0,
              numberOfLines: 1,
            }}
          >
            {() => `${winActive() + 1}/${winTotal()}`}
          </Text>
        </View>
      </View>
    </View>
  );
}

function LineModal(props: { req: LineReq; palette: () => Palette; onResolve: (ok: boolean, text: string) => void }) {
  const initVal = props.req.default || "";
  let draft = initVal;
  keymap.bind({ escape: () => props.onResolve(false, "") }, { when: "always" });
  return (
    <ModalFrame borderColor={() => props.palette().accent}>
      <Text style={{ fontWeight: "bold", color: props.palette().accent }}>{props.req.prompt}</Text>
      <ModalInputRow
        glyph="›"
        placeholder="enter submit · esc cancel"
        defaultValue={initVal}
        masked={Boolean(props.req.secret)}
        canvasPalette={props.palette}
        accentPalette={props.palette}
        onChange={(value) => {
          draft = value;
        }}
        onSubmit={(text) => props.onResolve(true, text ?? draft)}
      />
    </ModalFrame>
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

  const PAGE = MODAL_SLOTS.length;
  const win = createWindowedList(filtered, pickIndex, PAGE);
  keymap.bind(
    {
      up: () => win.move(-1, true),
      "ctrl+p": () => win.move(-1, true),
      down: () => win.move(1, true),
      "ctrl+n": () => win.move(1, true),
      "ctrl+r": () => win.move(1, true),
      pageup: () => win.move(-PAGE, false),
      pagedown: () => win.move(PAGE, false),
      escape: () => props.onSelect(null),
    },
    { when: "always", repeat: true }
  );

  return (
    <ModalFrame borderColor={() => props.palette().accent}>
      <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8 }}>
        <Text style={{ fontWeight: "bold", color: props.palette().accent }}>History search ›</Text>
        <Text style={{ color: props.palette().faint }}>{() => `${filtered().length} prompts`}</Text>
      </View>
      <ModalInputRow
        testID="history-filter"
        glyph="/"
        placeholder="type keywords to search past prompts"
        canvasPalette={props.palette}
        accentPalette={props.palette}
        onChange={(value) => {
          batch(() => {
            filter.set(value);
            pickIndex.set(0);
          });
        }}
        onSubmit={submit}
      />
      <View style={{ flexDirection: "column", gap: 0 }}>
        <Text style={{ display: win.above() > 0 ? "flex" : "none", color: props.palette().faint, paddingLeft: 8 }}>
          {() => `↑ ${win.above()} newer`}
        </Text>
        {MODAL_SLOTS.map((slotIdx) => {
          const slotAbs = computed(() => win.top() + slotIdx);
          const slotRow = computed(() => (slotIdx < win.visible() ? filtered()[slotAbs()] : undefined));
          const slotActive = computed(() => slotIdx < win.visible() && slotAbs() === win.cur());
          return (
            <View style={{ display: slotRow() ? "flex" : "none" }}>
              <Button
                onPress={() => {
                  const r = slotRow();
                  if (r) props.onSelect(r.text);
                }}
                hoverStyle={{ backgroundColor: props.palette().selBg }}
              >
                <View
                  style={{
                    height: 16,
                    overflow: "hidden",
                    flexDirection: "row",
                    gap: 0,
                    paddingHorizontal: 8,
                  }}
                >
                  <Text style={{ width: 16, color: slotActive() ? props.palette().accent : props.palette().faint, fontWeight: "bold", flexShrink: 0 }}>
                    {() => (slotActive() ? "›\u00a0" : "\u00a0\u00a0")}
                  </Text>
                  <Text
                    style={{
                      color: slotActive() ? props.palette().accent : props.palette().dim,
                      fontWeight: slotActive() ? "bold" : "normal",
                      flex: 1,
                      minWidth: 0,
                      numberOfLines: 1,
                      textOverflow: "ellipsis",
                    }}
                  >
                    {() => slotRow()?.preview ?? ""}
                  </Text>
                </View>
              </Button>
            </View>
          );
        })}
        <Text style={{ display: win.visible() === 0 ? "flex" : "none", color: props.palette().faint, paddingLeft: 8 }}>
          (no matching prompts)
        </Text>
        <Text style={{ display: win.below() > 0 ? "flex" : "none", color: props.palette().faint, paddingLeft: 8 }}>
          {() => `↓ ${win.below()} older`}
        </Text>
        <Text style={{ color: props.palette().faint, numberOfLines: 1 }}>↑↓ select · enter fill · esc cancel</Text>
      </View>
    </ModalFrame>
  );
}

function SingleLineNav(props: { onUp: () => void; onDown: () => void }) {
  keymap.bind({ up: props.onUp, down: props.onDown }, { when: "always", repeat: true });
  return null;
}

function ComposerKeymap(props: {
  onUp: () => void;
  onDown: () => void;
  onTab: () => void;
  onEscape: () => void;
  onCopyLatest: () => void;
  onClearLine: () => void;
  onHistorySearch: () => void;
  onPasteImage: () => void;
  onInsertNewline: () => void;
  onPageUp: () => void;
  onPageDown: () => void;
}) {
  keymap.bind(
    {
      "ctrl+p": props.onUp,
      "ctrl+n": props.onDown,
      tab: props.onTab,
      pageup: props.onPageUp,
      pagedown: props.onPageDown,
    },
    { when: "always", repeat: true }
  );
  keymap.bind(
    {
      escape: props.onEscape,
      "ctrl+y": props.onCopyLatest,
      "ctrl+u": props.onClearLine,
      "ctrl+r": props.onHistorySearch,
      "ctrl+v": props.onPasteImage,
      "alt+v": props.onPasteImage,
      "ctrl+j": props.onInsertNewline,
    },
    { when: "always" }
  );
  return null;
}

function ComposerBox(props: {
  hidden: () => boolean;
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
  modelMaxWidth: () => number;
  effortText: () => string;
  ctxPctText: () => string;
  ctxTone: () => string;
  showCompactBtn: () => boolean;
  toolsText: () => string;
  sandboxText: () => string;
  sandboxTone: () => string;
  permText: () => string;
  permTone: () => string;
  onRailWidth: (width: number) => void;
  onRunCmd: (cmd: string) => void;
  onCyclePerm: () => void;
  onRef: (r: InputRef | null) => void;
  onChange: (value: string) => void;
  onSelectionChange: (start: number, end: number) => void;
  onContentHeight: (height: number) => void;
  onSubmit: (value?: string) => void;
  onUp: () => void;
  onDown: () => void;
  onTab: () => void;
  onEscape: () => void;
  onCopyLatest: () => void;
  onClearLine: () => void;
  onHistorySearch: () => void;
  onPasteImage: () => void;
  onInsertNewline: () => void;
  onPageUp: () => void;
  onPageDown: () => void;
}) {
  return (
    <View
      style={{
        height: 32 + props.lineCount() * 16,
        maxHeight: 32 + 4 * 16,
        width: "100%",
        minWidth: 0,
        flexShrink: 0,
        flexDirection: "column",
        gap: 0,
        borderTopWidth: 1,
        borderTopColor: props.busy() ? props.palette().warn : props.palette().border,
      }}
    >
      {() =>
        !props.hidden() ? (
          <ComposerKeymap
            onUp={props.onUp}
            onDown={props.onDown}
            onTab={props.onTab}
            onEscape={props.onEscape}
            onCopyLatest={props.onCopyLatest}
            onClearLine={props.onClearLine}
            onHistorySearch={props.onHistorySearch}
            onPasteImage={props.onPasteImage}
            onInsertNewline={props.onInsertNewline}
            onPageUp={props.onPageUp}
            onPageDown={props.onPageDown}
          />
        ) : null
      }
      {() => (!props.hidden() && props.useSingleNav() ? <SingleLineNav onUp={props.onUp} onDown={props.onDown} /> : null)}
      <View
        style={{
          height: props.lineCount() * 16,
          maxHeight: 4 * 16,
          overflow: "hidden",
          flexDirection: "row",
          alignItems: "flex-start",
          paddingLeft: 8,
        }}
      >
        <View
          style={{
            height: props.lineCount() * 16,
            maxHeight: 4 * 16,
            overflow: "hidden",
            flex: 1,
            minWidth: 0,
            flexDirection: "row",
            alignItems: "flex-start",
            gap: 8,
            paddingRight: 8,
            backgroundColor: pageBg(props.palette()),
            borderRightWidth: 1,
            borderRightColor: pageBg(props.palette()),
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
          <View style={{ flex: 1, minWidth: 0, height: props.lineCount() * 16, maxHeight: 4 * 16, overflow: "hidden" }}>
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
              scrollbar={props.lineCount() >= 4}
              autoFocus
              multiline
              autoCorrect={false}
              autoCapitalize="none"
              value={props.progDraft()}
              onChange={({ value }) => props.onChange(value)}
              onSelectionChange={({ start, end }) => props.onSelectionChange(start, end)}
              onContentSizeChange={({ size }) => props.onContentHeight(size.height)}
              onSubmit={({ text }) => props.onSubmit(text)}
              submitBehavior="submit"
              placeholder={props.placeholder()}
              style={{
                flex: 1,
                height: props.lineCount() * 16,
                maxHeight: props.lineCount() * 16,
                color: inkColor(props.palette()),
                placeholderColor: props.placeholderTone(),
                caretColor: props.promptTone(),
              }}
            />
          </View>
        </View>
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
        <View
          style={{ flex: 1, minWidth: 0, flexDirection: "row", gap: 8, overflow: "hidden" }}
          onLayout={({ bounds }) => props.onRailWidth(bounds.size.width)}
        >
          <Button
            onPress={() => props.onRunCmd("/model")}
            style={{ flexShrink: 1, minWidth: 0 }}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
          >
            <View style={{ flexDirection: "row", gap: 8, minWidth: 0 }}>
              <Text
                style={{
                  color: props.palette().dim,
                  fontWeight: "bold",
                  flexShrink: 1,
                  minWidth: 0,
                  maxWidth: props.modelMaxWidth() || undefined,
                  numberOfLines: 1,
                  textOverflow: "ellipsis",
                }}
              >
                {props.modelText}
              </Text>
              <Text
                style={{
                  display: props.effortText() ? "flex" : "none",
                  color: props.palette().faint,
                  flexShrink: 0,
                  numberOfLines: 1,
                }}
              >
                {props.effortText}
              </Text>
            </View>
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
          <Text style={{ display: props.toolsText() ? "flex" : "none", color: props.palette().faint, flexShrink: 0 }}>·</Text>
          <Button
            onPress={() => props.onRunCmd("/tools")}
            style={{ display: props.toolsText() ? "flex" : "none", flexShrink: 0 }}
            hoverStyle={{ backgroundColor: props.palette().selBg }}
          >
            <Text style={{ color: props.palette().faint, flexShrink: 0, numberOfLines: 1 }}>{props.toolsText}</Text>
          </Button>
          <Text style={{ color: props.palette().faint, flexShrink: 0 }}>·</Text>
          <Button
            onPress={() => props.onRunCmd("/sandbox")}
            style={{ display: props.sandboxText() ? "flex" : "none", flexShrink: 0 }}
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
              {() => (props.permText() === "bypass" ? "○ bypass" : `(${props.permText()})`)}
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
                  : props.palette().faint,
            fontWeight: props.queued() > 0 ? "bold" : "normal",
            flexShrink: 0,
          }}
        >
          {() =>
            props.queued() > 0
              ? `+${props.queued()} pending`
              : props.hasPrediction()
                ? "tab apply"
                : props.busy()
                  ? "enter steer"
                  : "ctrl+r · /help"
          }
        </Text>
      </View>
    </View>
  );
}

function parseAtFragment(text: string, cursor = text.length): { start: number; end: number; frag: string } | null {
  if (!text || text.indexOf("@") === -1) return null;
  const pos = Math.max(0, Math.min(cursor, text.length));
  let start = pos;
  while (start > 0 && !/\s/.test(text[start - 1])) {
    start -= 1;
  }
  if (text[start] !== "@") return null;
  let end = pos;
  while (end < text.length && !/\s/.test(text[end])) {
    end += 1;
  }
  const frag = text.slice(start + 1, pos);
  return { start, end, frag };
}

const MAX_PROMPT_HISTORY = 2000;
// Matches rpc.py _INTERRUPT_REARM_S.
const INTERRUPT_REARM_MS = 5000;
const MAX_FILE_MATCHES = 80;

function readInitialStatusEnv(): Record<string, unknown> | null {
  const raw = (process.env as Record<string, string | undefined>).WAZA_TUI_INIT;
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

function App() {
  const initEnv = readInitialStatusEnv();
  const initialSeeded = Boolean(initEnv);
  const items = signal<TimelineItem[]>([]);
  const paletteSig = signal<Palette>(DEFAULT_PALETTE);
  const skillsSig = signal<string[]>([]);
  const versionSig = signal("0.0.0.5");
  const status = signal<Status>({
    version: "0.0.0.5",
    model: "connecting…",
    effort: "",
    ctxPct: 0,
    tools: 0,
    toolsHome: "~/.waza",
    sandbox: "sandbox",
    sandboxDesc: "sandboxed · no network",
    sandboxed: true,
    sandboxNet: false,
    permission: "ask",
    themeLabel: "Graphite Cyan",
  });
  const commands = signal<CmdEntry[]>([]);
  const dynamicSubs = signal<Record<string, [string, string][]>>({});
  const stagedImages = signal<{ id: number; label: string; kb: number }[]>([]);
  const workspaceFiles = signal<FileEntry[]>([]);
  const busy = signal(false);
  const workingActive = signal(false);
  const workingVerb = signal("");
  const workingDetail = signal("");
  const streamActive = signal(false);
  const spinFrame = signal(0);
  const elapsed = signal(0);
  const queuedPrompts = signal<string[]>([]);
  const queuedCount = computed(() => queuedPrompts().length);
  const recentSession = signal<RecentSession | null>(null);
  const historyOpen = signal(false);
  const slashQuery = signal("");
  const atQuery = signal<{ start: number; end: number; frag: string } | null>(null);
  const compDismissed = signal(false);
  const compIndex = signal(0);
  const ctrlCHint = signal(false);
  const escUndoHint = signal(false);
  const toastMsg = signal<{ text: string; tone: "success" | "warn" | "dim" } | null>(null);
  const prediction = signal("");
  const pickReq = signal<PickReq | null>(null);
  const confirmReq = signal<ConfirmReq | null>(null);
  const confirmExpanded = signal(false);
  const confirmFeedbackOpen = signal(false);
  const confirmArmed = signal(false);
  const lineReq = signal<LineReq | null>(null);
  const connected = signal(false);
  // Updated ONLY on programmatic text replacement (Enter/Tab/History/Ctrl-C/Modal), NEVER on user keystrokes.
  const progDraft = signal("");
  const lineCount = signal(1);
  const histActive = signal(false);
  const draftHasUrl = signal(false);
  const scrolledUp = signal(false);

  let draftText = "";
  let cursorStart = 0;
  let cursorEnd = 0;
  let savedDraft = "";
  let activePred = "";
  let compActive = false;
  let compNavigated = false;
  let exiting = false;
  let explicitLines = 1;
  let wrappedLines = 1;
  let lastLineCount = 1;
  let lastMeasuredHeight = 0;
  let workingStartedAt = 0;
  let lastStreamSpinAt = 0;
  let lastInterruptAt = 0;
  let interruptSentAt = 0;
  let confirmArmTimer: ReturnType<typeof setTimeout> | null = null;
  let inputRef: InputRef | null = null;
  let listRef: ListRef | null = null;
  let listViewportHeight = 320;
  let listContentHeight = 0;
  let listScrollY = 0;
  let streamBuf = "";
  let liveStreamItem: AnswerTimelineItem | null = null;
  const promptHistory: string[] = [];
  let histCursor = -1;
  let lastCtrlCAt = 0;
  let ctrlCTimer: ReturnType<typeof setTimeout> | null = null;
  let lastIdleEscAt = 0;
  let escUndoTimer: ReturnType<typeof setTimeout> | null = null;
  const clearEscUndoHint = () => {
    lastIdleEscAt = 0;
    if (escUndoTimer) {
      clearTimeout(escUndoTimer);
      escUndoTimer = null;
    }
    if (escUndoHint()) escUndoHint.set(false);
  };
  let toastTimer: ReturnType<typeof setTimeout> | null = null;
  let seq = 0;
  let answerSeq = 0;
  let latestAnswer: { text: string; copied: Signal<boolean> } | null = null;
  let latestAnswerFlag: Signal<boolean> | null = null;
  let latestBlockFlag: Signal<boolean> | null = null;
  const blockSignals = new Map<number, Signal<boolean>>();
  let latestBlockId = 0;

  const nextId = () => `i-${++seq}`;
  let ws: WebSocket | null = null;
  const wsUrl = (process.env as Record<string, string | undefined>).WAZA_TUI_WS;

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
  let hydrateScrollTimer: ReturnType<typeof setTimeout> | null = null;

  cleanup(() => {
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    if (ctrlCTimer) {
      clearTimeout(ctrlCTimer);
      ctrlCTimer = null;
    }
    if (escUndoTimer) {
      clearTimeout(escUndoTimer);
      escUndoTimer = null;
    }
    if (confirmArmTimer) {
      clearTimeout(confirmArmTimer);
      confirmArmTimer = null;
    }
    if (hydrateScrollTimer) {
      clearTimeout(hydrateScrollTimer);
      hydrateScrollTimer = null;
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
  if (initEnv) {
    mergeStatus(initEnv);
  }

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
    const cur = liveStreamItem;
    liveStreamItem = null;
    streamBuf = "";
    lastStreamSpinAt = 0;
    if (cur || streamActive()) {
      batch(() => {
        if (cur) {
          items.update((list) => {
            const idx = list.lastIndexOf(cur);
            if (idx === -1) return list;
            return [...list.slice(0, idx), ...list.slice(idx + 1)];
          });
        }
        streamActive.set(false);
      });
    }
  };

  // Single-stage adaptive streaming: rpc.py already coalesces frames by payload size, so JS updates a persistent tail item in-place.
  const appendStream = (delta: string) => {
    if (!delta) return;
    streamBuf += delta;
    const now = Date.now();
    if (!workingStartedAt) workingStartedAt = now;
    const sec = Math.max(0, Math.floor((now - workingStartedAt) / 1000));
    const bumpSpin = now - lastStreamSpinAt >= 120;
    if (bumpSpin) lastStreamSpinAt = now;
    batch(() => {
      const list = items();
      if (liveStreamItem && list.lastIndexOf(liveStreamItem) !== -1) {
        liveStreamItem.text.set(streamBuf);
      } else {
        const fresh: AnswerTimelineItem = {
          id: nextId(),
          kind: "answer",
          answerId: 0,
          text: signal(streamBuf),
          streaming: signal(true),
          isProse: signal(false),
          copied: signal(false),
          isLatest: signal(false),
        };
        liveStreamItem = fresh;
        push(fresh);
      }
      if (workingVerb() !== "Streaming") workingVerb.set("Streaming");
      if (workingDetail() !== "") workingDetail.set("");
      if (!workingActive()) workingActive.set(true);
      if (!streamActive()) streamActive.set(true);
      if (bumpSpin) spinFrame.update((f) => (f + 1) & 0x3fffffff);
      if (sec !== elapsed()) elapsed.set(sec);
    });
  };

  const pruneEvictedBlocks = (dropped: TimelineItem[]) => {
    for (const it of dropped) {
      if (it.kind === "action" && blockSignals.get(it.blockId) === it.open) {
        blockSignals.delete(it.blockId);
      }
    }
  };

  const push = (item: TimelineItem) => {
    items.update((list) => {
      let base = list;
      if (list.length >= 1500) {
        const cut = list.length - 1200;
        pruneEvictedBlocks(list.slice(0, cut));
        base = list.slice(cut);
      }
      // Keep an in-flight stream item pinned at the tail so mid-stream say/dim/warn frames never orphan or duplicate it.
      const live = liveStreamItem;
      if (live && item !== live) {
        const liveIdx = base.lastIndexOf(live);
        if (liveIdx !== -1) {
          return [...base.slice(0, liveIdx), item, ...base.slice(liveIdx)];
        }
      }
      return [...base, item];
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

  const modalOpen = computed(() => Boolean(pickReq() || confirmReq() || lineReq() || historyOpen()));
  const isComposerBusy = computed(() => busy() || workingActive() || streamActive());
  const showWorking = computed(() => workingActive() || streamActive());
  const updateLatestSig = computed(() => status().updateLatest || "");

  const toggleLatestBlock = () => {
    const sig = blockSignals.get(latestBlockId);
    if (sig) {
      const next = !sig();
      sig.set(next);
      if (next) {
        const idx = items().findIndex((it) => it.kind === "action" && it.blockId === latestBlockId);
        if (idx >= 0) {
          setTimeout(() => listRef?.scrollToIndex({ index: idx, animated: false, viewPosition: 0 }), 0);
        }
      }
    } else {
      send({ type: "expand_latest_code" });
    }
    refocusComposer();
  };

  let wasModalOpen = false;
  effect(() => {
    const open = modalOpen();
    if (wasModalOpen && !open) {
      queueMicrotask(() => {
        if (!modalOpen() && inputRef) {
          inputRef.focus();
          inputRef.setSelection(cursorStart, cursorEnd);
        }
      });
    }
    wasModalOpen = open;
  });

  const resetTimelineState = () => {
    blockSignals.clear();
    latestBlockId = 0;
    latestBlockFlag?.set(false);
    latestBlockFlag = null;
    latestAnswer = null;
    latestAnswerFlag?.set(false);
    latestAnswerFlag = null;
  };

  const clearConfirmArmTimer = () => {
    if (confirmArmTimer) {
      clearTimeout(confirmArmTimer);
      confirmArmTimer = null;
    }
  };

  const restartConfirmArming = () => {
    confirmArmed.set(false);
    clearConfirmArmTimer();
    confirmArmTimer = setTimeout(() => {
      confirmArmTimer = null;
      if (confirmReq()) confirmArmed.set(true);
    }, CONFIRM_ARM_MS);
  };

  const handleConfirmTypeAhead = (text: string | null) => {
    if (!confirmReq()) return;
    restartConfirmArming();
    const start = Math.min(cursorStart, cursorEnd);
    const end = Math.max(cursorStart, cursorEnd);
    if (text === null) {
      const from = start === end ? Math.max(0, start - 1) : start;
      if (end > from) setComposerText(draftText.slice(0, from) + draftText.slice(end), { suppressCompletions: true, cursor: from });
    } else if (text) {
      setComposerText(`${draftText.slice(0, start)}${text}${draftText.slice(end)}`, {
        suppressCompletions: true,
        cursor: start + text.length,
      });
    }
  };

  const prepareServerModal = () => {
    clearStream();
    setWorkingState(null);
    historyOpen.set(false);
    confirmReq.set(null);
    pickReq.set(null);
    lineReq.set(null);
    inputRef?.blur();
    if (progDraft() !== draftText) progDraft.set(draftText);
  };

  const makeActionItem = (raw: Record<string, unknown>, defaultOpen = false): TimelineItem => {
    const src = String(raw.code || "");
    const blockId = Number(raw.id || ++latestBlockId);
    const openSig = signal(raw.folded !== undefined ? !Boolean(raw.folded) : defaultOpen);
    const isNewLatest = blockId >= latestBlockId;
    const isLatestSig = signal(isNewLatest);
    if (isNewLatest) {
      latestBlockFlag?.set(false);
      latestBlockFlag = isLatestSig;
    }
    blockSignals.set(blockId, openSig);
    latestBlockId = Math.max(latestBlockId, blockId);
    const preview =
      typeof raw.preview === "string" && raw.preview
        ? raw.preview
        : (
            src
              .split("\n")
              .map((l) => l.trim())
              .find((l) => l && !l.startsWith("#")) || ""
          ).slice(0, 72);
    return {
      id: nextId(),
      kind: "action",
      blockId,
      prose: String(raw.prose || ""),
      compactTop: Boolean(raw.compactTop),
      code: src,
      preview,
      lines: Number(raw.lines || Math.max(1, src.split("\n").length)),
      open: openSig,
      copied: signal(false),
      isLatest: isLatestSig,
    };
  };

  const makeAnswerItem = (ansText: string): AnswerTimelineItem => {
    const aid = ++answerSeq;
    const copiedSig = signal(false);
    const isLatestSig = signal(true);
    latestAnswerFlag?.set(false);
    latestAnswerFlag = isLatestSig;
    latestAnswer = { text: ansText, copied: copiedSig };
    return {
      id: nextId(),
      kind: "answer",
      answerId: aid,
      text: signal(ansText),
      streaming: signal(false),
      isProse: signal(false),
      copied: copiedSig,
      isLatest: isLatestSig,
    };
  };

  const finalizeStreamAsAnswer = (ansText: string) => {
    const cur = liveStreamItem;
    const list = items();
    if (cur && list.lastIndexOf(cur) !== -1) {
      liveStreamItem = null;
      streamBuf = "";
      lastStreamSpinAt = 0;
      const aid = ++answerSeq;
      cur.answerId = aid;
      latestAnswerFlag?.set(false);
      latestAnswerFlag = cur.isLatest;
      latestAnswer = { text: ansText, copied: cur.copied };
      batch(() => {
        streamActive.set(false);
        if (cur.text() !== ansText) cur.text.set(ansText);
        cur.streaming.set(false);
        cur.isProse.set(false);
        cur.isLatest.set(true);
      });
      return;
    }
    clearStream();
    push(makeAnswerItem(ansText));
  };

  const finalizeStreamAsAction = (msg: Record<string, unknown>) => {
    const prose = String(msg.prose || "");
    const cur = liveStreamItem;
    const list = items();
    if (cur && prose.trim() && list.lastIndexOf(cur) !== -1) {
      liveStreamItem = null;
      streamBuf = "";
      lastStreamSpinAt = 0;
      batch(() => {
        streamActive.set(false);
        if (cur.text() !== prose) cur.text.set(prose);
        cur.streaming.set(false);
        cur.isProse.set(true);
        push(makeActionItem({ ...msg, prose: "", compactTop: true }, false));
      });
      return;
    }
    replaceStreamWith(makeActionItem(msg, false));
  };

  const syncCompletionsNow = (text: string, cursor = text.length) => {
    const nextSlash = text.charCodeAt(0) === 47 && !text.includes("\n") ? text : "";
    let changed = false;
    if (slashQuery() !== nextSlash) {
      slashQuery.set(nextSlash);
      changed = true;
    }
    const nextAt = nextSlash ? null : parseAtFragment(text, cursor);
    const curAt = atQuery();
    if (curAt?.start !== nextAt?.start || curAt?.end !== nextAt?.end || curAt?.frag !== nextAt?.frag) {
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

  const syncDraftUrlFlag = (value: string) => {
    const has = value.includes("://") && DRAFT_URL_RE.test(value);
    if (has !== draftHasUrl()) draftHasUrl.set(has);
  };

  const handleComposerChange = (value: string) => {
    clearEscUndoHint();
    const prevLen = draftText.length;
    draftText = value;
    if (progDraft() !== value) progDraft.set(value);
    if (cursorStart === prevLen && cursorEnd === prevLen) {
      cursorStart = value.length;
      cursorEnd = value.length;
    } else {
      const delta = value.length - prevLen;
      const nextPos = Math.max(0, Math.min(value.length, Math.max(cursorStart, cursorEnd) + delta));
      cursorStart = nextPos;
      cursorEnd = nextPos;
    }
    syncDraftUrlFlag(value);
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
    const isSlash = value.charCodeAt(0) === 47 && value.indexOf("\n") === -1;
    const hasAt = !isSlash && value.indexOf("@") !== -1;
    if (!isSlash && !hasAt) {
      if (!compActive) return;
      compActive = false;
      batch(() => {
        if (slashQuery() !== "") slashQuery.set("");
        if (atQuery() !== null) atQuery.set(null);
        if (compDismissed()) compDismissed.set(false);
      });
      return;
    }
    compActive = true;
    batch(() => {
      if (compDismissed()) compDismissed.set(false);
      syncCompletionsNow(value, cursorStart);
    });
  };

  const handleComposerSelection = (start: number, end: number) => {
    cursorStart = Math.max(0, Math.min(start, draftText.length));
    cursorEnd = Math.max(0, Math.min(end, draftText.length));
    if (histActive() && lastLineCount > 1 && cursorStart > 0 && cursorStart < draftText.length) {
      histCursor = -1;
      savedDraft = "";
      histActive.set(false);
    }
    if ((compActive || draftText.indexOf("@") !== -1) && draftText.charCodeAt(0) !== 47 && !compDismissed()) {
      syncCompletionsNow(draftText, cursorStart);
    }
  };

  const setComposerText = (next: string, opts?: { suppressCompletions?: boolean; focus?: boolean; cursor?: number }) => {
    const suppress = Boolean(opts?.suppressCompletions);
    const prevText = draftText;
    draftText = next;
    syncDraftUrlFlag(next);
    const caret = opts?.cursor !== undefined ? Math.max(0, Math.min(opts.cursor, next.length)) : next.length;
    cursorStart = caret;
    cursorEnd = caret;
    wrappedLines = 1;
    lastMeasuredHeight = 0;
    compActive = !suppress && (next.charCodeAt(0) === 47 || next.indexOf("@") !== -1);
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
        syncCompletionsNow(next, caret);
      }
    });
    if (inputRef) {
      if (opts?.focus) inputRef.focus();
      inputRef.setSelection(caret, caret);
    }
  };

  const applyCompletion = (entry: CompletionEntry) => {
    if (entry.kind === "file") {
      const liveAt = parseAtFragment(draftText, cursorStart);
      const start = Math.min(liveAt ? liveAt.start : (entry.atStart ?? draftText.length), draftText.length);
      const end = Math.min(liveAt ? liveAt.end : (entry.atEnd ?? draftText.length), draftText.length);
      const before = draftText.slice(0, start);
      const after = draftText.slice(end);
      const inserted = after && /^\s/.test(after) ? entry.insert.trimEnd() : entry.insert;
      setComposerText(`${before}${inserted}${after}`, { cursor: start + inserted.length });
    } else {
      const isCompleteSub = entry.insert.includes(" ") && !entry.insert.endsWith(" ");
      setComposerText(entry.insert, { suppressCompletions: isCompleteSub });
    }
  };

  effect(() => {
    if (!showWorking()) {
      elapsed.set(0);
      spinFrame.set(0);
      return;
    }
    const started = workingStartedAt || Date.now();
    elapsed.set(Math.max(0, Math.floor((Date.now() - started) / 1000)));
    const id = setInterval(() => {
      // While streaming, appendStream already drives spinner + elapsed inside stream batches.
      if (streamActive() && Date.now() - lastStreamSpinAt < 350) return;
      batch(() => {
        spinFrame.update((f) => (f + 1) & 0x3fffffff);
        const sec = Math.max(0, Math.floor((Date.now() - (workingStartedAt || started)) / 1000));
        if (sec !== elapsed()) elapsed.set(sec);
      });
    }, 160);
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

  const onServerFrame = (ev: { data: unknown }) => {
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
                if (histCursor < 0) savedDraft = "";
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
        clearEscUndoHint();
        const isBusy = Boolean(msg.busy);
        busy.set(isBusy);
        if (!isBusy) {
          interruptSentAt = 0;
          const leftover = streamBuf.trim();
          if (leftover) {
            replaceStreamWith({ id: nextId(), kind: "note", text: leftover });
          } else {
            clearStream();
          }
          setWorkingState(null);
        } else if (!workingActive() && !streamActive()) {
          setWorkingState("Working", "");
        }
      } else if (t === "queue_cleared") {
        queuedPrompts.set([]);
      } else if (t === "queue_pop") {
        const poppedText = typeof msg.text === "string" ? msg.text : "";
        queuedPrompts.update((q) => {
          if (q.length === 0) return q;
          if (poppedText) {
            const idx = q.indexOf(poppedText);
            if (idx >= 0) return [...q.slice(0, idx), ...q.slice(idx + 1)];
          }
          return q.slice(1);
        });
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
        clearConfirmArmTimer();
        confirmFeedbackOpen.set(false);
        confirmReq.set(null);
      } else if (t === "pick_close") {
        pickReq.set(null);
      } else if (t === "line_close") {
        lineReq.set(null);
      } else if (t === "sync_state") {
        resetTimelineState();
      } else if (t === "action") {
        if (!busy()) setWorkingState(null);
        finalizeStreamAsAction(msg);
      } else if (t === "expand_code") {
        const id = Number(msg.id || 0);
        const sig = blockSignals.get(id);
        if (sig) {
          sig.set(true);
          const idx = items().findIndex((it) => it.kind === "action" && it.blockId === id);
          if (idx >= 0) {
            setTimeout(() => listRef?.scrollToIndex({ index: idx, animated: false, viewPosition: 0 }), 0);
          }
        } else if (msg.code) {
          push(makeActionItem({ ...msg, folded: false, prose: "" }, true));
        }
      } else if (t === "answer") {
        setWorkingState(null);
        finalizeStreamAsAnswer(String(msg.text || ""));
      } else if (t === "diff") {
        if (!busy()) setWorkingState(null);
        push({ id: nextId(), kind: "diff", text: String(msg.text || ""), copied: signal(false) });
      } else if (t === "output") {
        clearStream();
        if (!busy()) setWorkingState(null);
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
        const entryText = String(msg.text || "");
        if (!busy()) setWorkingState(null);
        const entry: TimelineItem = { id: nextId(), kind: t, text: entryText };
        if (t === "note") replaceStreamWith(entry);
        else push(entry);
      } else if (t === "prediction") {
        const nextPred = String(msg.text || "");
        if (!draftText || !nextPred || nextPred.toLowerCase().startsWith(draftText.toLowerCase())) {
          activePred = nextPred;
          prediction.set(nextPred);
        }
      } else if (t === "confirm_req") {
        prepareServerModal();
        confirmExpanded.set(!Boolean(msg.folded ?? true));
        confirmFeedbackOpen.set(false);
        clearEscUndoHint();
        confirmReq.set(msg as unknown as ConfirmReq);
        restartConfirmArming();
      } else if (t === "pick_req") {
        prepareServerModal();
        pickReq.set(msg as unknown as PickReq);
      } else if (t === "line_req") {
        prepareServerModal();
        lineReq.set(msg as unknown as LineReq);
      } else if (t === "staged_images") {
        const rawImgs = Array.isArray(msg.images) ? (msg.images as Record<string, unknown>[]) : [];
        stagedImages.set(
          rawImgs.map((im) => ({
            id: Number(im.id || 0),
            label: String(im.label || "Image"),
            kb: Number(im.kb || 1),
          }))
        );
      } else if (t === "paste_text") {
        const clip = String(msg.text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        if (clip && !modalOpen()) {
          const start = Math.min(cursorStart, cursorEnd);
          const end = Math.max(cursorStart, cursorEnd);
          setComposerText(`${draftText.slice(0, start)}${clip}${draftText.slice(end)}`, {
            suppressCompletions: true,
            focus: true,
            cursor: start + clip.length,
          });
        }
      } else if (t === "set_draft") {
        clearEscUndoHint();
        const nextDraft = String(msg.text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        if (!modalOpen() && draftText.length === 0) {
          histCursor = -1;
          histActive.set(false);
          savedDraft = "";
          setComposerText(nextDraft, {
            suppressCompletions: true,
            focus: true,
            cursor: nextDraft.length,
          });
        }
      } else if (t === "hydrate") {
        clearEscUndoHint();
        clearStream();
        setWorkingState(null);
        historyOpen.set(false);
        queuedPrompts.set([]);
        stagedImages.set([]);
        resetTimelineState();
        activePred = "";
        prediction.set("");
        listContentHeight = 0;
        listScrollY = 0;
        scrolledUp.set(false);
        const rawAll = Array.isArray(msg.items) ? (msg.items as Record<string, unknown>[]) : [];
        // Same cap as rpc.py _HYDRATE_MAX_ITEMS: the host trims first and reports `omitted`; this slice is a backstop.
        const maxHydrate = 1200;
        const clientOmitted = Math.max(0, rawAll.length - maxHydrate);
        const rawItems = clientOmitted > 0 ? rawAll.slice(clientOmitted) : rawAll;
        const omitted = clientOmitted + (typeof msg.omitted === "number" && msg.omitted > 0 ? msg.omitted : 0);
        const built: TimelineItem[] = [];
        if (omitted > 0) {
          built.push({ id: nextId(), kind: "dim", text: `… ${omitted} earlier entries omitted` });
        }
        for (const raw of rawItems) {
          const k = String(raw.kind || "");
          if (k === "action") {
            built.push(makeActionItem(raw, false));
          } else if (k === "output") {
            const rail = formatOutputRail(String(raw.text || ""));
            built.push({ id: nextId(), kind: "output", ...rail, expanded: signal(false) });
          } else if (k === "answer") {
            built.push(makeAnswerItem(String(raw.text || "")));
          } else if (k === "user" || k === "say" || k === "dim" || k === "warn" || k === "note" || k === "made" || k === "footer") {
            built.push({ id: nextId(), kind: k, text: String(raw.text || "") });
          }
        }
        items.set(built);
        if (msg.status) mergeStatus(msg.status as Record<string, unknown>);
        if (hydrateScrollTimer) clearTimeout(hydrateScrollTimer);
        hydrateScrollTimer = setTimeout(() => {
          hydrateScrollTimer = null;
          listRef?.scrollToEnd({ animated: false });
        }, 0);
      } else if (t === "clear") {
        clearStream();
        setWorkingState(null);
        historyOpen.set(false);
        queuedPrompts.set([]);
        stagedImages.set([]);
        items.set([]);
        resetTimelineState();
        activePred = "";
        prediction.set("");
        scrolledUp.set(false);
        listContentHeight = 0;
        listScrollY = 0;
        if (msg.status) mergeStatus(msg.status as Record<string, unknown>);
      } else if (t === "exit") {
        process.exit(0);
      }
    });
  };
  if (wsUrl) {
    ws = new WebSocket(wsUrl);
    ws.onopen = () => connected.set(true);
    ws.onclose = () => {
      if (!exiting) connected.set(false);
      process.exit(0);
    };
    ws.onmessage = onServerFrame;
  }
  // The same JSON frames can arrive as host events: how headless tests (nsh/test `app.host.send`) drive the TUI.
  host.on("frame", (data) => onServerFrame({ data: typeof data === "string" ? data : JSON.stringify(data) }));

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
    const rawTyped = text.slice(space + 1);
    const typed = low.slice(space + 1);
    if (base === "/resume" && /^\d+$/.test(typed.trim())) return [];
    // Complete `/model <provider/model> <effort>` after the model spec.
    if (base === "/model") {
      const sp2 = rawTyped.indexOf(" ");
      if (sp2 > 0) {
        const modelSpec = rawTyped.slice(0, sp2).trim();
        const effTyped = rawTyped.slice(sp2 + 1).trimStart().toLowerCase();
        if (modelSpec && !effTyped.includes(" ")) {
          return EFFORT_LEVELS.filter((lv) => lv.startsWith(effTyped)).map((lv) => ({
            kind: "slash",
            insert: `${base} ${modelSpec} ${lv}`,
            label: `${base} ${modelSpec} ${lv}`,
            help: "reasoning effort",
          }));
        }
        return [];
      }
    }
    const subs = dynamicSubs()[base] ?? STATIC_SUBCOMMANDS[base];
    if (!subs) return [];
    const words = typed.split(" ").filter(Boolean);
    const ranked: { entry: CompletionEntry; rank: number }[] = [];
    for (const [sub, help] of subs) {
      const sl = sub.toLowerCase();
      let rank = -1;
      if (sl === typed) rank = 0;
      else if (sl.startsWith(typed)) rank = 1;
      else if (words.length > 0 && words.every((w) => w.length >= 2 && sl.includes(w))) rank = 2;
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
    // `files` is pre-sorted by rel.length: 3-bucket single pass preserves (rank, length) order with early cap.
    const r0: string[] = [];
    const r1: string[] = [];
    const r2: string[] = [];
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      if (!low || f.low.startsWith(low)) {
        r0.push(f.rel);
        if (r0.length >= MAX_FILE_MATCHES) break;
      } else if (r0.length + r1.length < MAX_FILE_MATCHES && f.low.includes(slashLow)) {
        r1.push(f.rel);
      } else if (r0.length + r1.length + r2.length < MAX_FILE_MATCHES && f.low.includes(low)) {
        r2.push(f.rel);
      }
    }
    const picked = r0.concat(r1, r2).slice(0, MAX_FILE_MATCHES);
    return picked.map((rel) => ({
      kind: "file",
      insert: `@${rel} `,
      label: `@${rel}`,
      help: "",
      atStart: q.start,
      atEnd: q.end,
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
    clearEscUndoHint();
    if (typeof submittedValue === "string") {
      if (submittedValue !== draftText) {
        cursorStart = submittedValue.length;
        cursorEnd = submittedValue.length;
      }
      draftText = submittedValue;
    }
    const raw = draftText;
    syncCompletionsNow(raw, cursorStart);
    let val = raw.trim();
    if (!val) {
      if (stagedImages().length > 0) {
        const autoPrompt = stagedImages().length === 1 ? "Inspect the attached image." : "Inspect the attached images.";
        setComposerText("");
        const queued = isComposerBusy();
        if (queued) {
          queuedPrompts.update((q) => [...q, autoPrompt]);
        }
        send({ type: "submit", text: autoPrompt, queued });
        listRef?.scrollToEnd({ animated: false });
        return;
      }
      if (draftText) setComposerText("");
      return;
    }
    let valLow = val.toLowerCase();
    const matches = completionMatches();
    if (matches.length > 0) {
      const exactSlash = matches.some((m) => m.kind === "slash" && m.insert.trim().toLowerCase() === valLow);
      const isBareIncompleteCmd =
        raw.charCodeAt(0) === 47 &&
        valLow.indexOf(" ") === -1 &&
        !commands().some((c) => c.low === valLow);
      if (!exactSlash && (compNavigated || isBareIncompleteCmd)) {
        const picked = matches[Math.min(compIndex(), matches.length - 1)];
        const pickedCmd = picked.insert.trim();
        const pickedLow = pickedCmd.toLowerCase();
        const liveAt = picked.kind === "file" ? parseAtFragment(raw, cursorStart) : null;
        const exactFile =
          picked.kind === "file" &&
          raw
            .slice(liveAt ? liveAt.start : (picked.atStart ?? 0), liveAt ? liveAt.end : (picked.atEnd ?? raw.length))
            .trim()
            .toLowerCase() === pickedLow;
        if (!exactFile && valLow !== pickedLow) {
          if (picked.kind === "slash" && INSTANT_SLASH_CMDS.has(pickedLow)) {
            val = pickedCmd;
            valLow = pickedLow;
          } else {
            applyCompletion(picked);
            return;
          }
        }
      }
    }
    if ((valLow === "/exit" || valLow === "/quit") && !isComposerBusy()) {
      exiting = true;
      setComposerText("");
      send({ type: "quit" });
      process.exit(0);
      return;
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
    const normCmd = valLow.replace(/\s+/g, " ");
    // The host pops exactly the submits tagged `queued`: its own busy view differs from ours by a round trip.
    const queued = isComposerBusy() && normCmd !== "/goal clear" && normCmd !== "/stop" && normCmd !== "/cancel";
    if (queued) {
      queuedPrompts.update((q) => [...q, maskQueuedPrompt(val)]);
    }
    send({ type: "submit", text: val, queued });
    scrolledUp.set(false);
    listRef?.scrollToEnd({ animated: false });
  };

  const runQuickCmd = (cmd: string) => {
    if (isComposerBusy() || modalOpen()) return;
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
    if (actedSig() || modalOpen()) return;
    actedSig.set(true);
    if (isComposerBusy()) {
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
    setComposerText("", { focus: true });
  };

  const handleInsertNewline = () => {
    if (modalOpen()) return;
    const start = Math.min(cursorStart, cursorEnd);
    const end = Math.max(cursorStart, cursorEnd);
    setComposerText(`${draftText.slice(0, start)}\n${draftText.slice(end)}`, {
      suppressCompletions: true,
      focus: true,
      cursor: start + 1,
    });
  };

  const triggerInterrupt = () => {
    const now = Date.now();
    lastInterruptAt = now;
    // Repeated Esc/Ctrl+C while the turn winds down must not SIGINT the host again (it would cut the worker's
    // interrupt grace short and restart it); the host drops repeats too.
    if (interruptSentAt && now - interruptSentAt < INTERRUPT_REARM_MS) return;
    interruptSentAt = now;
    setWorkingState("Stopping", "cancelling turn…");
    send({ type: "interrupt" });
  };

  const scrollTimelinePage = (dir: -1 | 1) => {
    if (modalOpen() || hasCompletions()) return;
    const total = items().length;
    if (!listRef || total === 0) return;
    const pagePx = Math.max(96, Math.floor(listViewportHeight * 0.85));
    if (listContentHeight > listViewportHeight) {
      const maxY = Math.max(0, listContentHeight - listViewportHeight);
      const nextY = Math.max(0, Math.min(maxY, listScrollY + dir * pagePx));
      listScrollY = nextY;
      if (dir > 0 && nextY >= maxY - 24) {
        listRef.scrollToEnd({ animated: false });
        if (scrolledUp()) scrolledUp.set(false);
      } else {
        listRef.scrollToOffset({ offset: nextY, animated: false });
        const up = maxY - nextY > 48;
        if (up !== scrolledUp()) scrolledUp.set(up);
      }
      refocusComposer();
      return;
    }
    void listRef.measureScrollPosition().then((pos) => {
      if (!listRef) return;
      if (!pos) {
        if (dir > 0) listRef.scrollToEnd({ animated: false });
        else listRef.scrollToIndex({ index: 0, animated: false, viewPosition: 0 });
      } else if (dir < 0) {
        if (pos.index === 0 && pos.offset <= pagePx) {
          listRef.scrollToIndex({ index: 0, animated: false, viewPosition: 0, viewOffset: 0 });
        } else {
          listRef.scrollToIndex({ index: pos.index, animated: false, viewPosition: 0, viewOffset: -(pos.offset - pagePx) });
        }
      } else {
        listRef.scrollToIndex({ index: pos.index, animated: false, viewPosition: 0, viewOffset: -(pos.offset + pagePx) });
      }
      refocusComposer();
    });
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
      refocusComposer();
      return;
    }
    if (isComposerBusy()) {
      triggerInterrupt();
      refocusComposer();
      return;
    }
    // Codex/Claude-style double-Esc when idle & empty: undo last turn and load its prompt back into the composer.
    const now = Date.now();
    if (now - lastInterruptAt >= 500 && draftText.length === 0 && hasTimeline()) {
      if (now - lastIdleEscAt < 1500) {
        lastIdleEscAt = 0;
        escUndoHint.set(false);
        if (escUndoTimer) {
          clearTimeout(escUndoTimer);
          escUndoTimer = null;
        }
        send({ type: "undo_to_draft" });
      } else {
        lastIdleEscAt = now;
        escUndoHint.set(true);
        if (escUndoTimer) clearTimeout(escUndoTimer);
        escUndoTimer = setTimeout(() => {
          escUndoTimer = null;
          escUndoHint.set(false);
        }, 1500);
      }
    }
    refocusComposer();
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
          toggleLatestBlock();
        }
      },
      "shift+tab": () => {
        if (pickReq() || lineReq() || historyOpen() || confirmFeedbackOpen()) return;
        if (hasCompletions()) {
          handleComposerUp();
          return;
        }
        send({ type: "cycle_permission" });
        refocusComposer();
      },
      "ctrl+c": () => {
        clearEscUndoHint();
        if (historyOpen()) {
          historyOpen.set(false);
          lastInterruptAt = Date.now();
          refocusComposer();
          return;
        }
        if (pickReq()) {
          const req = pickReq()!;
          pickReq.set(null);
          lastInterruptAt = Date.now();
          send({ type: "pick_res", reqId: req.reqId, result: null });
          return;
        }
        if (confirmReq()) {
          const req = confirmReq()!;
          clearConfirmArmTimer();
          confirmFeedbackOpen.set(false);
          confirmReq.set(null);
          lastInterruptAt = Date.now();
          send({ type: "confirm_res", reqId: req.reqId, decision: "cancel" });
          return;
        }
        if (lineReq()) {
          const req = lineReq()!;
          lineReq.set(null);
          lastInterruptAt = Date.now();
          send({ type: "line_res", reqId: req.reqId, text: "", cancelled: true });
          return;
        }
        if (isComposerBusy()) {
          triggerInterrupt();
          return;
        }
        // Brief cooldown after cancelling a turn so double-tapping Ctrl+C doesn't wipe draft or arm quit.
        if (Date.now() - lastInterruptAt < 500) {
          return;
        }
        if (draftText.length > 0) {
          histCursor = -1;
          histActive.set(false);
          savedDraft = "";
          setComposerText("", { focus: true });
          return;
        }
        const now = Date.now();
        if (now - lastCtrlCAt < 1500) {
          exiting = true;
          send({ type: "quit" });
          process.exit(0);
        }
        lastCtrlCAt = now;
        ctrlCHint.set(true);
        if (ctrlCTimer) clearTimeout(ctrlCTimer);
        ctrlCTimer = setTimeout(() => ctrlCHint.set(false), 1500);
      },
      "ctrl+d": () => {
        if (modalOpen() || draftText.length > 0) return;
        exiting = true;
        send({ type: "quit" });
        process.exit(0);
      },
    },
    { when: "always" }
  );

  const hasPrediction = computed(() => Boolean(prediction()));
  const placeholderText = computed(() => {
    if (ctrlCHint()) return "press ctrl+c again (or ctrl+d) to quit";
    if (escUndoHint()) return "press esc again to edit last prompt (undo)";
    const pred = prediction();
    if (pred) return pred;
    if (isComposerBusy()) return "Steer next step (or type /cmd to queue)…";
    const perm = status().permission;
    if (perm === "ask") return "Ask mode: approve every block before running (shift+tab to cycle)";
    if (perm === "bypass") return "Bypass mode: unsandboxed & auto-approved (shift+tab to cycle)";
    return "Auto mode: sandboxed code auto-approved (shift+tab to cycle)";
  });
  const promptTone = computed(() => {
    const p = paletteSig();
    if (isComposerBusy()) return p.warn;
    const perm = status().permission;
    if (perm === "bypass") return p.alert;
    if (perm === "ask") return p.warn;
    return p.accent;
  });
  const placeholderTone = computed(() => {
    const p = paletteSig();
    if (ctrlCHint() || escUndoHint() || isComposerBusy()) return p.warn;
    if (prediction()) return p.accent;
    const perm = status().permission;
    if (perm === "bypass") return p.alert;
    if (perm === "ask") return p.warn;
    return p.accent;
  });

  const mdStyles = computed(() => buildMdStyles(paletteSig()));
  const proseMdStyles = computed(() => buildMdStyles(paletteSig(), true));
  const hasTimeline = computed(() => items().length > 0);
  const hasCompletions = computed(() => !modalOpen() && completionMatches().length > 0);
  const useSingleNav = computed(() => lineCount() <= 1 || histActive() || hasCompletions());

  // Fine-grained status rail memos so token/ctx ticks never re-evaluate unrelated buttons or styles.
  const modelText = computed(() => compactModelLabel(status().model));
  const ctxPctText = computed(() => `ctx ${status().ctxPct}%`);
  const ctxTone = computed(() => {
    const pct = status().ctxPct;
    const p = paletteSig();
    return pct >= 90 ? p.alert : pct >= 70 ? p.warn : p.faint;
  });
  const showCompactBtn = computed(() => status().ctxPct >= 80 && !isComposerBusy() && !modalOpen());
  const sandboxLabel = (s: Status, short: boolean) => {
    if (s.permission === "bypass") return "";
    if (s.sandboxed && s.sandbox === "sandbox" && s.sandboxNet === false) {
      return short ? "● no-net" : "● sandbox · no-net";
    }
    if (s.sandboxed && s.sandbox === "sandbox · ro") {
      return short ? "● ro" : "● sandbox · ro";
    }
    if (s.sandboxed && s.sandbox === "sandbox · ro + net") {
      return short ? "● ro+net" : "● sandbox · ro + net";
    }
    return `${s.sandboxed ? "●" : "○"} ${s.sandbox}`;
  };
  // The rail's measured width in terminal cells (8px each; 0 until laid out). nsh may shrink any item of an overfull
  // row, so drop low-priority items until it fits (1 = the effort level, 2 = also "N saved", 3 = also the short no-net
  // label) and cap the model name to what is left: ctx %, the sandbox and the permission mode then stay whole.
  const railWidth = signal(0);
  const railCols = computed(() => Math.floor(railWidth() / 8));
  const railEffortCols = (drop: number) => (drop < 1 && status().effort ? status().effort.length + 1 : 0);
  const railFixedCols = (drop: number) => {
    const s = status();
    const tools = s.tools > 0 && drop < 2 ? `${s.tools} saved`.length : 0;
    const widths = [
      1,
      ctxPctText().length,
      showCompactBtn() ? 7 : 0,
      tools ? 1 : 0,
      tools,
      1,
      sandboxLabel(s, drop >= 3).length,
      s.permission === "bypass" ? 8 : s.permission.length + 2,
    ].filter((n) => n > 0);
    return widths.reduce((a, b) => a + b, 0) + widths.length; // each item plus the gap before it
  };
  const railDrop = computed(() => {
    const cols = railCols();
    if (cols <= 0) return 0;
    const model = Math.min(modelText().length, 16);
    for (let drop = 0; drop < 3; drop++) {
      if (model + railEffortCols(drop) + railFixedCols(drop) <= cols) return drop;
    }
    return 3;
  });
  const modelMaxWidth = computed(() => {
    const cols = railCols();
    if (cols <= 0) return 0;
    const drop = railDrop();
    return Math.max(4, cols - railFixedCols(drop) - railEffortCols(drop)) * 8;
  });
  const effortText = computed(() => (railDrop() >= 1 ? "" : status().effort || ""));
  const toolsText = computed(() => {
    const n = status().tools;
    return n > 0 && railDrop() < 2 ? `${n} saved` : "";
  });
  const sandboxText = computed(() => sandboxLabel(status(), railDrop() >= 3));
  const showDraftNetHint = computed(
    () =>
      !modalOpen() &&
      !isComposerBusy() &&
      status().sandboxed &&
      (status().sandbox === "sandbox" || status().sandbox === "sandbox · ro") &&
      status().sandboxNet === false &&
      draftHasUrl()
  );
  const sandboxTone = computed(() => (status().sandboxed ? paletteSig().faint : paletteSig().warn));
  const permText = computed(() => status().permission);
  const permTone = computed(() => {
    const perm = status().permission;
    const p = paletteSig();
    return perm === "bypass" ? p.alert : perm === "ask" ? p.warn : p.faint;
  });
  const cwdText = computed(() => (status().cwd ? shortPath(status().cwd || "") : ""));
  const goalActiveSig = computed(() => Boolean(status().goalActive));
  const goalRoundSig = computed(() => Number(status().goalRound || 0));

  return (
    <View style={{ flex: 1, flexDirection: "column", paddingHorizontal: 8, gap: 0, backgroundColor: pageBg(paletteSig()) }}>
      <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingHorizontal: 8, flexShrink: 0 }}>
        <View style={{ flex: 1, minWidth: 0, flexDirection: "row", gap: 8, overflow: "hidden" }}>
          <Text style={{ fontWeight: "bold", color: hasTimeline() ? paletteSig().accent : paletteSig().faint, flexShrink: 0 }}>
            {() => `waza ${versionSig()}`}
          </Text>
          {() =>
            hasTimeline() && cwdText() ? (
              <Text style={{ color: paletteSig().faint, flexShrink: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
                {() => `· ${cwdText()}`}
              </Text>
            ) : null
          }
          {() =>
            updateLatestSig() && hasTimeline() ? (
              <Button style={{ flexShrink: 0 }} onPress={() => runQuickCmd("/update")} hoverStyle={{ backgroundColor: paletteSig().selBg }}>
                <Text style={{ color: paletteSig().warn, fontWeight: "bold", flexShrink: 0, numberOfLines: 1 }}>
                  {() => `↑ ${updateLatestSig()} · /update`}
                </Text>
              </Button>
            ) : null
          }
          {() =>
            goalActiveSig() ? (
              <Button
                style={{ flexShrink: 0 }}
                onPress={() => {
                  if (modalOpen()) return;
                  send({ type: "submit", text: "/goal clear" });
                  refocusComposer();
                }}
                hoverStyle={{ backgroundColor: paletteSig().selBg }}
              >
                <Text style={{ color: paletteSig().warn, fontWeight: "bold", flexShrink: 0, numberOfLines: 1 }}>
                  {() => (goalRoundSig() > 0 ? `· goal r${goalRoundSig()} ×` : "· goal active ×")}
                </Text>
              </Button>
            ) : null
          }
          {() =>
            skillsSig().length > 0 ? (
              <Text style={{ color: paletteSig().success, flexShrink: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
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
                  minWidth: 0,
                  numberOfLines: 1,
                  textOverflow: "ellipsis",
                }}
              >
                {toast.text}
              </Text>
            );
          }
          if (!connected() && !initialSeeded) {
            return <Text style={{ color: p.faint, flexShrink: 0 }}>connecting…</Text>;
          }
          return (
            <Button onPress={() => runQuickCmd("/theme")} style={{ flexShrink: 0 }} hoverStyle={{ backgroundColor: p.selBg }}>
              <Text style={{ color: p.faint, flexShrink: 0, numberOfLines: 1 }}>{() => status().themeLabel}</Text>
            </Button>
          );
        }}
      </View>

      <List
        ref={(r) => {
          listRef = r;
        }}
        onLayout={({ bounds }) => {
          if (bounds.size.height > 0) listViewportHeight = bounds.size.height;
        }}
        scrollEventThrottle={50}
        onScroll={({ offset, contentSize, size }) => {
          listScrollY = offset.y;
          listContentHeight = contentSize.height;
          if (size.height > 0) listViewportHeight = size.height;
          const up = listContentHeight > listViewportHeight + 48 && listContentHeight - listViewportHeight - listScrollY > 48;
          if (up !== scrolledUp()) scrolledUp.set(up);
        }}
        focusable={false}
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
        initialScrollAtEnd
        maintainVisibleContentPosition={{ autoscrollToBottomThreshold: 48 }}
        estimatedItemSize={40}
        style={{ flex: 1 }}
        contentStyle={{ gap: 0, paddingBottom: 16 }}
      >
        {(it) => (
          <TimelineRow
            item={it}
            palette={paletteSig}
            mdStyles={mdStyles}
            proseMdStyles={proseMdStyles}
            onToggle={toggleBlockSig}
            onCopy={copyContent}
            onRetry={() => runQuickCmd("/retry")}
            onEnableNetRetry={handleEnableNetRetry}
          />
        )}
      </List>

      {() =>
        scrolledUp() && !modalOpen() ? (
          <View style={{ flexDirection: "row", justifyContent: "flex-end", paddingHorizontal: 8, flexShrink: 0 }}>
            <Button
              testID="jump-bottom-btn"
              onPress={() => {
                listRef?.scrollToEnd({ animated: false });
                scrolledUp.set(false);
                refocusComposer();
              }}
              hoverStyle={{ backgroundColor: paletteSig().selBg }}
              activeStyle={{ backgroundColor: paletteSig().surface }}
            >
              <Text style={{ color: paletteSig().accent, fontWeight: "bold", flexShrink: 0 }}>
                {() => (showWorking() ? "↓ streaming below · jump to bottom" : "↓ jump to bottom")}
              </Text>
            </Button>
          </View>
        ) : null
      }

      {() =>
        showWorking() ? (
          <WorkingStrip
            frame={spinFrame}
            palette={paletteSig}
            verb={workingVerb}
            detail={workingDetail}
            elapsed={elapsed}
            onStop={() => {
              triggerInterrupt();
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
          feedbackMode={confirmFeedbackOpen}
          armed={confirmArmed}
          onTypeAhead={handleConfirmTypeAhead}
          onCopyCode={(code, blockIdx) => copyContent(code, null, `py #${blockIdx}`)}
          onResolve={(decision, feedback) => {
            const req = confirmReq();
            if (!req) return;
            clearConfirmArmTimer();
            confirmFeedbackOpen.set(false);
            confirmReq.set(null);
            clearEscUndoHint();
            if (decision === "cancel") lastInterruptAt = Date.now();
            send({ type: "confirm_res", reqId: req.reqId, decision, ...(feedback ? { feedback } : {}) });
          }}
        />
      ) : pickReq() ? (
        <PickerModal
          req={pickReq()!}
          palette={paletteSig}
          onResolve={(action, origIdx, level) => {
            const req = pickReq();
            if (!req) return;
            pickReq.set(null);
            clearEscUndoHint();
            if (!action || origIdx < 0) {
              lastInterruptAt = Date.now();
              send({ type: "pick_res", reqId: req.reqId, result: null });
            } else {
              send({ type: "pick_res", reqId: req.reqId, result: [action, origIdx], level });
            }
          }}
        />
      ) : lineReq() ? (
        <LineModal
          req={lineReq()!}
          palette={paletteSig}
          onResolve={(ok, text) => {
            const req = lineReq();
            if (!req) return;
            lineReq.set(null);
            clearEscUndoHint();
            if (!ok) lastInterruptAt = Date.now();
            send({ type: "line_res", reqId: req.reqId, text: ok ? text : "", cancelled: !ok });
          }}
        />
      ) : historyOpen() ? (
        <HistoryModal
          entries={promptHistory}
          palette={paletteSig}
          onSelect={(chosen) => {
            historyOpen.set(false);
            clearEscUndoHint();
            if (chosen !== null) {
              histCursor = -1;
              histActive.set(false);
              savedDraft = "";
              setComposerText(chosen, { suppressCompletions: true, focus: true });
            } else {
              lastInterruptAt = Date.now();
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
        const isSteer = !head.startsWith("/") && !head.startsWith("!");
        const label = isSteer ? "steering" : "queued";
        return (
          <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingHorizontal: 8, flexShrink: 0 }}>
            <Text style={{ color: p.warn, flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
              {`↳ ${label} (${q.length}): ${head}`}
            </Text>
            <Button
              testID="clear-queue-btn"
              onPress={handleClearQueue}
              style={{ flexShrink: 0 }}
              hoverStyle={{ backgroundColor: p.selBg }}
              activeStyle={{ backgroundColor: p.surface }}
            >
              <Text style={{ color: p.dim, flexShrink: 0 }}>clear</Text>
            </Button>
          </View>
        );
      }}

      {() => {
        const imgs = stagedImages();
        if (!imgs.length || modalOpen()) return null;
        const p = paletteSig();
        return (
          <View style={{ flexDirection: "row", flexWrap: "wrap", justifyContent: "space-between", gap: 8, paddingHorizontal: 8, flexShrink: 0 }}>
            <View style={{ flexDirection: "row", flexWrap: "wrap", gap: 8, flex: 1, minWidth: 0 }}>
              {imgs.map((im) => (
                <Button
                  onPress={() => {
                    send({ type: "remove_staged_image", id: im.id });
                    refocusComposer();
                  }}
                  style={{ flexShrink: 0 }}
                  hoverStyle={{ backgroundColor: p.selBg }}
                  activeStyle={{ backgroundColor: p.surface }}
                >
                  <Text style={{ color: p.accent, fontWeight: "bold", flexShrink: 0 }}>{`[${im.label} · ${im.kb}KB ×]`}</Text>
                </Button>
              ))}
            </View>
            <Button
              onPress={() => {
                send({ type: "clear_staged_images" });
                refocusComposer();
              }}
              style={{ flexShrink: 0 }}
              hoverStyle={{ backgroundColor: p.selBg }}
              activeStyle={{ backgroundColor: p.surface }}
            >
              <Text style={{ color: p.dim, flexShrink: 0 }}>clear</Text>
            </Button>
          </View>
        );
      }}

      {() =>
        showDraftNetHint() ? (
          <View style={{ flexDirection: "row", justifyContent: "space-between", gap: 8, paddingHorizontal: 8, flexShrink: 0 }}>
            <Text style={{ color: paletteSig().warn, flex: 1, minWidth: 0, numberOfLines: 1, textOverflow: "ellipsis" }}>
              sandbox has no outbound network for URLs
            </Text>
            <Button
              testID="draft-enable-net-btn"
              onPress={() => runQuickCmd("/sandbox net on")}
              style={{ flexShrink: 0 }}
              hoverStyle={{ backgroundColor: paletteSig().selBg }}
              activeStyle={{ backgroundColor: paletteSig().surface }}
            >
              <Text style={{ color: paletteSig().accent, fontWeight: "bold", flexShrink: 0 }}>enable net</Text>
            </Button>
          </View>
        ) : null
      }

      <View style={{ display: modalOpen() ? "none" : "flex", position: "relative", flexShrink: 0, width: "100%", minWidth: 0 }}>
        <CompletionPopup
          visible={hasCompletions}
          entries={completionMatches}
          index={compIndex}
          lineCount={lineCount}
          palette={paletteSig}
          onSelect={(entry) => {
            applyCompletion(entry);
            refocusComposer();
          }}
        />
        <ComposerBox
          hidden={modalOpen}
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
            modelMaxWidth={modelMaxWidth}
            effortText={effortText}
            ctxPctText={ctxPctText}
            ctxTone={ctxTone}
            showCompactBtn={showCompactBtn}
            toolsText={toolsText}
            sandboxText={sandboxText}
            sandboxTone={sandboxTone}
            permText={permText}
            permTone={permTone}
            onRailWidth={(w) => railWidth.set(w)}
            onRunCmd={runQuickCmd}
            onCyclePerm={() => {
              if (!modalOpen()) send({ type: "cycle_permission" });
              refocusComposer();
            }}
            onRef={(r) => {
              inputRef = r;
            }}
            onChange={handleComposerChange}
            onSelectionChange={handleComposerSelection}
            onContentHeight={handleComposerContentHeight}
            onSubmit={submitDraft}
            onUp={handleComposerUp}
            onDown={handleComposerDown}
            onTab={handleComposerTab}
            onEscape={handleComposerEscape}
            onCopyLatest={handleCopyLatest}
            onClearLine={handleClearLine}
            onHistorySearch={handleOpenHistory}
            onPasteImage={() => {
              if (!modalOpen()) send({ type: "paste_image" });
            }}
            onInsertNewline={handleInsertNewline}
          onPageUp={() => scrollTimelinePage(-1)}
          onPageDown={() => scrollTimelinePage(1)}
        />
      </View>
    </View>
  );
}

mount(App);
