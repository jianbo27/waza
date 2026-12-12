"""waza: an agent that acts in Python and makes its own tools."""

__version__ = "0.0.0.3"
__all__ = ["Agent", "Goal", "Reply", "Result", "Session", "Toolbox", "__version__"]

_LAZY = {
    "Agent": (".agent", "Agent"),
    "Goal": (".agent", "Goal"),
    "Result": (".agent", "Result"),
    "Session": ("._session", "Session"),
    "Reply": (".models", "Reply"),
    "Toolbox": (".toolbox", "Toolbox"),
}


def __getattr__(name):
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    mod, attr = target
    value = getattr(import_module(mod, __name__), attr)
    globals()[name] = value
    return value
