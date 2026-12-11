"""The OS sandbox around the worker process: Seatbelt on macOS, bubblewrap on Linux.

Code in the sandbox can read files, except credential stores; write only in the working directory, the tools
directory and temporary directories; and reach the network only when the policy allows it. Inside a writable
directory, git hooks, the git config and .envrc stay read-only, because they run code later, outside the sandbox.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Under the home directory: credential stores that sandboxed code may not read.
CREDENTIALS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".password-store",
    ".config/gcloud",
    ".config/gh",
    ".config/anthropic",
    ".config/waza",  # the providers saved with /connect
    ".config/magpie",  # magpie's sign-ins, providers and gateway keys
    "Library/Keychains",
)
from .handoff import SECRET

PROTECTED = (
    ".git/hooks",
    ".git/config",
    ".envrc",
    ".waza/sessions",
    ".waza/.import",
    ".waza/log.jsonl",
    ".waza/history",
    ".waza/.gitignore",
    ".waza/memory.json",
    ".waza/mcp.json",
)  # inside a writable directory, still read-only
SAFE_GIT_FLAGS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.pager=cat")


def clean_env(keep: tuple[str, ...] = ()) -> dict[str, str]:
    """Host environment with SECRET-matching variables stripped (optionally preserving explicit names)."""
    keep_set = set(keep)
    return {k: v for k, v in os.environ.items() if k in keep_set or not SECRET.search(k)}

# Mach services a sandboxed process may look up on macOS: user and group lookups, notifications, logging and
# preferences. Not LaunchServices or Apple Events, which would let it start programs outside the sandbox.
MACH = (
    "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.opendirectoryd.membership",
    "com.apple.system.DirectoryService.libinfo_v1",
    "com.apple.system.notification_center",
    "com.apple.system.logger",
    "com.apple.logd",
    "com.apple.cfprefsd.daemon",
    "com.apple.cfprefsd.agent",
)
MACH_NETWORK = (
    "com.apple.mDNSResponder",
    "com.apple.dnssd.service",
    "com.apple.SystemConfiguration.configd",
    "com.apple.SystemConfiguration.DNSConfiguration",
    "com.apple.SystemConfiguration.SCNetworkReachability",
    "com.apple.SystemConfiguration.NetworkInformation",
    "com.apple.cfnetwork.cfnetworkagent",
    "com.apple.nehelper",
    "com.apple.networkd",
    "com.apple.nesessionmanager",
    "com.apple.trustd",
    "com.apple.trustd.agent",
    "com.apple.TrustEvaluationAgent",
    "com.apple.ocspd",
)

BLOCKED = re.compile(
    r"Operation not permitted|Read-only file system|nodename nor servname|Temporary failure in name resolution"
    r"|Name or service not known|Network is unreachable|Could not resolve host|getaddrinfo failed"
)


_BACKEND_CACHE: tuple[str, str, str | None] | None = None


def _probe(argv):
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=3, env=clean_env()).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _backend_disk_sig(exe):
    try:
        st = os.stat(exe)
        rel = os.uname().release if hasattr(os, "uname") else ""
        uid = os.geteuid() if hasattr(os, "geteuid") else 0
        aa = ""
        if sys.platform.startswith("linux"):
            try:
                aa = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip()
            except OSError:
                pass
        return f"{sys.platform}:{rel}:{uid}:{exe}:{st.st_mtime_ns}:{st.st_size}:{aa}"
    except OSError:
        return ""


def _backend_cache_path():
    return Path.home() / ".cache" / "waza" / "sandbox-backend.txt"


def backend():
    """The sandbox this system supports: "seatbelt", "bwrap", or None."""
    global _BACKEND_CACHE
    path_env = os.environ.get("PATH", "")
    if _BACKEND_CACHE is not None and _BACKEND_CACHE[0] == sys.platform and _BACKEND_CACHE[1] == path_env:
        return _BACKEND_CACHE[2]
    res = None
    exe = None
    candidate = None
    probe_argv = None
    if sys.platform == "darwin":
        exe = shutil.which("sandbox-exec")
        if exe:
            candidate = "seatbelt"
            probe_argv = ["sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]
    elif sys.platform.startswith("linux"):
        exe = shutil.which("bwrap")
        if exe:
            candidate = "bwrap"
            probe_argv = ["bwrap", "--ro-bind", "/", "/", "--", "/bin/true"]
    if exe and candidate and probe_argv:
        use_disk = os.environ.get("WAZA_SANDBOX_NO_CACHE", "").strip().lower() not in ("1", "true", "yes")
        sig = _backend_disk_sig(exe) if use_disk else ""
        cp = _backend_cache_path()
        cached_val: Any = False
        if sig:
            try:
                lines = cp.read_text(encoding="utf-8").splitlines()
                if len(lines) >= 2 and lines[0] == sig and lines[1] in (candidate, "none"):
                    cached_val = None if lines[1] == "none" else lines[1]
            except (OSError, UnicodeDecodeError):
                cached_val = False
        if cached_val is not False:
            res = cached_val
        else:
            res = candidate if _probe(probe_argv) else None
            if sig:
                tmp_path = None
                try:
                    cp.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp_path = tempfile.mkstemp(prefix=".sandbox-backend-", dir=str(cp.parent))
                    try:
                        os.write(fd, f"{sig}\n{res or 'none'}\n".encode())
                    finally:
                        os.close(fd)
                    os.replace(tmp_path, cp)
                except OSError:
                    if tmp_path:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
    _BACKEND_CACHE = (sys.platform, path_env, res)
    return res


def credential_paths():
    """The credential stores to hide: those under the home directory (and symlink targets), XDG_CONFIG_HOME, and ANTHROPIC_CONFIG_DIR."""
    home = _real(Path.home())
    raw = [home / c for c in CREDENTIALS]
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        xdg_path = Path(xdg).expanduser()
        for name in ("magpie", "gh", "gcloud", "anthropic", "waza"):
            raw.append(xdg_path / name)
    ant_cfg = os.environ.get("ANTHROPIC_CONFIG_DIR")
    if ant_cfg:
        raw.append(Path(ant_cfg).expanduser())
    seen: set[Path] = set()
    found: list[Path] = []
    for p in raw:
        for cand in (p, _real(p)):
            if cand not in seen:
                seen.add(cand)
                found.append(cand)
    return found


def _real(p):
    return Path(os.path.realpath(Path(p).expanduser()))


def _git_protected_subpaths(rp: Path) -> list[Path]:
    """Resolve config/ and hooks/ under a linked git worktree's gitdir and commondir."""
    git_p = rp / ".git"
    if not (git_p.is_file() and not git_p.is_symlink()):
        return []
    out: list[Path] = []
    try:
        first = git_p.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        if first.lower().startswith("gitdir:"):
            gd = Path(first[7:].strip())
            gd = (rp / gd).resolve() if not gd.is_absolute() else gd.resolve()
            git_dirs = [gd]
            commondir_f = gd / "commondir"
            if commondir_f.is_file() and not commondir_f.is_symlink():
                try:
                    cd_txt = commondir_f.read_text(encoding="utf-8", errors="replace").strip()
                    if cd_txt:
                        cd = Path(cd_txt)
                        git_dirs.append((gd / cd).resolve() if not cd.is_absolute() else cd.resolve())
                except OSError:
                    pass
            for d in git_dirs:
                for sub in ("config", "hooks"):
                    out.append(d / sub)
    except (OSError, IndexError):
        pass
    return out


@dataclass
class Policy:
    """What sandboxed code may do.

    provider: "local" (OS Seatbelt / bubblewrap), "e2b" (E2B cloud microVM), or "daytona" (Daytona cloud workspace).
    write: local directories local sandboxed code may write in; network: whether local sandboxed code may connect anywhere.
    """

    write: list = field(default_factory=list)
    network: bool = False
    provider: str = "local"
    template: str = ""
    api_url: str = ""
    target: str = ""

    def __post_init__(self):
        self.provider = (self.provider or "local").strip().lower()
        self.write = [_real(p) for p in self.write]

    @property
    def is_remote(self) -> bool:
        return self.provider in ("e2b", "daytona")

    @classmethod
    def default(cls, home, network=False):
        """The working directory (unless it is the home or root directory), the tools directory, and WAZA_SANDBOX_WRITE."""
        cwd, write = _real(Path.cwd()), []
        if cwd not in (_real(Path.home()), Path("/")):
            write.append(cwd)
        write.append(_real(Path(home) / "tools"))
        write += [_real(p) for p in os.environ.get("WAZA_SANDBOX_WRITE", "").split(os.pathsep) if p]
        return cls(write, network)

    @classmethod
    def cloud(cls, provider: str, *, template: str = "", api_url: str = "", target: str = ""):
        """A remote cloud sandbox policy for E2B or Daytona."""
        prov = (provider or "").strip().lower()
        if prov not in ("e2b", "daytona"):
            raise ValueError(f"unknown cloud sandbox provider: {provider!r} (expected 'e2b' or 'daytona')")
        return cls(write=[], network=True, provider=prov, template=(template or "").strip(), api_url=(api_url or "").strip(), target=(target or "").strip())

    def describe(self):
        """The policy in a sentence or two, for the model."""
        if self.is_remote:
            name = "E2B" if self.provider == "e2b" else "Daytona"
            tmpl = f" (template {self.template})" if self.template else ""
            return (
                f"Your code runs in a remote {name} cloud sandbox{tmpl} with a persistent Python namespace and an isolated Linux "
                "filesystem. Local host files are not directly visible unless uploaded with `/sandbox sync`; tools you save via "
                "`make_tool` are automatically synced back to the user's local `~/.waza/tools`."
            )
        dirs = ", ".join(str(p) for p in self.write) or "no project directories"
        net = "It can use the network." if self.network else "It has no network access."
        return (
            "Your code runs in a sandbox. It can read files, except credential stores such as ~/.ssh, and write only in "
            f"{dirs} and the temporary directory. {net} If a task needs more, say so: the user can run /sandbox net on "
            "(for network) or /sandbox off (full host access)."
        )

    def label(self):
        if self.is_remote:
            return f"{self.provider} ({self.template})" if self.template else self.provider
        return "sandbox + net" if self.network else "sandbox"

    def flags(self):
        """CLI flags that give a sub-agent the same policy."""
        if self.is_remote:
            out = ["--sandbox", self.provider]
            if self.template:
                out += ["--sandbox-template", self.template]
            return out
        return ["--net"] if self.network else []

    # --- launching ---

    def wrap(self, argv, tmp):
        """argv run inside the sandbox, with tmp as its private temporary directory."""
        for p in self.write:
            p.mkdir(parents=True, exist_ok=True)
        try:  # bubblewrap hides only what exists when the worker starts, and /connect may save a key later
            (Path.home() / ".config" / "waza").mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            pass  # a home directory waza can't write in can't get a saved key either
        kind = backend()
        if kind == "seatbelt":
            return ["sandbox-exec", "-p", self.seatbelt(tmp), *argv]
        if kind == "bwrap":
            return ["bwrap", *self.bwrap_args(tmp), "--", *argv]
        raise OSError("no OS sandbox on this system (on Linux, install bubblewrap)")

    def environment(self, tmp):
        """The worker's environment: waza's own, minus anything that looks like a credential."""
        env = {k: v for k, v in os.environ.items() if not SECRET.search(k)}
        tmp_dir = "/tmp" if backend() == "bwrap" else str(tmp)
        cache_dir = os.path.join(tmp_dir, "cache")
        env.update(
            TMPDIR=tmp_dir,
            TMP=tmp_dir,
            TEMP=tmp_dir,
            XDG_CACHE_HOME=cache_dir,
            UV_CACHE_DIR=os.path.join(cache_dir, "uv"),
            PIP_CACHE_DIR=os.path.join(cache_dir, "pip"),
            npm_config_cache=os.path.join(cache_dir, "npm"),
            PYTHONDONTWRITEBYTECODE="1",
        )
        return env

    def seatbelt(self, tmp):
        def paths(kind, items):
            return " ".join(f'({kind} "{_quote(p)}")' for p in items)

        writable = [*self.write, _real(tmp), Path("/private/tmp")]
        protected = []
        seen_prot: set[Path] = set()
        git_files: list[Path] = []
        for rp in self.write:
            for name in PROTECTED:
                for cand in (rp / name, _real(rp / name)):
                    if cand not in seen_prot:
                        seen_prot.add(cand)
                        protected.append(cand)
            git_p = rp / ".git"
            if git_p.is_file() and not git_p.is_symlink():
                git_files.append(git_p)
                for target_sub in _git_protected_subpaths(rp):
                    for cand in (target_sub, _real(target_sub)):
                        if cand not in seen_prot:
                            seen_prot.add(cand)
                            protected.append(cand)
        anchored_dirs = [p for rp in self.write for p in (rp / ".git", rp / ".waza")]
        services = MACH + (MACH_NETWORK if self.network else ())
        rules = [
            "(version 1)",
            "(deny default)",
            "(allow process-exec process-fork)",
            "(allow signal (target same-sandbox))",
            "(allow process-info* (target same-sandbox))",
            "(allow sysctl-read)",
            "(allow user-preference-read)",
            "(allow ipc-posix-shm ipc-posix-sem)",
            "(allow pseudo-tty)",
            "(allow file-ioctl)",
            "(allow file-read*)",
            f"(deny file-read* {paths('subpath', credential_paths())})",
            "(allow file-write* "
            '(literal "/dev/null") (literal "/dev/zero") (literal "/dev/dtracehelper") '
            '(regex #"^/dev/tty") (regex #"^/dev/fd/") ' + paths("subpath", writable) + ")",
        ]
        if protected:
            rules.append(f"(deny file-write* {paths('subpath', protected)})")
        if git_files:
            rules.append(f"(deny file-write* {paths('literal', git_files)})")
        if anchored_dirs:
            # Block renaming or replacing `.git` / `.waza` themselves to bypass protected subpath rules.
            rules.append(f"(deny file-write-unlink file-write-create {paths('literal', anchored_dirs)})")
        # Nor written, renamed or replaced, even when the working directory holds one (waza run in ~/.config).
        rules.append(f"(deny file-write* {paths('subpath', credential_paths())})")
        rules.append("(allow mach-lookup " + " ".join(f'(global-name "{s}")' for s in services) + ")")
        if self.network:
            # IP + macOS DNS/network statistics/proxy helpers; Unix sockets such as Docker's stay closed.
            rules.append('(allow mach-register (local-name-prefix ""))')
            rules.append(
                "(allow network-outbound (remote ip)) (allow network-inbound (local ip)) (allow network-bind (local ip)) "
                '(allow network-outbound (literal "/private/var/run/mDNSResponder") '
                '(control-name "com.apple.netsrc") (control-name "com.apple.network.statistics")) (allow system-socket)'
            )
        return "\n".join(rules)

    def bwrap_args(self, tmp=None):
        args = ["--die-with-parent", "--new-session", "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        args += ["--tmpfs", "/tmp"]
        if not self.network:
            args.append("--unshare-net")
        for rp in self.write:
            args += ["--bind", str(rp), str(rp)]
            waza_dir = rp / ".waza"
            if waza_dir.is_dir() and not waza_dir.is_symlink():
                # Mount .waza/ read-only so sandboxed code cannot create .waza/mcp.json (host RCE) or .waza/memory.json,
                # then selectively re-bind .waza/tools writable when present.
                args += ["--ro-bind", str(waza_dir), str(waza_dir)]
                tools_dir = waza_dir / "tools"
                if tools_dir.is_dir() and not tools_dir.is_symlink():
                    args += ["--bind", str(tools_dir), str(tools_dir)]
        for rp in self.write:
            for name in PROTECTED:
                if (rp / name).exists() and not (rp / name).is_symlink():
                    args += ["--ro-bind", str(rp / name), str(rp / name)]
            git_p = rp / ".git"
            if git_p.is_file() and not git_p.is_symlink():
                args += ["--ro-bind", str(git_p), str(git_p)]
                for target_sub in _git_protected_subpaths(rp):
                    if target_sub.exists() and not target_sub.is_symlink():
                        args += ["--ro-bind", str(target_sub), str(target_sub)]
        for target in credential_paths():
            if target.is_symlink():
                continue  # its resolved target is also in credential_paths()
            if target.is_dir():
                args += ["--tmpfs", str(target), "--remount-ro", str(target)]
            elif target.exists():
                args += ["--ro-bind", "/dev/null", str(target)]
        return args


def _quote(path):
    return str(path).replace("\\", "\\\\").replace('"', '\\"')
