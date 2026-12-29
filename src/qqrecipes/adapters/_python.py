"""Shared by the Python kinds (python-service, pytest): one virtualenv per repo checkout, made
from the pinned CPython, under `.qq/venv` so it is never an input."""
from __future__ import annotations

import os
from pathlib import Path

from qqrecipes.adapters import _vendor_python
from qqrecipes.contract import Action, Adapter, ContractError, Context, Target

TOOLCHAIN = "python"
INTERPRETER = "{toolchain:python}python3"
VENV_PYTHON = "{repo}/.qq/venv/bin/python"
# A mirror bundle unpacked here makes fetch install from it alone (V1-SYN-01).
VENDOR_ENV = "QQ_VENDOR_DIR"


def pinned_version(ctx: Context) -> str | None:
    """`3.14.8` from the manifest's `[toolchains.python] version`; `3.14` if only that much is a
    plain number (`3.14`, `3.14.8rc1`), so the check never silently turns off."""
    parts = str(ctx.toolchains.get(TOOLCHAIN, {}).get("version", "")).split(".")
    numeric = []
    for p in parts[:3]:
        if not p.isdigit():
            break
        numeric.append(p)
    return ".".join(numeric) if len(numeric) >= 2 else None


# Reuse .qq/venv only if this very interpreter made it; otherwise rebuild it from scratch, so a
# changed pin or toolchain root never leaves the venv on another Python.
MAKE_VENV = """\
import os, sys, venv
path = sys.argv[1]
cfg = os.path.join(path, "pyvenv.cfg")
want = "executable = " + os.path.realpath(sys.executable)
try:
    with open(cfg, encoding="utf-8") as f:
        same = any(line.strip() == want for line in f)
except OSError:
    same = False
if same and os.path.exists(os.path.join(path, "bin", "python")):
    print("qq: reusing", path)
else:
    venv.EnvBuilder(with_pip=True, clear=True).create(path)
    print("qq: created", path, "from", sys.executable)
"""


def version_check(version: str) -> str:
    """Exit non-zero unless this interpreter is the pinned version, to as many places as pinned."""
    n = len(version.split("."))
    return (f"import sys; v='.'.join(map(str, sys.version_info[:{n}])); "
            f"sys.exit(0 if v == '{version}' else 'pinned CPython {version}, found ' + v + ' at ' + sys.executable)")


def venv_actions(adapter: Adapter, target: Target, ctx: Context, capability: str = "fetch") -> list[Action]:
    """Check the interpreter is the pinned version, create (or reuse) the venv, check it too."""
    actions = []
    version = pinned_version(ctx)
    if version:
        # TODO(expert): also check the toolchain digest once CI runs quirq-ai/toolchains' CPython
        # (V0-TCH-01) instead of actions/setup-python at the same version.
        actions.append(adapter.action(target, ctx, capability, "toolchain-check",
                                      [INTERPRETER, "-c", version_check(version)]))
    actions.append(adapter.action(target, ctx, capability, "venv",
                                  [INTERPRETER, "-c", MAKE_VENV, "{repo}/.qq/venv"], cacheable=False))
    if version:
        actions.append(adapter.action(target, ctx, capability, "venv-check",
                                      [VENV_PYTHON, "-c", version_check(version)], cacheable=False))
    return actions


def requirements_file(adapter: Adapter, target: Target, ctx: Context, default: str) -> str:
    requirements = str(target.params.get("requirements", default))
    if not (Path(ctx.repo) / requirements).is_file():
        raise ContractError(
            f"target {target.name!r} ({adapter.kind}): requirements file {requirements!r} not found;"
            f" add it or set params.requirements")
    return requirements


def install(adapter: Adapter, target: Target, ctx: Context, default: str) -> list[Action]:
    """pip-install the target's requirements file into the venv. It must exist.

    With QQ_VENDOR_DIR set (a mirror bundle unpacked there), pip installs only from that bundle's
    `<target>/dists`: no index (`--no-index`), no cache, no PIP_* settings or config files
    (`--isolated`, and PIP_CONFIG_FILE/PIP_FIND_LINKS set for the backend-installing pip it starts),
    and a check first, with pip's own requirements parser, that neither the requirements nor the
    bundle's packages name another download source (a link that is not git or a local file)."""
    requirements = requirements_file(adapter, target, ctx, default)
    vendor = os.environ.get(VENDOR_ENV)
    if not vendor:
        return [adapter.action(target, ctx, "fetch", "install",
                               [VENV_PYTHON, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                                "-r", requirements], cacheable=False)]
    dists = Path(vendor).resolve() / target.name / "dists"
    check = adapter.action(target, ctx, "fetch", "offline-check",
                           [VENV_PYTHON, "-c", _vendor_python.OFFLINE_CHECK, requirements, str(dists)],
                           cacheable=False)
    return [check, adapter.action(target, ctx, "fetch", "install",
                                  [VENV_PYTHON, "-m", "pip", "--isolated", "install", "--quiet",
                                   "--disable-pip-version-check", "--no-cache-dir", "--no-index",
                                   "--find-links", str(dists), "-r", requirements],
                                  # --isolated does not reach the pip that installs build backends: these do.
                                  env={"PIP_CONFIG_FILE": os.devnull, "PIP_FIND_LINKS": ""},
                                  cacheable=False)]


def vendor(adapter: Adapter, target: Target, ctx: Context, default: str) -> list[Action]:
    """Download every distribution the requirements need, for this interpreter and platform, into
    {out}/vendor/<target>/dists, then the build backends of any source distribution among them
    (an offline install builds those), and write the licence report beside it (qq-vendor/1)."""
    requirements = requirements_file(adapter, target, ctx, default)
    base = f"{{out}}/vendor/{target.name}"
    clean = adapter.action(target, ctx, "vendor", "clean",
                           [VENV_PYTHON, "-c", _vendor_python.CLEAN, f"{base}/dists", f"{base}/licenses"],
                           cacheable=False)
    download = adapter.action(target, ctx, "vendor", "download",
                              [VENV_PYTHON, "-m", "pip", "download", "--quiet", "--disable-pip-version-check",
                               "--dest", f"{base}/dists", "-r", requirements], cacheable=False)
    scan = adapter.action(target, ctx, "vendor", "build-requires",
                          [VENV_PYTHON, "-c", _vendor_python.BUILD_REQUIRES, f"{base}/dists",
                           f"{base}/build-requires.txt"], cacheable=False)
    build_deps = adapter.action(target, ctx, "vendor", "download-build",
                                [VENV_PYTHON, "-m", "pip", "download", "--quiet", "--disable-pip-version-check",
                                 "--dest", f"{base}/dists", "-r", f"{base}/build-requires.txt"], cacheable=False)
    report = adapter.action(target, ctx, "vendor", "licenses",
                            [VENV_PYTHON, "-c", _vendor_python.SCRIPT, f"{base}/dists",
                             f"{base}/vendor.json", f"{base}/licenses"],
                            cacheable=False, outputs=(f"{base}/vendor.json",))
    return [*venv_actions(adapter, target, ctx, "vendor"), clean, download, scan, build_deps, report]
