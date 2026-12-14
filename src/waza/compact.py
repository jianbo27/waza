"""Keeping a long conversation inside the context window.

The namespace holds the data, so a compacted conversation only has to carry intent: what the user wants,
what was decided, what comes next. The variables are listed under that note as they are. Nothing is thrown
away: turns that leave the conversation go to `transcript`, a list in the namespace that the model can
search with Python.
"""

import itertools
import os
import reprlib
import types

SOFT = 0.6  # past this share of the budget, compact before the next task starts
HARD = 0.85  # past this, compact mid-task, before the next model call
TARGET = 0.4  # trimming old outputs is enough when it gets the conversation under this
KEEP = 3  # the latest outputs are never trimmed
BUDGET = 200_000  # default token budget, even for models with a larger window: long contexts cost more and work worse

SUMMARY = """\
Context is running out: this conversation will be replaced by a note you write now. Your variables, functions \
and tools stay in the namespace and are listed under the note, so don't copy data a variable holds; name the variable.

Write the note to yourself, to carry on from. Cover:
- what the user wants, and any preferences or corrections they gave
- each task so far in a line: what was done and the result
- facts you found that no variable holds: paths, names, numbers, what caused an error
- decisions and why they were made
- the task in progress, if any: what is done and the next step

Reply with the note only, as plain text and lists, without a ```python block."""


def budget(model, context=None):
    """Tokens the conversation may use: the caller's number, else WAZA_CONTEXT, else the model's window up to BUDGET."""
    raw = context if context is not None else os.environ.get("WAZA_CONTEXT")
    if raw:
        try:
            n = int(raw)
            if n > 0:
                return n
        except ValueError:
            pass
    return min(getattr(model, "window", None) or 128_000, BUDGET)


def too_long(error):
    """Whether a provider error says the request didn't fit the context window."""
    s = str(error).lower()
    if any(
        k in s
        for k in (
            "prompt is too long",
            "context_length_exceeded",
            "maximum context length",
            "exceeds the maximum number of tokens",
            "exceeds the context window",
            "input is too long",
            "request too large",
            "payload too large",
        )
    ):
        return True
    return "context" in s and any(w in s for w in ("maximum", "exceed", "too long", "too large", "limit")) and (
        "token" in s or "window" in s or "length" in s
    )


_TEXT_CACHE: dict[int, tuple[object, int, str]] = {}


def text_of(content):
    """The text of a message, whether a string or a provider's list of content blocks."""
    if isinstance(content, str):
        return content
    if not content:
        return ""
    if not isinstance(content, (list, tuple)):
        return str(content)
    key = id(content)
    n = len(content)
    hit = _TEXT_CACHE.get(key)
    if hit is not None and hit[0] is content and hit[1] == n:
        return hit[2]
    parts = []
    has_non_text = False
    for b in content:
        if isinstance(b, dict):
            if b.get("type") == "text":
                parts.append(b.get("text") or "")
            else:
                has_non_text = True
        elif getattr(b, "type", None) == "text":
            parts.append(getattr(b, "text", None) or "")
        else:
            has_non_text = True
    out = "\n".join(parts)
    if not has_non_text and n <= 16 and len(out) <= 32_768:
        if len(_TEXT_CACHE) >= 256:
            _TEXT_CACHE.clear()
        _TEXT_CACHE[key] = (content, n, out)
    return out


class _FastRepr(reprlib.Repr):
    """Like reprlib.Repr, but previews dicts/sets in O(max) via islice instead of O(N log N) sorting."""

    def repr_dict(self, x, level):
        n = len(x)
        if n == 0:
            return "{}"
        if level <= 0:
            return "{...}"
        newlevel = level - 1
        repr1 = self.repr1
        pieces = [f"{repr1(k, newlevel)}: {repr1(v, newlevel)}" for k, v in itertools.islice(x.items(), self.maxdict)]
        if n > self.maxdict:
            pieces.append("...")
        return "{" + ", ".join(pieces) + "}"

    def repr_set(self, x, level):
        n = len(x)
        if n == 0:
            return "set()"
        if level <= 0:
            return "set(...)"
        newlevel = level - 1
        repr1 = self.repr1
        pieces = [repr1(elem, newlevel) for elem in itertools.islice(x, self.maxset)]
        if n > self.maxset:
            pieces.append("...")
        return "{" + ", ".join(pieces) + "}"

    def repr_frozenset(self, x, level):
        n = len(x)
        if n == 0:
            return "frozenset()"
        if level <= 0:
            return "frozenset(...)"
        newlevel = level - 1
        repr1 = self.repr1
        pieces = [repr1(elem, newlevel) for elem in itertools.islice(x, self.maxfrozenset)]
        if n > self.maxfrozenset:
            pieces.append("...")
        return "frozenset({" + ", ".join(pieces) + "})"


_short = _FastRepr()
_short.maxstring, _short.maxother = 40, 80
_short.maxlist = _short.maxtuple = _short.maxset = _short.maxfrozenset = _short.maxdict = 4
_short.maxlevel = 2


_PRIMITIVE_PEEK = (int, float, bool, type(None), complex)
_CONTAINER_PEEK = (list, tuple, dict, set, frozenset)
_DATA_TYPES = frozenset({str, bytes, bytearray, int, float, bool, type(None), complex, list, dict, tuple, set, frozenset})


def peek(value):
    """One line about a value: its type, its size and the start of its repr."""
    t = type(value)
    if t in _PRIMITIVE_PEEK:
        return f"{t.__name__} = {value!r}"
    if t is str:
        n = len(value)
        if n <= 40:
            raw = repr(value)
        else:
            raw = repr(value[:18])[:-1] + "..." + repr(value[-17:])[1:]
        shown = " ".join(raw.split()) if ("\n" in raw or "\t" in raw or "  " in raw) else raw
        return f"str, {n} chars = {shown}"
    if t is bytes:
        n = len(value)
        raw = _short.repr(value)
        shown = " ".join(raw.split()) if ("\n" in raw or "\t" in raw or "  " in raw) else raw
        return f"bytes, {n} bytes = {shown}"
    if t in _CONTAINER_PEEK:
        size = f", {len(value)} items"
    else:
        size = ""
        try:
            shape = getattr(value, "shape", None)
            if isinstance(shape, tuple):
                size = f" {shape}"
            elif not isinstance(value, (int, float, complex, bool)):
                unit = "chars" if isinstance(value, str) else "bytes" if isinstance(value, bytes) else "items"
                size = f", {len(value)} {unit}"
        except Exception:
            pass
    try:
        raw = _short.repr(value)
        shown = " ".join(raw.split()) if ("\n" in raw or "\t" in raw or "  " in raw) else raw
    except Exception:
        shown = "?"
    return f"{t.__name__}{size} = {shown}"


def inventory(ns, skip=(), limit=60):
    """What the namespace holds, minus names in skip and names starting with _. The newest values come last."""
    skip_set = skip if isinstance(skip, (set, frozenset, dict)) else set(skip)
    ns_name = ns.get("__name__")
    raw_values, raw_defs, modules = [], [], []
    data_types = _DATA_TYPES
    for name, v in list(ns.items()):
        if name.startswith("_") or name in skip_set:
            continue
        if type(v) in data_types:
            raw_values.append((name, v))
            continue
        try:
            imported = isinstance(v, types.ModuleType) or (
                isinstance(v, (type, types.FunctionType, types.BuiltinFunctionType))
                and getattr(v, "__module__", None) != ns_name
            )
        except Exception:
            imported = False
        if imported:
            modules.append(name)  # from pathlib import Path lists Path here
        elif isinstance(v, type):
            raw_defs.append((name, None))
        elif isinstance(v, types.FunctionType):
            raw_defs.append((name, v))
        else:
            raw_values.append((name, v))
    lines = []
    if len(raw_values) > limit:
        lines.append(f"- … {len(raw_values) - limit} older values not shown")
    for name, v in raw_values[-limit:]:
        lines.append(f"- {name}: {peek(v)}"[:240])
    if raw_defs:
        import inspect

        defs = []
        for name, v in raw_defs[-limit:]:
            if v is None:
                defs.append(f"class {name}")
            else:
                try:
                    defs.append(f"{name}{inspect.signature(v)}")
                except (TypeError, ValueError):
                    defs.append(f"{name}(...)")
        lines.append("Defined: " + ", ".join(defs))
    if modules:
        lines.append(
            "Imported: " + ", ".join(modules[:limit]) + (f", and {len(modules) - limit} more" if len(modules) > limit else "")
        )
    return "\n".join(lines) or "(empty)"
