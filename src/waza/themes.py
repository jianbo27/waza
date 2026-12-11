"""Terminal color themes for waza's TUI, saved in ~/.config/waza/config.json.

Each theme defines Rich output styles, Pygments syntax highlighting, shimmer endpoints, and terminal UI
colors. WAZA_THEME overrides the saved choice.
"""

import os
from dataclasses import dataclass

from . import config


_NAMED_HEX = {
    "cyan": "#22d3ee",
    "green": "#4ade80",
    "yellow": "#facc15",
    "red": "#f87171",
    "grey62": "#9e9e9e",
    "grey42": "#6c6c6c",
    "grey15": "#262626",
}


def _to_hex(color: str, fallback: str) -> str:
    c = (color or "").strip()
    if c.startswith("#") and len(c) in (4, 7, 9):
        return c
    return _NAMED_HEX.get(c.lower(), fallback)


@dataclass(frozen=True)
class Theme:
    name: str
    label: str
    mode: str  # "dark" or "light"
    note: str
    accent: str
    dim: str
    faint: str
    user_bg: str
    success: str
    warn: str
    alert: str
    syntax: str
    shimmer_base: tuple[int, int, int]
    shimmer_peak: tuple[int, int, int]
    pt: dict[str, str]

    def pt_style(self):
        from prompt_toolkit.styles import Style

        cached = _PT_CACHE.get(self.name)
        if cached is None:
            style_map = dict(self.pt)
            style_map.setdefault("bar.good", f"noreverse {_to_hex(self.success, '#4ade80')}")
            cached = Style.from_dict(style_map)
            _PT_CACHE[self.name] = cached
        return cached

    def hex_palette(self) -> dict[str, str]:
        """Resolved CSS hex tokens for the longbridge/nsh TUI frontend (cached per theme)."""
        cached = _HEX_CACHE.get(self.name)
        if cached is not None:
            return cached
        bg_band = self.pt.get("pick.band", "").removeprefix("bg:").strip()
        sel_bg = self.pt.get("completion-menu.completion.current", "").split()[0].removeprefix("bg:").strip()
        fg = self.pt.get("completion-menu", "").split()[-1] if self.pt.get("completion-menu") else ""
        user_bg_part = self.user_bg.split(" on ", 1)[-1].strip() if " on " in self.user_bg else self.user_bg
        dark = self.mode == "dark"
        # Distinct surface depth steps (surface -> userBg -> selBg) + subtle hairline border
        # with WCAG-verified contrast across all dark and light themes.
        overrides = _NSH_PALETTE_OVERRIDES.get(self.name, {})
        pal = {
            "mode": self.mode,
            "accent": overrides.get("accent", _to_hex(self.accent, "#22d3ee" if dark else "#0c665f")),
            "success": overrides.get("success", _to_hex(self.success, "#4ade80" if dark else "#15803d")),
            "warn": overrides.get("warn", _to_hex(self.warn, "#facc15" if dark else "#b45309")),
            "alert": overrides.get("alert", _to_hex(self.alert, "#f87171" if dark else "#b91c1c")),
            "text": overrides.get("text", _to_hex(fg, "#e6edf3" if dark else "#111827")),
            "dim": overrides.get("dim", _to_hex(self.dim, "#a6b0bd" if dark else "#374151")),
            "faint": overrides.get("faint", _to_hex(self.faint, "#828c99" if dark else "#5b6370")),
            "surface": overrides.get("surface", _to_hex(bg_band, "#181b20" if dark else "#f3f4f6")),
            "border": overrides.get("border", _to_hex(self.faint if dark else self.dim, "#3d4654" if dark else "#9ca3af")),
            "userBg": overrides.get("userBg", _to_hex(user_bg_part, "#21262e" if dark else "#e5e7eb")),
            "selBg": overrides.get("selBg", _to_hex(sel_bg, "#2c3340" if dark else "#d1d5db")),
        }
        _HEX_CACHE[self.name] = pal
        return pal


# Per-theme calibrated hex ramps for the nsh TUI:
# - Distinct elevation steps (canvas -> surface -> userBg -> selBg)
# - Subtle tinted hairlines (border) instead of bright divider lines
# - Verified WCAG contrast: text >= 10:1, dim/accent >= 4.5:1, faint >= 3.5:1
_NSH_PALETTE_OVERRIDES: dict[str, dict[str, str]] = {
    "default": {
        "text": "#e6edf3",
        "dim": "#adb7c4",
        "faint": "#858f9c",
        "surface": "#181b20",
        "userBg": "#21262e",
        "selBg": "#2c3340",
        "border": "#3f4856",
        "alert": "#f87a7a",
    },
    "tokyo-night": {
        "dim": "#a9b1d6",
        "faint": "#828bb8",
        "surface": "#181b28",
        "userBg": "#1f2335",
        "selBg": "#292e42",
        "border": "#414868",
    },
    "catppuccin": {
        "dim": "#bac2de",
        "faint": "#9399b2",
        "surface": "#242536",
        "userBg": "#313244",
        "selBg": "#45475a",
        "border": "#585b70",
        "alert": "#f598b3",
    },
    "nord": {
        "dim": "#bec8da",
        "faint": "#919cb2",
        "surface": "#272c36",
        "userBg": "#2e3440",
        "selBg": "#3b4252",
        "border": "#4c566a",
        "alert": "#e07a83",
    },
    "gruvbox": {
        "dim": "#d5c4a1",
        "faint": "#a89984",
        "surface": "#2e2b29",
        "userBg": "#3c3836",
        "selBg": "#504945",
        "border": "#665c54",
        "alert": "#fc6b57",
    },
    "rose-pine": {
        "dim": "#b4afd0",
        "faint": "#908caa",
        "surface": "#1f1d2e",
        "userBg": "#26233a",
        "selBg": "#393552",
        "border": "#524f67",
        "alert": "#f07c9c",
    },
    "paper": {
        "accent": "#0b5e57",
        "dim": "#374151",
        "faint": "#57606d",
        "surface": "#f3f4f6",
        "userBg": "#e5e7eb",
        "selBg": "#d1d5db",
        "border": "#9ca3af",
        "success": "#146c35",
        "warn": "#9a4708",
    },
    "solarized-light": {
        "accent": "#135884",
        "dim": "#3a5057",
        "faint": "#52686f",
        "surface": "#f5efdc",
        "userBg": "#eee8d5",
        "selBg": "#dfd8c3",
        "border": "#b5ae9a",
        "success": "#4d5e00",
        "warn": "#7d5b00",
        "alert": "#bd2a27",
    },
}


_PT_CACHE: dict[str, object] = {}
_HEX_CACHE: dict[str, dict[str, str]] = {}


def _pt_dict(
    *,
    accent: str,
    dim: str,
    faint: str,
    fg: str,
    chosen: str,
    warn: str,
    alert: str,
    band_bg: str,
    sel_bg: str,
) -> dict[str, str]:
    return {
        "prompt": f"{accent} bold",
        "placeholder": faint,
        "placeholder.key": dim,
        "auto-suggestion": faint,
        "bottom-toolbar": f"noreverse {dim}",
        "bar.model": f"noreverse {fg} bold",
        "bar.sep": f"noreverse {faint}",
        "bar.warn": f"noreverse {warn}",
        "bar.alert": f"noreverse {alert} bold",
        "ask": warn,
        "hint": dim,
        "pick.band": f"bg:{band_bg}",
        "pick.label": f"bg:{band_bg} {accent} bold",
        "pick.group": faint,
        "pick.cursor": f"{accent} bold",
        "pick.on": accent,
        "pick.off": faint,
        "pick.chosen": f"{chosen} bold",
        "pick.match": f"{accent} underline",
        "pick.note": dim,
        "pick.level": f"{accent} bold",
        "pick.range": faint,
        "pick.hint": faint,
        "completion-menu": f"bg:{band_bg} {fg}",
        "completion-menu.completion.current": f"bg:{sel_bg} {chosen}",
        "completion-menu.meta.completion": f"bg:{band_bg} {dim}",
        "completion-menu.meta.completion.current": f"bg:{sel_bg} {fg}",
    }


THEMES: dict[str, Theme] = {
    "default": Theme(
        name="default",
        label="Graphite Cyan",
        mode="dark",
        note="waza classic charcoal & crisp cyan",
        accent="cyan",
        dim="grey62",
        faint="grey42",
        user_bg="#e6edf3 on grey15",
        success="green",
        warn="yellow",
        alert="red",
        syntax="ansi_dark",
        shimmer_base=(115, 115, 115),
        shimmer_peak=(255, 255, 255),
        pt=_pt_dict(
            accent="ansicyan",
            dim="#808080",
            faint="#585858",
            fg="#d0d0d0",
            chosen="#ffffff",
            warn="ansiyellow",
            alert="ansired",
            band_bg="#262626",
            sel_bg="#3a3a3a",
        ),
    ),
    "tokyo-night": Theme(
        name="tokyo-night",
        label="Tokyo Night",
        mode="dark",
        note="midnight indigo & electric sky blue",
        accent="#7aa2f7",
        dim="#a9b1d6",
        faint="#565f89",
        user_bg="#c0caf5 on #1f2335",
        success="#9ece6a",
        warn="#e0af68",
        alert="#f7768e",
        syntax="one-dark",
        shimmer_base=(86, 95, 137),
        shimmer_peak=(192, 202, 245),
        pt=_pt_dict(
            accent="#7aa2f7",
            dim="#737aa2",
            faint="#565f89",
            fg="#c0caf5",
            chosen="#ffffff",
            warn="#e0af68",
            alert="#f7768e",
            band_bg="#1f2335",
            sel_bg="#292e42",
        ),
    ),
    "catppuccin": Theme(
        name="catppuccin",
        label="Catppuccin Mocha",
        mode="dark",
        note="soft pastel lavender over warm mocha",
        accent="#cba6f7",
        dim="#a6adc8",
        faint="#6c7086",
        user_bg="#cdd6f4 on #313244",
        success="#a6e3a1",
        warn="#f9e2af",
        alert="#f38ba8",
        syntax="dracula",
        shimmer_base=(127, 132, 156),
        shimmer_peak=(245, 224, 220),
        pt=_pt_dict(
            accent="#cba6f7",
            dim="#9399b2",
            faint="#6c7086",
            fg="#cdd6f4",
            chosen="#ffffff",
            warn="#f9e2af",
            alert="#f38ba8",
            band_bg="#313244",
            sel_bg="#45475a",
        ),
    ),
    "nord": Theme(
        name="nord",
        label="Nord Frost",
        mode="dark",
        note="arctic polar slate & glacial cyan",
        accent="#88c0d0",
        dim="#aeb7c9",
        faint="#616e88",
        user_bg="#eceff4 on #2e3440",
        success="#a3be8c",
        warn="#ebcb8b",
        alert="#bf616a",
        syntax="nord",
        shimmer_base=(97, 110, 136),
        shimmer_peak=(236, 239, 244),
        pt=_pt_dict(
            accent="#88c0d0",
            dim="#8f9bb3",
            faint="#616e88",
            fg="#d8dee9",
            chosen="#eceff4",
            warn="#ebcb8b",
            alert="#bf616a",
            band_bg="#2e3440",
            sel_bg="#3b4252",
        ),
    ),
    "gruvbox": Theme(
        name="gruvbox",
        label="Gruvbox Warm",
        mode="dark",
        note="retro warm umber & amber gold",
        accent="#fabd2f",
        dim="#bdae93",
        faint="#7c6f64",
        user_bg="#ebdbb2 on #3c3836",
        success="#b8bb26",
        warn="#fe8019",
        alert="#fb4934",
        syntax="gruvbox-dark",
        shimmer_base=(124, 111, 100),
        shimmer_peak=(251, 241, 199),
        pt=_pt_dict(
            accent="#fabd2f",
            dim="#a89984",
            faint="#7c6f64",
            fg="#ebdbb2",
            chosen="#fbf1c7",
            warn="#fe8019",
            alert="#fb4934",
            band_bg="#3c3836",
            sel_bg="#504945",
        ),
    ),
    "rose-pine": Theme(
        name="rose-pine",
        label="Rosé Pine",
        mode="dark",
        note="twilight plum, muted rose & foam",
        accent="#ebbcba",
        dim="#908caa",
        faint="#6e6a86",
        user_bg="#e0def4 on #26233a",
        success="#9ccfd8",
        warn="#f6c177",
        alert="#eb6f92",
        syntax="night-owl",
        shimmer_base=(110, 106, 134),
        shimmer_peak=(224, 222, 244),
        pt=_pt_dict(
            accent="#ebbcba",
            dim="#908caa",
            faint="#6e6a86",
            fg="#e0def4",
            chosen="#ffffff",
            warn="#f6c177",
            alert="#eb6f92",
            band_bg="#26233a",
            sel_bg="#403d52",
        ),
    ),
    "paper": Theme(
        name="paper",
        label="Paper Light",
        mode="light",
        note="editorial daylight ink & deep teal",
        accent="#0f766e",
        dim="#4b5563",
        faint="#8a8f98",
        user_bg="#111827 on #e5e7eb",
        success="#15803d",
        warn="#b45309",
        alert="#b91c1c",
        syntax="gruvbox-light",
        shimmer_base=(148, 154, 164),
        shimmer_peak=(17, 24, 39),
        pt=_pt_dict(
            accent="#0f766e",
            dim="#4b5563",
            faint="#8a8f98",
            fg="#1f2937",
            chosen="#000000",
            warn="#b45309",
            alert="#b91c1c",
            band_bg="#e5e7eb",
            sel_bg="#d1d5db",
        ),
    ),
    "solarized-light": Theme(
        name="solarized-light",
        label="Solarized Light",
        mode="light",
        note="warm cream parchment & ocean blue",
        accent="#1d6fa5",
        dim="#586e75",
        faint="#657b83",
        user_bg="#073642 on #eee8d5",
        success="#5d7000",
        warn="#8a6500",
        alert="#dc322f",
        syntax="solarized-light",
        shimmer_base=(147, 161, 161),
        shimmer_peak=(7, 54, 66),
        pt=_pt_dict(
            accent="#268bd2",
            dim="#586e75",
            faint="#93a1a1",
            fg="#073642",
            chosen="#002b36",
            warn="#b58900",
            alert="#dc322f",
            band_bg="#eee8d5",
            sel_bg="#d9d2be",
        ),
    ),
}

DEFAULT = "default"


def names():
    return list(THEMES)


def get(name=None) -> Theme:
    key = (name or "").strip().lower()
    return THEMES.get(key, THEMES[DEFAULT])


def chosen_name() -> str:
    wanted = (os.environ.get("WAZA_THEME") or config.get("theme") or DEFAULT).strip().lower()
    return wanted if wanted in THEMES else DEFAULT


def current() -> Theme:
    return THEMES[chosen_name()]
