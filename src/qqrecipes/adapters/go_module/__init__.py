"""go-module: one Go module (a directory with go.mod), on the pinned Go toolchain (V1 item 34).

    fetch   check the Go on PATH is the pinned version, then `go mod download`
    build   `go build -o /dev/null` the packages: it compiles every package, library or command,
            and writes nothing (without -o, a module with one command leaves its binary in the repo;
            an -o directory fails a module with no command). There is no `package` capability yet.
    test    `go vet` the packages, then `go test -json` through `qq_gotest.go`, which prints the
            output and writes JUnit XML (one case per test, one per package that fails to build)

Every command runs with GOTOOLCHAIN=local, so Go never downloads another toolchain because a
go.mod asks for one, and GOFLAGS=-mod=readonly, so a build never rewrites go.mod or go.sum. Only
fetch reaches the network: build and test run with GOPROXY=off, from the module cache fetch filled.
A module that requires others must commit its go.sum (`go mod download` would write one).
The manifest pins an exact Go version (`1.27.5`), which fetch checks.

params (all optional):
    dir       the module directory, relative to the repo root (default "."); a repo with several
              modules (lan: cli/ and server/) declares one target per module
    packages  the package patterns, a list (default ["./..."])
    vet       run `go vet` before the tests (default true)
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from qqrecipes.contract import Adapter, ContractError

TOOLCHAIN = "go"
GO = "{toolchain:go}go"
KNOWN = {"dir", "packages", "vet"}
ENV = {"GOTOOLCHAIN": "local", "GOFLAGS": "-mod=readonly"}
OFFLINE = {**ENV, "GOPROXY": "off"}  # build and test: nothing from the network
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
REQUIRE = re.compile(r"^\s*require\b", re.M)


def pinned_version(ctx, target) -> str:
    """The exact `1.27.5` from the manifest's `[toolchains.go] version`; anything else is refused."""
    version = str(ctx.toolchains.get(TOOLCHAIN, {}).get("version", ""))
    if not VERSION.fullmatch(version):
        raise ContractError(f"target {target.name!r} (go-module): [toolchains.go] version {version!r} must be"
                            " an exact Go version such as 1.27.5")
    return version


class GoModule(Adapter):
    kind = "go-module"
    toolchain = TOOLCHAIN

    def _settings(self, target, ctx) -> dict:
        unknown = set(target.params) - KNOWN
        if unknown:
            raise ContractError(f"target {target.name!r} (go-module): unknown params {sorted(unknown)};"
                                f" known: {', '.join(sorted(KNOWN))}")
        value = target.params.get("dir", ".")
        if not isinstance(value, str) or not value:
            raise ContractError(f"target {target.name!r} (go-module): params.dir must be a non-empty path")
        p = PurePosixPath(value)
        if p.is_absolute() or ".." in p.parts or "\\" in value:
            raise ContractError(f"target {target.name!r} (go-module): params.dir {value!r} must be a path"
                                " inside the repo, with no leading / and no ..")
        if not (Path(ctx.repo) / p / "go.mod").is_file():
            raise ContractError(f"target {target.name!r} (go-module): no go.mod in {p.as_posix()!r};"
                                " set params.dir to the module directory")
        module = Path(ctx.repo) / p
        if REQUIRE.search((module / "go.mod").read_text(errors="replace")) and not (module / "go.sum").is_file():
            raise ContractError(f"target {target.name!r} (go-module): {p.as_posix()}/go.mod requires modules but"
                                " there is no go.sum; commit it (`go mod tidy`), so fetch verifies what it downloads")
        packages = target.params.get("packages", ["./..."])
        if (not isinstance(packages, list) or not packages
                or not all(isinstance(x, str) and x and not x.startswith("-") for x in packages)):
            raise ContractError(f"target {target.name!r} (go-module): params.packages must be a non-empty"
                                " list of package patterns (none starting with -)")
        vet = target.params.get("vet", True)
        if not isinstance(vet, bool):
            raise ContractError(f"target {target.name!r} (go-module): params.vet must be true or false")
        return {"dir": p.as_posix(), "packages": packages, "vet": vet}

    def _action(self, target, ctx, capability, name, argv, s, env=OFFLINE, **kw):
        return self.action(target, ctx, capability, name, argv, env=env, workdir=s["dir"], **kw)

    def fetch(self, target, ctx):
        s = self._settings(target, ctx)
        actions = []
        version = pinned_version(ctx, target)
        actions.append(self._action(target, ctx, "fetch", "toolchain-check",
                                    [GO, "run", "{adapter}/qq_gotest.go", "-version", version], s, env=ENV))
        # Downloads into the module cache: network, and nothing under {out}, so never cached.
        actions.append(self._action(target, ctx, "fetch", "download", [GO, "mod", "download"], s,
                                    env=ENV, cacheable=False))
        return actions

    def build(self, target, ctx):
        s = self._settings(target, ctx)
        # TODO(expert): /dev/null is how Go discards on Linux and macOS; Windows runners need NUL.
        return [self._action(target, ctx, "build", "build", [GO, "build", "-o", "/dev/null", *s["packages"]], s)]

    def test(self, target, ctx):
        s = self._settings(target, ctx)
        actions = []
        if s["vet"]:
            actions.append(self._action(target, ctx, "test", "vet", [GO, "vet", *s["packages"]], s))
        junit = f"{{out}}/junit/{target.name}.go.xml"
        actions.append(self._action(target, ctx, "test", "test",
                                    [GO, "run", "{adapter}/qq_gotest.go", junit, *s["packages"]], s,
                                    junit=junit))
        return actions


ADAPTER = GoModule()
