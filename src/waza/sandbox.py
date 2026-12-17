"""The OS sandbox around the worker process: Seatbelt on macOS, bubblewrap on Linux.

Code in the sandbox can read files, except credential stores; write only in the working directory, the tools
directory and temporary directories; and reach the network only when the policy allows it. Inside a writable
directory, git's control files (hooks, config, commondir), .envrc and waza's own metadata stay read-only, because
they run code later, outside the sandbox.
"""

import os
import re
import shutil
import stat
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
    ".config/git/credentials",
    ".config/github-copilot",
    ".config/hub",
    ".config/op",
    ".config/configstore",  # npm and yarn CLIs' tokens
    ".codex/auth.json",
    ".claude/.credentials.json",
    ".claude.json",
    ".gemini/oauth_creds.json",
    ".cache/huggingface/token",
    ".cache/huggingface/stored_tokens",
    ".huggingface/token",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".gem/credentials",
    ".vault-token",
    ".terraform.d/credentials.tfrc.json",
    ".kaggle",
    ".bash_history",
    ".zsh_history",
    ".zsh_sessions",
    ".local/share/fish/fish_history",
    ".python_history",
    ".psql_history",
    ".mysql_history",
    ".local/share/keyrings",
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox",
)
from .handoff import SECRET

PROTECTED = (
    ".git/hooks",
    ".git/config",
    ".git/commondir",
    ".git/config.worktree",
    ".envrc",
    ".waza/sessions",
    ".waza/.import",
    ".waza/log.jsonl",
    ".waza/history",
    ".waza/.gitignore",
    ".waza/memory.json",
    ".waza/memory.lock",
    ".waza/projects",
    ".waza/mcp.json",
)  # inside a writable directory, still read-only
SAFE_GIT_FLAGS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.pager=cat")

# Files git reads config, hooks or another git directory from, in any repository under a writable directory
# (nested ones and submodules too), and `.git` itself so no repository appears or moves there. A sandbox that could
# write .git/commondir could point the user's next `git status` at a config that runs its commands.
GIT_CONTROL = (
    r"/\.git(/(commondir|config(\.worktree)?|hooks(/.*)?"
    r"|(modules/.+|worktrees/[^/]+)/(commondir|gitdir|config(\.worktree)?|hooks(/.*)?)))?$"
)
GIT_ADMIN_DIRS = r"/\.git/(modules|worktrees)(/[^/]+)?$"  # not renamed or replaced by a link elsewhere
# Unix sockets on Linux that reach a process outside the sandbox: Docker, Podman, the system D-Bus. The user's
# runtime directory (/run/user/UID: the session bus, systemd --user, gpg-agent, keyrings) is hidden as a whole.
HOST_SOCKETS = (
    "/run/docker.sock",
    "/var/run/docker.sock",
    "/run/podman/podman.sock",
    "/run/containerd/containerd.sock",
    "/run/dbus/system_bus_socket",
    "/var/run/dbus/system_bus_socket",
)
# Variables that point programs at those sockets; the worker doesn't get them.
SOCKET_ENV = ("DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS", "XDG_RUNTIME_DIR", "DOCKER_HOST", "GPG_AGENT_INFO")


def git_dir_is_suspicious(path=".") -> str | None:
    """Why waza shouldn't run git in the repository holding path, or None when it looks normal.

    A repository's `.git/commondir` tells git to take its config and hooks from another directory. Only a linked
    worktree's git directory has one that points elsewhere, so one in any other repository was planted, and a host
    `git status` there would run commands from a config sandboxed code wrote.
    """
    start = _real(path)
    for d in (start, *start.parents):
        dot = d / ".git"
        if not (dot.exists() or dot.is_symlink()):
            continue
        if dot.is_symlink():
            return f"{dot} is a symlink; it may have been planted to redirect git config and hooks. Remove it if you didn't make it."
        if dot.is_dir():
            gitdir, linked = dot.resolve(), False
        else:
            try:
                first = dot.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            except (OSError, IndexError):
                return None
            if not first.lower().startswith("gitdir:"):
                return None
            gd = Path(first[7:].strip())
            gitdir = (d / gd).resolve() if not gd.is_absolute() else gd.resolve()
            d_real = d.resolve()
            linked = False
            parent_git = gitdir.parent.parent
            # A legitimate linked worktree lives under an external repo's `<main>/.git/worktrees/<name>` (never
            # inside `d` itself, and backed by a real `.git` or bare repo outside `d` with matching `gitdir` backlink).
            if (
                gitdir.parent.name == "worktrees"
                and not parent_git.is_relative_to(d_real)
                and (parent_git / "HEAD").is_file()
                and (parent_git.name == ".git" or (parent_git / "objects").is_dir())
            ):
                back = gitdir / "gitdir"
                if back.is_file() and not back.is_symlink():
                    try:
                        back_target = Path(back.read_text(encoding="utf-8", errors="replace").strip())
                        back_resolved = (gitdir / back_target).resolve() if not back_target.is_absolute() else back_target.resolve()
                        linked = back_resolved == dot.resolve()
                    except OSError:
                        linked = False
            # A `.git` file pointing anywhere other than a verified linked worktree or a real `.git/modules/` dir
            # can redirect host git commands to attacker-written config/hooks without even needing a commondir.
            in_modules = any(p.name == "modules" and p.parent.name == ".git" for p in gitdir.parents)
            if not linked and not in_modules:
                return f"{dot} points git at {gitdir}; it may have been planted to redirect git config and hooks. Remove it if you didn't make it."
        commondir = gitdir / "commondir"
        if not (commondir.exists() or commondir.is_symlink()):
            return None
        if commondir.is_symlink() or not commondir.is_file():
            return f"{commondir} is not a regular file; it may have been planted. Remove it if you didn't make it."
        try:
            text = commondir.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        target = Path(text)
        target = (gitdir / target).resolve() if not target.is_absolute() else target.resolve()
        expected = gitdir.parent.parent if linked else gitdir
        if text and target == expected.resolve():
            return None
        return (
            f"{commondir} points git at {target}, so git would take its config and hooks from there; it may have been "
            "planted to run commands. Remove it if you didn't make it."
        )
    return None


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
    # Live under ~/.config/waza (which CREDENTIALS denies read/write to inside the sandbox) so sandboxed code
    # can never tamper with the cached backend detection result.
    return Path.home() / ".config" / "waza" / "sandbox-backend.txt"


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
                # Never trust or persist a negative ("none") cache entry: a transient probe timeout must fail closed.
                if len(lines) >= 2 and lines[0] == sig and lines[1] == candidate:
                    cached_val = lines[1]
            except (OSError, UnicodeDecodeError):
                cached_val = False
        if cached_val is not False:
            res = cached_val
        else:
            res = candidate if _probe(probe_argv) else None
            if sig and res:
                tmp_path = None
                try:
                    cp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    fd, tmp_path = tempfile.mkstemp(prefix=".sandbox-backend-", dir=str(cp.parent))
                    try:
                        os.write(fd, f"{sig}\n{res}\n".encode())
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


_CRED_PATHS_CACHE: tuple[tuple[str, str, str], list[Path]] | None = None


def credential_paths():
    """The credential stores to hide: those under the home directory (and symlink targets), XDG_CONFIG_HOME, and ANTHROPIC_CONFIG_DIR."""
    global _CRED_PATHS_CACHE
    home_raw = str(Path.home())
    xdg = os.environ.get("XDG_CONFIG_HOME") or ""
    ant_cfg = os.environ.get("ANTHROPIC_CONFIG_DIR") or ""
    cache_key = (home_raw, xdg, ant_cfg)
    hit = _CRED_PATHS_CACHE
    if hit is not None and hit[0] == cache_key:
        return list(hit[1])
    home = _real(Path.home())
    raw = [home / c for c in CREDENTIALS]
    if xdg:
        xdg_path = Path(xdg).expanduser()
        for name in ("magpie", "gh", "gcloud", "anthropic", "waza"):
            raw.append(xdg_path / name)
    if ant_cfg:
        raw.append(Path(ant_cfg).expanduser())
    seen: set[Path] = set()
    found: list[Path] = []
    for p in raw:
        for cand in (p, _real(p)):
            if cand not in seen:
                seen.add(cand)
                found.append(cand)
    _CRED_PATHS_CACHE = (cache_key, found)
    return list(found)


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
                for sub in ("config", "config.worktree", "hooks", "commondir", "gitdir"):
                    out.append(d / sub)
    except (OSError, IndexError):
        pass
    return out


def _admin_git_dirs(base: Path, depth: int = 0) -> list[Path]:
    """The git directories under .git/modules (submodule names may hold slashes) or .git/worktrees."""
    out: list[Path] = []
    try:
        children = sorted(base.iterdir())
    except OSError:
        return out
    for c in children:
        if not c.is_dir() or c.is_symlink():
            continue
        if (c / "HEAD").is_file():
            out.append(c)
            nested = c / "modules"
            if depth < 8 and nested.is_dir() and not nested.is_symlink():
                out += _admin_git_dirs(nested, depth + 1)
        elif depth < 8:
            out += _admin_git_dirs(c, depth + 1)
    return out


def _placeholder(path: Path, text: str) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    except OSError:
        return  # already there (git_dir_is_suspicious checks a commondir), or not ours to write
    with os.fdopen(fd, "w") as f:
        f.write(text)


def _worktree_config_on(gitdir: Path) -> bool:
    """Whether git reads config.worktree files here (extensions.worktreeConfig)."""
    try:
        text = (gitdir / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return re.search(r"(?im)^\s*worktreeconfig(?:\s*=\s*(true|yes|on|1))?(?:\s*[#;].*)?$", text) is not None


def _prepare_git_dirs(rp: Path) -> list[Path]:
    """For bubblewrap, which can only mount over what exists: give the repository at rp, and its submodules, the
    hooks directory and commondir file sandboxed code could otherwise create (and config.worktree, where git reads
    one). The commondir names its own directory, which git reads as if there were none (an empty one would make
    every git command fail). Returns the submodule and linked-worktree git directories under rp/.git."""
    gitdir = rp / ".git"
    if not gitdir.is_dir() or gitdir.is_symlink():
        return []
    admin: list[Path] = []
    for sub in ("modules", "worktrees"):
        base = gitdir / sub
        if base.is_dir() and not base.is_symlink():
            admin += _admin_git_dirs(base)
    main_worktree_config = _worktree_config_on(gitdir)
    for g in [gitdir, *admin]:
        linked = g.parent == gitdir / "worktrees"
        if main_worktree_config if linked else _worktree_config_on(g):
            _placeholder(g / "config.worktree", "")
        if linked:
            continue  # a linked worktree's own commondir points at the main .git, and git takes hooks from there
        try:
            (g / "hooks").mkdir(exist_ok=True)
        except OSError:
            pass
        _placeholder(g / "commondir", ".\n")
    return admin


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
    read_only: bool = False
    extra_dirs: list = field(default_factory=list)
    home_dir: Path | None = None

    def __post_init__(self):
        self.provider = (self.provider or "local").strip().lower()
        self.write = [] if self.read_only else [_real(p) for p in self.write]
        self.extra_dirs = [_real(p) for p in self.extra_dirs]
        if self.home_dir is not None:
            self.home_dir = _real(self.home_dir)

    @property
    def is_remote(self) -> bool:
        return self.provider in ("e2b", "daytona")

    @staticmethod
    def validate_extra_dir(raw: str | Path) -> Path:
        """Validate a user-supplied --add-dir path before granting local sandbox write access."""
        p = Path(raw).expanduser()
        rp = _real(p)
        user_home = _real(Path.home())
        if rp in (user_home, Path("/")):
            raise ValueError(f"refusing to add broad directory {rp} to sandbox writes")
        creds = credential_paths()
        if any(rp == cp or rp.is_relative_to(cp) or cp.is_relative_to(rp) for cp in creds):
            raise ValueError(f"refusing to add credential directory {rp} to sandbox writes")
        if not rp.exists():
            raise ValueError(f"directory does not exist: {raw}")
        if not rp.is_dir():
            raise ValueError(f"not a directory: {raw}")
        return rp

    @classmethod
    def default(cls, home, network=False, *, read_only=False, extra_write=()):
        """The working directory (unless it is the home or root directory), the tools directory, --add-dir, and WAZA_SANDBOX_WRITE."""
        home_p = Path(home)
        home_real = _real(home_p) if not home_p.is_symlink() else None
        if read_only:
            kept_extra = []
            for d in extra_write or ():
                try:
                    kept_extra.append(cls.validate_extra_dir(d))
                except ValueError:
                    pass
            return cls([], network, read_only=True, extra_dirs=kept_extra, home_dir=home_real)
        extra_resolved = [cls.validate_extra_dir(d) for d in (extra_write or ())]
        user_home = _real(Path.home())
        cwd, write = _real(Path.cwd()), []
        if cwd not in (user_home, Path("/")):
            write.append(cwd)
        tools_p = home_p / "tools"
        # Refuse symlinked .waza or .waza/tools (an untrusted repo committing `.waza/tools -> ../../..` must never
        # gain write access to ~ or arbitrary host directories).
        if home_real is not None and not tools_p.is_symlink():
            tools_real = _real(tools_p)
            if tools_real.is_relative_to(home_real) and tools_real not in (user_home, Path("/")):
                write.append(tools_real)
        for d in extra_resolved:
            if d not in write:
                write.append(d)
        for raw_env in os.environ.get("WAZA_SANDBOX_WRITE", "").split(os.pathsep):
            if raw_env:
                rp = _real(raw_env)
                if rp not in write:
                    write.append(rp)
        return cls(write, network, read_only=False, extra_dirs=extra_resolved, home_dir=home_real)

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
        net = "It can use the network." if self.network else "It has no network access."
        if self.read_only:
            return (
                "Your code runs in a read-only OS sandbox. It can read workspace files (except credential stores such as ~/.ssh) "
                f"and write only in the temporary directory—workspace writes are blocked by the OS. {net} "
                "If a task needs workspace writes, tell the user to run /sandbox on."
            )
        dirs = ", ".join(str(p) for p in self.write) or "no project directories"
        return (
            "Your code runs in a sandbox. It can read files, except credential stores such as ~/.ssh, and write only in "
            f"{dirs} and the temporary directory. {net} If a task needs more, say so: the user can run /sandbox net on "
            "(for network) or /sandbox off (full host access)."
        )

    def label(self):
        if self.is_remote:
            return f"{self.provider} ({self.template})" if self.template else self.provider
        if self.read_only:
            return "sandbox · ro + net" if self.network else "sandbox · ro"
        return "sandbox + net" if self.network else "sandbox"

    def flags(self):
        """CLI flags that give a sub-agent the same policy."""
        if self.is_remote:
            out = ["--sandbox", self.provider]
            if self.template:
                out += ["--sandbox-template", self.template]
            return out
        out = ["--sandbox", "read-only"] if self.read_only else []
        if self.network:
            out.append("--net")
        if not self.read_only:
            for d in self.extra_dirs:
                out += ["--add-dir", str(d)]
        return out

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
        """The worker's environment: waza's own, minus anything that looks like a credential or a host socket."""
        env = {k: v for k, v in os.environ.items() if not SECRET.search(k) and k not in SOCKET_ENV}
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

        # In read-only mode, allow writes ONLY inside the worker's own private temp directory (_real(tmp)),
        # omitting /private/tmp completely so neither /tmp-resident workspaces, external --home /tmp/... tools,
        # nor unanchored /private/tmp ancestor renames can ever mutate files outside private tmp.
        writable = [_real(tmp)] if self.read_only else [*self.write, _real(tmp), Path("/private/tmp")]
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
        anchored_dirs: list[Path] = []
        seen_anchor: set[Path] = set()
        waza_ro_dirs: list[Path] = []
        waza_tools_rw: list[Path] = []
        for rp in self.write:
            for p in (rp / ".git", rp / ".waza"):
                if p not in seen_anchor:
                    seen_anchor.add(p)
                    anchored_dirs.append(p)
            waza_d = rp / ".waza"
            if not waza_d.is_symlink():
                waza_ro_dirs.append(waza_d)
                tools_d = waza_d / "tools"
                if not tools_d.is_symlink() and (tools_d.is_dir() or any(w == tools_d for w in self.write)):
                    waza_tools_rw.append(tools_d)
                    if tools_d not in seen_anchor:
                        seen_anchor.add(tools_d)
                        anchored_dirs.append(tools_d)
            # Anchor existing submodule (including slash-named) and worktree admin gitdirs + intermediate parents.
            git_d = rp / ".git"
            if git_d.is_dir() and not git_d.is_symlink():
                for sub in ("modules", "worktrees"):
                    base = git_d / sub
                    if base.is_dir() and not base.is_symlink():
                        for g in _admin_git_dirs(base):
                            cur = g
                            while cur != base and cur.is_relative_to(base):
                                if cur not in seen_anchor:
                                    seen_anchor.add(cur)
                                    anchored_dirs.append(cur)
                                cur = cur.parent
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
            f"(deny file-read* {paths('subpath', (creds := credential_paths()))})",
            "(allow file-write* "
            '(literal "/dev/null") (literal "/dev/zero") (literal "/dev/dtracehelper") '
            '(literal "/dev/tty") (regex #"^/dev/fd/") ' + paths("subpath", writable) + ")",
            # The user's other terminals: reading one takes their keystrokes, writing one types into it.
            '(deny file-read* file-write* (regex #"^/dev/(ttys|ttyp|pty)[0-9a-z]+$"))',
        ]
        if protected:
            rules.append(f"(deny file-write* {paths('subpath', protected)})")
        if waza_ro_dirs:
            # Mirror bwrap_args: deny writes anywhere under <rp>/.waza/ (covering memory.lock and future state files),
            # then selectively re-allow <rp>/.waza/tools so make_tool() still works inside the sandbox.
            rules.append(f"(deny file-write* {paths('subpath', waza_ro_dirs)})")
            if waza_tools_rw:
                rules.append(f"(allow file-write* {paths('subpath', waza_tools_rw)})")
        if git_files:
            rules.append(f"(deny file-write* {paths('literal', git_files)})")
        if anchored_dirs:
            # Block renaming or replacing `.git` / `.waza` / submodule gitdirs to bypass protected subpath rules.
            rules.append(f"(deny file-write-unlink file-write-create {paths('literal', anchored_dirs)})")
        # Never allow creating commondir/config.worktree even in /tmp (prevents cross-dir staging + rename into cwd).
        rules.append('(deny file-write* (regex #"/\\.git/(commondir|config\\.worktree)$"))')
        if self.write:  # not the temporary directories, where nobody runs git later
            roots = paths("subpath", self.write)
            rules.append(f'(deny file-write* (require-all (require-any {roots}) (regex #"{GIT_CONTROL}")))')
            rules.append(f'(deny file-write-create file-write-unlink (require-all (require-any {roots}) (regex #"{GIT_ADMIN_DIRS}")))')
        # Nor written, renamed or replaced, even when the working directory holds one (waza run in ~/.config).
        rules.append(f"(deny file-write* {paths('subpath', creds)})")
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
        if self.read_only:
            ro_tmp_binds: list[Path] = []
            cwd_real = _real(Path.cwd())
            if cwd_real != Path("/tmp") and cwd_real.is_relative_to(Path("/tmp")) and cwd_real.is_dir():
                ro_tmp_binds.append(cwd_real)
            if (
                self.home_dir is not None
                and self.home_dir != Path("/tmp")
                and self.home_dir.is_relative_to(Path("/tmp"))
                and self.home_dir.is_dir()
                and not any(self.home_dir == p or self.home_dir.is_relative_to(p) for p in ro_tmp_binds)
            ):
                ro_tmp_binds.append(self.home_dir)
            for p in ro_tmp_binds:
                args += ["--ro-bind", str(p), str(p)]
        if not self.network:
            args.append("--unshare-net")
        for rp in self.write:
            args += ["--bind", str(rp), str(rp)]
        for rp in self.write:
            waza_dir = rp / ".waza"
            if waza_dir.is_dir() and not waza_dir.is_symlink():
                # Mount .waza/ read-only AFTER all writable binds so a parent in WAZA_SANDBOX_WRITE can't overmount it,
                # then selectively re-bind .waza/tools writable when present.
                args += ["--ro-bind", str(waza_dir), str(waza_dir)]
                tools_dir = waza_dir / "tools"
                if tools_dir.is_dir() and not tools_dir.is_symlink():
                    args += ["--bind", str(tools_dir), str(tools_dir)]
            admin = _prepare_git_dirs(rp)
            for name in PROTECTED:
                if (rp / name).exists() and not (rp / name).is_symlink():
                    args += ["--ro-bind", str(rp / name), str(rp / name)]
            git_p = rp / ".git"
            if git_p.is_file() and not git_p.is_symlink():
                args += ["--ro-bind", str(git_p), str(git_p)]
                for target_sub in _git_protected_subpaths(rp):
                    if target_sub.exists() and not target_sub.is_symlink():
                        args += ["--ro-bind", str(target_sub), str(target_sub)]
            for g in admin:
                args += ["--bind", str(g), str(g)]  # a mount point can't be renamed or replaced with a link
                for name in ("hooks", "config", "config.worktree", "commondir", "gitdir"):
                    if (g / name).exists() and not (g / name).is_symlink():
                        args += ["--ro-bind", str(g / name), str(g / name)]
        # bubblewrap's read-only bind doesn't stop connect(), and --unshare-net doesn't cover sockets in files.
        masked: list[Path] = []
        for d in ("/run/user", os.environ.get("XDG_RUNTIME_DIR") or ""):
            rd = _real(d) if d else None
            if rd is None or not rd.is_dir() or any(rp.is_relative_to(rd) for rp in self.write):
                continue  # a tmpfs there would hide a writable directory
            if not any(rd.is_relative_to(m) for m in masked):
                masked.append(rd)
                args += ["--tmpfs", str(rd)]
        docker_host = os.environ.get("DOCKER_HOST") or ""
        sockets = [*HOST_SOCKETS, docker_host[len("unix://") :]] if docker_host.startswith("unix://") else list(HOST_SOCKETS)
        for s in dict.fromkeys(_real(s) for s in sockets):
            try:
                is_sock = stat.S_ISSOCK(os.stat(s).st_mode)
            except OSError:
                continue
            if is_sock and not any(s.is_relative_to(m) for m in masked):
                args += ["--ro-bind", "/dev/null", str(s)]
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
