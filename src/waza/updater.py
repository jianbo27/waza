"""Version check, update notifications, and self-upgrade helpers for waza.

Checks PyPI (with GitHub Releases fallback) asynchronously in interactive sessions and caches the
result in ~/.cache/waza/update.json so startup stays instant and offline sessions stay silent.
Set WAZA_NO_UPDATE_CHECK=1 to disable automatic background checks.
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .sandbox import SAFE_GIT_FLAGS, clean_env

PYPI_URL = "https://pypi.org/pypi/waza/json"
GITHUB_RELEASE_URL = "https://api.github.com/repos/jianbo27/waza/releases/latest"
RELEASES_PAGE = "https://github.com/jianbo27/waza/releases"
_ALLOWED_RELEASE_HOSTS = frozenset({"pypi.org", "github.com"})

CACHE_TTL_OK = 30 * 60  # 30 minutes between successful background checks so new releases notify promptly
CACHE_TTL_ERR = 10 * 60  # 10 minutes backoff when offline or unreachable
DEFAULT_TIMEOUT = 2.5
_MAX_JSON_BYTES = 4_000_000

_VER_RE = re.compile(
    r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?"
    r"(?:[._-]?(dev|a|alpha|b|beta|rc)[._-]?(\d*))?"
    r"(?:[._-]?post[._-]?(\d+))?\s*$",
    re.IGNORECASE,
)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_STAGE = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "rc": 3}
_CHECK_LOCK = threading.Lock()


def _sanitize_text(raw: object, limit: int = 160) -> str:
    return _CTRL_RE.sub("", str(raw or "")).strip()[:limit]


def _safe_release_url(raw: object) -> str:
    url = _sanitize_text(raw, limit=300)
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return RELEASES_PAGE
    if parsed.scheme == "https" and (parsed.hostname or "").lower() in _ALLOWED_RELEASE_HOSTS:
        return url
    return RELEASES_PAGE


def _safe_checked_at(raw: object) -> float:
    try:
        val = float(raw) if raw is not None else 0.0  # ty: ignore[invalid-argument-type]
    except (TypeError, ValueError):
        return 0.0
    return val if math.isfinite(val) and val > 0 else 0.0


def _cache_is_fresh(cached: dict[str, Any], now: float) -> bool:
    checked_at = _safe_checked_at(cached.get("checked_at"))
    if checked_at <= 0:
        return False
    age = now - checked_at
    if age < 0:
        return False
    has_ver = isinstance(cached.get("latest"), str) and bool(parse_version(cached.get("latest")))
    ttl = CACHE_TTL_ERR if cached.get("error") else (CACHE_TTL_OK if has_ver else CACHE_TTL_ERR)
    return age < ttl


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https":
            raise urllib.error.URLError("refusing non-HTTPS redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def disabled() -> bool:
    """Whether automatic background update checks are disabled via WAZA_NO_UPDATE_CHECK."""
    val = os.environ.get("WAZA_NO_UPDATE_CHECK", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def cache_path() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "waza" / "update.json"


def parse_version(raw: str | None) -> tuple[int, int, int, int, int, int, int] | None:
    """Parse a 1-to-4-part PEP 440 / semver string into a comparable tuple (major, minor, patch, micro, stage, pre, post)."""
    if not raw or not isinstance(raw, str):
        return None
    m = _VER_RE.match(raw.strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    micro = int(m.group(4) or 0)
    tag = (m.group(5) or "").lower()
    if tag:
        stage = _STAGE[tag]
        pre = int(m.group(6) or 0)
    else:
        stage = 4  # final release sorts above dev/a/b/rc
        pre = 0
    post = int(m.group(7) or 0)
    return (major, minor, patch, micro, stage, pre, post)


def is_prerelease(raw: str | None) -> bool:
    parsed = parse_version(raw)
    return parsed is not None and parsed[4] < 4


def is_newer(latest: str | None, current: str | None = None) -> bool:
    """True when `latest` is strictly newer than `current`."""
    cur_v = parse_version(current or __version__)
    lat_v = parse_version(latest)
    if cur_v is None or lat_v is None:
        return False
    return lat_v > cur_v


def is_ahead(latest: str | None, current: str | None = None) -> bool:
    """True when `current` is strictly newer than the latest published release (e.g. local dev build)."""
    cur_v = parse_version(current or __version__)
    lat_v = parse_version(latest)
    if cur_v is None or lat_v is None:
        return False
    return cur_v > lat_v


def _read_cache() -> dict[str, Any]:
    p = cache_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(data: dict[str, Any]) -> None:
    p = cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".update.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError:
        pass


def clear_cache() -> None:
    try:
        cache_path().unlink(missing_ok=True)
    except OSError:
        pass


def _http_json(url: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"waza/{__version__}",
            "Accept": "application/json",
        },
    )
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(_MAX_JSON_BYTES)
    data = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
        raise ValueError("unexpected JSON response")
    return data


def _fetch_from_pypi(timeout: float = DEFAULT_TIMEOUT, include_pre: bool = False) -> dict[str, Any]:
    data = _http_json(PYPI_URL, timeout=timeout)
    raw_info = data.get("info")
    info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
    latest = str(info.get("version") or "").strip()
    if not include_pre and is_prerelease(latest):
        releases = data.get("releases")
        if isinstance(releases, dict):
            best: tuple[tuple[int, int, int, int, int, int, int], str] | None = None
            for ver, files in releases.items():
                pv = parse_version(ver)
                if pv is None or pv[4] < 4:
                    continue
                if isinstance(files, list) and files and all(isinstance(f, dict) and f.get("yanked") for f in files):
                    continue
                if best is None or pv > best[0]:
                    best = (pv, ver)
            if best is not None:
                latest = best[1]
    if not parse_version(latest):
        raise ValueError(f"invalid PyPI version {latest!r}")
    url = _safe_release_url(info.get("release_url") or f"https://pypi.org/project/waza/{latest}/")
    return {"latest": _sanitize_text(latest, 40), "release_url": url, "source": "pypi", "notes": ""}


def _fetch_from_github(timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    data = _http_json(GITHUB_RELEASE_URL, timeout=timeout)
    tag = _sanitize_text(data.get("tag_name") or "", 40)
    latest = tag.lstrip("vV")
    if not parse_version(latest):
        raise ValueError(f"invalid GitHub release tag {tag!r}")
    body = str(data.get("body") or "").strip()
    first_line = next((ln.strip().lstrip("#-* ") for ln in body.splitlines() if ln.strip()), "")
    url = _safe_release_url(data.get("html_url"))
    return {"latest": latest, "release_url": url, "source": "github", "notes": _sanitize_text(first_line, 140)}


def _fetch_latest(timeout: float = DEFAULT_TIMEOUT, current: str = __version__) -> dict[str, Any]:
    """Fetch latest release metadata from PyPI, falling back to GitHub Releases."""
    include_pre = is_prerelease(current)
    errors: list[str] = []
    for label, fn in (
        ("PyPI", lambda: _fetch_from_pypi(timeout=timeout, include_pre=include_pre)),
        ("GitHub", lambda: _fetch_from_github(timeout=timeout)),
    ):
        try:
            return fn()
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as e:
            errors.append(f"{label}: {e}")
    raise RuntimeError("; ".join(errors) or "network unavailable")


def _is_waza_repo(repo: Path) -> bool:
    pyproject = repo / "pyproject.toml"
    if not pyproject.is_file() or not (repo / ".git").exists():
        return False
    try:
        txt = pyproject.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return False
    return bool(re.search(r'(?m)^\s*name\s*=\s*["\']waza["\']\s*$', txt))


def detect_install(
    executable: str | None = None,
    module_file: str | None = None,
) -> tuple[str, list[str], str]:
    """Detect how waza was installed and return (method, argv, display_command)."""
    raw_exe = executable or sys.executable
    raw_mod = module_file or __file__
    candidates = [
        raw_exe.replace("\\", "/"),
        os.path.realpath(raw_exe).replace("\\", "/"),
        raw_mod.replace("\\", "/"),
        os.path.realpath(raw_mod).replace("\\", "/"),
    ]

    # 1. Homebrew Formula
    if any("/Cellar/waza/" in c for c in candidates):
        return ("homebrew", ["brew", "upgrade", "waza"], "brew upgrade waza")

    # 2. uv tool install
    if any("/uv/tools/waza/" in c for c in candidates):
        return ("uv", ["uv", "tool", "upgrade", "waza"], "uv tool upgrade waza")

    # 3. pipx
    if any("/pipx/venvs/waza/" in c for c in candidates):
        return ("pipx", ["pipx", "upgrade", "waza"], "pipx upgrade waza")

    # 4. Local git / editable source checkout (never match site-packages inside a user's project .venv!)
    mod_path = Path(os.path.realpath(raw_mod))
    if "site-packages" not in mod_path.parts and "dist-packages" not in mod_path.parts:
        for parent in mod_path.parents:
            if mod_path == parent / "src" / "waza" / "updater.py" and _is_waza_repo(parent):
                return ("git", ["git", "-C", str(parent), "pull", "--ff-only"], "git pull --ff-only")

    # 5. pip or uv pip in current Python environment
    py = raw_exe
    if importlib.util.find_spec("pip") is not None:
        return ("pip", [py, "-m", "pip", "install", "--upgrade", "waza"], "pip install -U waza")
    if shutil.which("uv"):
        return ("uv-pip", ["uv", "pip", "install", "--upgrade", "--python", py, "waza"], "uv pip install -U waza")
    return ("pip", [py, "-m", "pip", "install", "--upgrade", "waza"], "pip install -U waza")


def _format_result(
    *,
    current: str,
    latest: str | None,
    release_url: str = RELEASES_PAGE,
    source: str = "",
    notes: str = "",
    error: str | None = None,
    from_cache: bool = False,
) -> dict[str, Any]:
    method, cmd, display = detect_install()
    clean_latest = _sanitize_text(latest, 40) if isinstance(latest, str) and parse_version(latest) else None
    return {
        "current": current,
        "latest": clean_latest,
        "has_update": is_newer(clean_latest, current),
        "ahead": is_ahead(clean_latest, current),
        "release_url": _safe_release_url(release_url),
        "source": _sanitize_text(source, 32),
        "notes": _sanitize_text(notes, 140),
        "error": _sanitize_text(error, 200) if error else None,
        "from_cache": from_cache,
        "method": method,
        "command": cmd,
        "command_display": display,
    }


def cached_update(current: str = __version__) -> dict[str, Any] | None:
    """Instant (<0.1ms) cache-only check. Returns update info dict iff a newer version is cached."""
    if disabled():
        return None
    cached = _read_cache()
    latest = cached.get("latest")
    if not isinstance(latest, str) or not is_newer(latest, current):
        return None
    return _format_result(
        current=current,
        latest=latest,
        release_url=str(cached.get("release_url") or RELEASES_PAGE),
        source=str(cached.get("source") or ""),
        notes=str(cached.get("notes") or ""),
        from_cache=True,
    )


def check_latest(
    *,
    force: bool = False,
    current: str = __version__,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Check for the latest waza release, using the disk cache unless `force=True` or stale."""
    now = time.time()
    cached = _read_cache()
    if not force and _cache_is_fresh(cached, now):
        has_ver = isinstance(cached.get("latest"), str) and bool(parse_version(cached.get("latest")))
        return _format_result(
            current=current,
            latest=cached.get("latest") if has_ver else None,
            release_url=str(cached.get("release_url") or RELEASES_PAGE),
            source=str(cached.get("source") or ""),
            notes=str(cached.get("notes") or ""),
            error=None if has_ver else str(cached.get("error") or ""),
            from_cache=True,
        )

    with _CHECK_LOCK:
        # Double-check cache under lock so concurrent callers don't duplicate fetches or clobber fresher data.
        now = time.time()
        cached = _read_cache()
        if not force and _cache_is_fresh(cached, now):
            has_ver = isinstance(cached.get("latest"), str) and bool(parse_version(cached.get("latest")))
            return _format_result(
                current=current,
                latest=cached.get("latest") if has_ver else None,
                release_url=str(cached.get("release_url") or RELEASES_PAGE),
                source=str(cached.get("source") or ""),
                notes=str(cached.get("notes") or ""),
                error=None if has_ver else str(cached.get("error") or ""),
                from_cache=True,
            )
        try:
            fetched = _fetch_latest(timeout=timeout, current=current)
        except Exception as e:
            err = _sanitize_text(e, 200)
            prev_latest = cached.get("latest") if isinstance(cached.get("latest"), str) and parse_version(cached.get("latest")) else ""
            _write_cache(
                {
                    "checked_at": now,
                    "latest": prev_latest,
                    "release_url": _safe_release_url(cached.get("release_url")),
                    "source": _sanitize_text(cached.get("source") or "", 32),
                    "notes": _sanitize_text(cached.get("notes") or "", 140),
                    "error": err,
                }
            )
            return _format_result(
                current=current,
                latest=prev_latest or None,
                release_url=str(cached.get("release_url") or RELEASES_PAGE),
                source=str(cached.get("source") or ""),
                notes=str(cached.get("notes") or ""),
                error=err,
            )

        _write_cache(
            {
                "checked_at": now,
                "latest": fetched["latest"],
                "release_url": fetched["release_url"],
                "source": fetched["source"],
                "notes": fetched.get("notes", ""),
                "error": "",
            }
        )
        return _format_result(
            current=current,
            latest=fetched["latest"],
            release_url=fetched["release_url"],
            source=fetched["source"],
            notes=fetched.get("notes", ""),
        )


def check_async(
    on_update: Callable[[dict[str, Any]], None],
    *,
    current: str = __version__,
    timeout: float = DEFAULT_TIMEOUT,
) -> threading.Thread | None:
    """Non-blocking startup check: immediately reports cached updates, then refreshes in a daemon thread."""
    if disabled():
        return None
    notified: list[str] = []
    cached = cached_update(current=current)
    if cached is not None and cached.get("latest"):
        notified.append(str(cached["latest"]))
        try:
            on_update(cached)
        except Exception:
            pass

    # If cache is still fresh, skip spawning a thread completely.
    raw_cache = _read_cache()
    if _cache_is_fresh(raw_cache, time.time()):
        return None

    def _bg() -> None:
        try:
            res = check_latest(force=False, current=current, timeout=timeout)
            if res.get("has_update") and res.get("latest") and res["latest"] not in notified:
                on_update(res)
        except Exception:
            pass

    t = threading.Thread(target=_bg, name="waza-update-check", daemon=True)
    t.start()
    return t


def _probe_installed_version(method: str) -> str | None:
    """Best-effort check of the newly installed waza version without trusting workspace-local PATH binaries."""
    cwd_real = Path.cwd().resolve()
    cmds: list[list[str]] = []
    if method in ("pip", "uv-pip"):
        cmds.append([sys.executable, "-c", "import sys; sys.path = [p for p in sys.path if p not in ('', '.')]; import waza; print(waza.__version__)"])
    else:
        candidates: list[Path] = []
        if method == "homebrew":
            for prefix in ("/opt/homebrew/bin/waza", "/usr/local/bin/waza", "/home/linuxbrew/.linuxbrew/bin/waza"):
                p = Path(prefix)
                if p.exists():
                    candidates.append(p)
        else:
            sibling = Path(sys.executable).parent / ("waza.exe" if os.name == "nt" else "waza")
            if sibling.exists():
                candidates.append(sibling)
        for cand in candidates:
            try:
                resolved = cand.resolve()
            except OSError:
                continue
            # Refuse any binary located inside writable cwd (prevents sandboxed .venv/bin/waza PATH hijack).
            if resolved.is_relative_to(cwd_real):
                continue
            cmds.append([str(resolved), "--version"])
    env = clean_env()
    env["PYTHONSAFEPATH"] = "1"
    safe_cwd = tempfile.gettempdir()
    for argv in cmds:
        try:
            p = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=safe_cwd,
                env=env,
                timeout=5,
            )
            if p.returncode == 0:
                out = p.stdout.strip()
                if out:
                    ver = out.split()[-1].lstrip("vV")
                    if parse_version(ver):
                        return ver
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def run_update(
    *,
    method: str | None = None,
    command: list[str] | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    """Run the upgrade command for the detected installation method.

    Returns {"ok": bool, "method": str, "command": str, "output": str, "new_version": str | None, "error": str | None}.
    """
    det_method, det_cmd, det_display = detect_install()
    use_method = method or det_method
    use_cmd = list(command) if command is not None else det_cmd
    display = " ".join(use_cmd) if command is not None else det_display
    env = clean_env(keep=("SSH_AUTH_SOCK",) if use_method == "git" else ())
    # Never let a planted cwd/pip.py or cwd/uv.toml hijack host-side package upgrades.
    env["PYTHONSAFEPATH"] = "1"
    env["UV_NO_CONFIG"] = "1"
    if use_method == "git" and use_cmd and use_cmd[0] == "git" and "core.hooksPath=/dev/null" not in use_cmd:
        use_cmd = ["git", *SAFE_GIT_FLAGS, *use_cmd[1:]]

    repo: str | None = None
    if use_method == "git":
        for i, tok in enumerate(use_cmd):
            if tok == "-C" and i + 1 < len(use_cmd):
                repo = use_cmd[i + 1]
                break
    if use_method == "git" and repo is not None:
        from .sandbox import git_dir_is_suspicious

        if susp := git_dir_is_suspicious(repo):
            return {
                "ok": False,
                "method": use_method,
                "command": display,
                "output": "",
                "new_version": None,
                "error": f"refused to run git update in {repo}: {susp}",
            }
        try:
            st = subprocess.run(
                ["git", *SAFE_GIT_FLAGS, "-C", repo, "status", "--porcelain"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=tempfile.gettempdir(),
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return {
                "ok": False,
                "method": use_method,
                "command": display,
                "output": "",
                "new_version": None,
                "error": f"could not inspect local git checkout ({repo}): {e}",
            }
        if st.returncode != 0:
            return {
                "ok": False,
                "method": use_method,
                "command": display,
                "output": (st.stderr or st.stdout or "").strip(),
                "new_version": None,
                "error": f"git status failed in {repo} (exit {st.returncode}); aborting update",
            }
        if st.stdout.strip():
            return {
                "ok": False,
                "method": use_method,
                "command": display,
                "output": "",
                "new_version": None,
                "error": f"local git checkout ({repo}) has uncommitted changes; commit/stash first or run `git pull` manually",
            }

    if not use_cmd or (not os.path.isabs(use_cmd[0]) and shutil.which(use_cmd[0]) is None):
        return {
            "ok": False,
            "method": use_method,
            "command": display,
            "output": "",
            "new_version": None,
            "error": f"{use_cmd[0] if use_cmd else 'updater'} not found on PATH",
        }

    try:
        proc = subprocess.run(
            use_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=tempfile.gettempdir(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "method": use_method,
            "command": display,
            "output": "",
            "new_version": None,
            "error": f"update timed out after {timeout}s",
        }
    except OSError as e:
        return {
            "ok": False,
            "method": use_method,
            "command": display,
            "output": "",
            "new_version": None,
            "error": str(e),
        }

    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        tail = "\n".join(out.splitlines()[-12:]) if out else f"exit code {proc.returncode}"
        return {
            "ok": False,
            "method": use_method,
            "command": display,
            "output": tail,
            "new_version": None,
            "error": f"{display} failed (exit {proc.returncode})",
        }

    clear_cache()
    new_ver = _probe_installed_version(use_method)
    return {
        "ok": True,
        "method": use_method,
        "command": display,
        "output": "\n".join(out.splitlines()[-8:]) if out else "",
        "new_version": new_ver,
        "error": None,
    }
