"""static-docs: a docs-only repo, a static site or a folder of Markdown (V1-REC-02).

`build` builds the site when the repo has a builder, then checks every link inside it (offline: a
link to another host is not followed). `deploy` serves the built site and probes it. There
is no `package` capability: what a docs repo ships is its built site, and no `test`: the link check
is the build's own check, so a broken link fails the build.

Builders (params.builder):
    npm    a package.json with a `build` script and a package-lock.json: `npm ci` without install
           scripts, then `npm run build`; the default when the directory has a package.json
    none   the files are the site as they are (HTML, or Markdown read on GitHub); the default
           otherwise

The link check and the server run on the pinned Node toolchain, which every builder above uses.

params (all optional):
    dir           the site's project directory, relative to the repo root (default ".")
    builder       "npm" or "none" (default: as above)
    site          the built site, relative to dir (default "dist" for npm, "." for none)
    base          the path the site is served under (default "/"); root links outside it are broken
    ready_path    the HTTP path that answers once the site is served (default: base)
    probes        paths a deploy probes (default: [ready_path])
"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

from qqrecipes.contract import Adapter, ContractError, Service

NODE_TOOLCHAIN = "node"
NODE = "{toolchain:node}node"
NPM = "{toolchain:node}npm"
BUILDERS = ("npm", "none")
KNOWN = {"dir", "builder", "site", "base", "ready_path", "probes"}


def _relative(target, key: str, value) -> str:
    """A path param, relative and inside the repo (no leading /, no ..)."""
    if not isinstance(value, str) or not value:
        raise ContractError(f"target {target.name!r} (static-docs): params.{key} must be a non-empty path")
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or "\\" in value:
        raise ContractError(f"target {target.name!r} (static-docs): params.{key} {value!r} must be a path"
                            " inside the repo, with no leading / and no ..")
    return p.as_posix()


class StaticDocs(Adapter):
    kind = "static-docs"
    toolchain = None  # kinds.toml names none: a docs repo has no language; its builder runs on node

    def _settings(self, target, ctx) -> dict:
        unknown = set(target.params) - KNOWN
        if unknown:
            raise ContractError(f"target {target.name!r} (static-docs): unknown params {sorted(unknown)};"
                                f" known: {', '.join(sorted(KNOWN))}")
        app = _relative(target, "dir", target.params.get("dir", "."))
        root = Path(ctx.repo) / app
        if not root.is_dir():
            raise ContractError(f"target {target.name!r} (static-docs): no directory {app!r} in the repo")
        builder = target.params.get("builder", "npm" if (root / "package.json").is_file() else "none")
        if builder not in BUILDERS:
            raise ContractError(f"target {target.name!r} (static-docs): params.builder is {builder!r};"
                                f" one of {', '.join(BUILDERS)}")
        site = _relative(target, "site", target.params.get("site", "dist" if builder == "npm" else "."))
        base = target.params.get("base", "/")
        if not isinstance(base, str) or not base.startswith("/") or base.startswith("//") \
                or any(ch.isspace() or ch == "\\" for ch in base):
            raise ContractError(f"target {target.name!r} (static-docs): params.base must be a path"
                                " starting with a single /")
        base = "/" + base.strip("/") + "/" if base.strip("/") else "/"
        return {"dir": app, "root": root, "builder": builder, "site": site, "base": base}

    def _npm(self, target, root: Path, app: str) -> None:
        try:
            package = json.loads((root / "package.json").read_text(encoding="utf-8"))
        except OSError:
            raise ContractError(f"target {target.name!r} (static-docs): builder npm needs a package.json"
                                f" in {app!r}") from None
        except json.JSONDecodeError as e:
            raise ContractError(f"target {target.name!r} (static-docs): package.json is not JSON: {e}") from None
        if "build" not in (package.get("scripts") or {}):
            raise ContractError(f"target {target.name!r} (static-docs): package.json has no `build` script")
        if not (root / "package-lock.json").is_file():
            raise ContractError(f"target {target.name!r} (static-docs): no package-lock.json in {app!r};"
                                " commit one so installs are pinned")

    def build(self, target, ctx):
        s = self._settings(target, ctx)
        node = (NODE_TOOLCHAIN,)
        actions = []
        if s["builder"] == "npm":
            self._npm(target, s["root"], s["dir"])
            # No install scripts run, from the repo or a dependency, as kinds.toml's npm-app does.
            actions.append(self.action(target, ctx, "build", "install",
                                       [NPM, "ci", "--no-audit", "--no-fund", "--ignore-scripts"],
                                       workdir=s["dir"], env={"CI": "1"}, toolchains=node, cacheable=False))
            actions.append(self.action(target, ctx, "build", "build", [NPM, "run", "build"], workdir=s["dir"],
                                       env={"CI": "1", "ASTRO_TELEMETRY_DISABLED": "1"}, toolchains=node,
                                       outputs=(s["site"],)))
        junit = f"{{out}}/junit/{target.name}.links.xml"
        # A built site's .md files are data it serves; a plain folder's are its pages, beside any HTML.
        pages = "html" if s["builder"] == "npm" else "all"
        actions.append(self.action(target, ctx, "build", "links",
                                   [NODE, "{adapter}/qq_linkcheck.mjs", s["site"], junit, s["base"], pages],
                                   workdir=s["dir"], toolchains=node, junit=junit,
                                   # After a build its input is the build's output, which the
                                   # input root does not cover; a plain site is its own input.
                                   cacheable=target.cacheable and s["builder"] == "none" and bool(target.srcs)))
        return actions

    def _service(self, target, ctx, capability):
        s = self._settings(target, ctx)
        ready = str(target.params.get("ready_path", s["base"]))
        probes = target.params.get("probes", [ready])
        if not isinstance(probes, list) or not all(isinstance(p, str) for p in probes):
            raise ContractError(f"target {target.name!r} (static-docs): params.probes must be a list of paths")
        argv = [NODE, "{adapter}/qq_serve.mjs", s["site"], "{port}", s["base"]]
        return [self.action(target, ctx, capability, "serve", argv, workdir=s["dir"],
                            toolchains=(NODE_TOOLCHAIN,), cacheable=False,
                            service=Service(ready_path=ready, probes=tuple(probes)))]

    def deploy(self, target, ctx):
        return self._service(target, ctx, "deploy")


ADAPTER = StaticDocs()
