#!/usr/bin/env python3
"""Generate a self-contained Homebrew Formula/waza.rb using SHA-256 verified PyPI wheels."""

import importlib.metadata
import json
import re
import sys
import urllib.request
from pathlib import Path

SKIP = {"waza", "pip", "setuptools", "wheel"}
TARGET_PY_MINOR = 12
TARGET_ENVS = (
    {"python_version": "3.12", "python_full_version": "3.12.0", "sys_platform": "darwin", "os_name": "posix", "platform_system": "Darwin"},
    {"python_version": "3.12", "python_full_version": "3.12.0", "sys_platform": "linux", "os_name": "posix", "platform_system": "Linux"},
)

PLATFORM_MATCHERS = {
    "macos_arm64": lambda fn: "cp312" in fn and "macosx" in fn and ("arm64" in fn or "universal2" in fn),
    "macos_x86_64": lambda fn: "cp312" in fn and "macosx" in fn and ("x86_64" in fn or "universal2" in fn),
    "linux_arm64": lambda fn: "cp312" in fn and "manylinux" in fn and "aarch64" in fn,
    "linux_x86_64": lambda fn: "cp312" in fn and "manylinux" in fn and "x86_64" in fn,
}


def _abi3_compatible(filename):
    """Return True if an abi3 wheel tag supports Python 3.12 (cp3X with X <= 12, or py3)."""
    if "-abi3-" not in filename:
        return False
    m = re.search(r"-(cp3(\d+)|py3)-abi3-", filename)
    if not m:
        return False
    if m.group(1) == "py3":
        return True
    return int(m.group(2)) <= TARGET_PY_MINOR


def _marker_applies(req):
    if ";" not in req:
        return True
    marker_str = req.split(";", 1)[1].strip()
    if "extra" in marker_str:
        return False
    try:
        from packaging.markers import Marker

        m = Marker(marker_str)
        return any(m.evaluate(env) for env in TARGET_ENVS)
    except ImportError:
        low = marker_str.lower()
        if re.search(r"(?:sys_platform|os_name|platform_system)\s*==\s*['\"](?:win32|nt|cygwin|emscripten|windows)['\"]", low):
            return False
        if re.search(r"python_(?:full_)?version\s*<\s*['\"]3\.(?:[0-9]|1[0-2])(?:\.\d+)?['\"]", low):
            return False
        return True


def _pypi_info(name, version=None):
    url = f"https://pypi.org/pypi/{name}/{version}/json" if version else f"https://pypi.org/pypi/{name}/json"
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.loads(r.read())


def _pick_wheels(name, version=None):
    """Return ('pure', (url, sha)) or ('platform', {plat: (url, sha)}) from PyPI JSON."""
    data = _pypi_info(name, version)
    urls = data["urls"]
    for item in urls:
        if item.get("packagetype") == "bdist_wheel" and item["filename"].endswith(("py3-none-any.whl", "py2.py3-none-any.whl")):
            return "pure", (item["url"], item["digests"]["sha256"])
    plat_map = {}
    for plat, match in PLATFORM_MATCHERS.items():
        cand = next((u for u in urls if u.get("packagetype") == "bdist_wheel" and match(u["filename"])), None)
        if cand is None:
            os_tok = "macosx" if plat.startswith("macos") else "manylinux"
            arch_tok = "arm64" if plat == "macos_arm64" else ("aarch64" if plat == "linux_arm64" else "x86_64")
            cand = next(
                (
                    u
                    for u in urls
                    if u.get("packagetype") == "bdist_wheel"
                    and _abi3_compatible(u["filename"])
                    and os_tok in u["filename"]
                    and (arch_tok in u["filename"] or (os_tok == "macosx" and "universal2" in u["filename"]))
                ),
                None,
            )
        if cand is not None:
            plat_map[plat] = (cand["url"], cand["digests"]["sha256"])
    if plat_map:
        missing = [p for p in PLATFORM_MATCHERS if p not in plat_map]
        if missing:
            raise RuntimeError(f"missing platform wheel(s) for {name}=={version}: {', '.join(missing)}")
        return "platform", plat_map
    raise RuntimeError(f"no suitable wheel found on PyPI for {name}=={version} (sdist fallback not supported by Formula)")


def _installed_deps():
    seen = {}
    queue = ["waza"]
    while queue:
        cur = queue.pop(0)
        try:
            dist = importlib.metadata.distribution(cur)
        except importlib.metadata.PackageNotFoundError:
            if cur == "waza":
                raise RuntimeError("waza must be installed in the active Python environment to resolve formula dependencies") from None
            continue
        for req in dist.requires or ():
            if not _marker_applies(req):
                continue
            pkg = req.split(";")[0].strip()
            for sep in ("[", ">=", "<=", "==", "!=", "~=", ">", "<", " "):
                pkg = pkg.split(sep)[0]
            key = pkg.lower().replace("_", "-")
            if not key or key in SKIP or key in seen:
                continue
            try:
                d = importlib.metadata.distribution(pkg)
            except importlib.metadata.PackageNotFoundError:
                continue
            seen[key] = (d.metadata["Name"], d.version)
            queue.append(pkg)
    return sorted(seen.values(), key=lambda x: x[0].lower())


def generate(version):
    data = _pypi_info("waza", version)
    whl = next(
        u for u in data["urls"] if u.get("packagetype") == "bdist_wheel" and u["filename"].endswith("py3-none-any.whl")
    )
    pure_res = []
    plat_res: dict[str, list[tuple[str, str, str]]] = {k: [] for k in PLATFORM_MATCHERS}
    for name, ver in _installed_deps():
        kind, payload = _pick_wheels(name, ver)
        if kind == "pure":
            pure_res.append((name, payload[0], payload[1]))
        else:
            for plat, (url, sha) in payload.items():
                plat_res[plat].append((name, url, sha))

    lines = [
        "class Waza < Formula",
        "  include Language::Python::Virtualenv",
        "",
        '  desc "Agent that acts in Python, tests its own tools, and runs in an OS sandbox"',
        '  homepage "https://jianbo27.github.io/waza/"',
        f'  url "{whl["url"]}", using: :nounzip',
        f'  sha256 "{whl["digests"]["sha256"]}"',
        '  license "Apache-2.0"',
        "",
        '  depends_on "python@3.12"',
        "",
    ]
    for name, url, sha in pure_res:
        lines += [
            f'  resource "{name}" do',
            f'    url "{url}", using: :nounzip',
            f'    sha256 "{sha}"',
            "  end",
            "",
        ]
    lines += [
        "  on_macos do",
        "    on_arm do",
    ]
    for name, url, sha in plat_res["macos_arm64"]:
        lines += [f'      resource "{name}" do', f'        url "{url}", using: :nounzip', f'        sha256 "{sha}"', "      end", ""]
    lines += ["    end", "", "    on_intel do"]
    for name, url, sha in plat_res["macos_x86_64"]:
        lines += [f'      resource "{name}" do', f'        url "{url}", using: :nounzip', f'        sha256 "{sha}"', "      end", ""]
    lines += ["    end", "  end", "", "  on_linux do", "    on_arm do"]
    for name, url, sha in plat_res["linux_arm64"]:
        lines += [f'      resource "{name}" do', f'        url "{url}", using: :nounzip', f'        sha256 "{sha}"', "      end", ""]
    lines += ["    end", "", "    on_intel do"]
    for name, url, sha in plat_res["linux_x86_64"]:
        lines += [f'      resource "{name}" do', f'        url "{url}", using: :nounzip', f'        sha256 "{sha}"', "      end", ""]
    lines += [
        "    end",
        "  end",
        "",
        "  def install",
        '    python = Formula["python@3.12"].opt_bin/"python3.12"',
        "    virtualenv_create(libexec, python)",
        "    resources.each { |r| r.stage(buildpath) }",
        '    system python, "-m", "pip", "--python=#{libexec}/bin/python", "install",',
        '           "--no-deps", "--no-index", "--find-links=#{buildpath}", *Dir[buildpath/"*.whl"]',
        '    bin.install_symlink libexec/"bin/waza"',
        "  end",
        "",
        "  test do",
        '    assert_match version.to_s, shell_output("#{bin}/waza --version")',
        "  end",
        "end",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    if sys.version_info[:2] != (3, TARGET_PY_MINOR):
        print(
            f"generate_brew_formula.py must run under Python 3.{TARGET_PY_MINOR} "
            f"(got {sys.version_info.major}.{sys.version_info.minor})",
            file=sys.stderr,
        )
        sys.exit(2)
    if len(sys.argv) < 2:
        print("usage: generate_brew_formula.py <version> [output.rb]", file=sys.stderr)
        sys.exit(2)
    text = generate(sys.argv[1])
    if len(sys.argv) > 2:
        out = Path(sys.argv[2])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    else:
        print(text)
