"""container-image: a container image built from a Dockerfile, pinned by digest (V1-REC-01).

    build    build the image for every platform in params.platforms and export it as an OCI
             tarball, {out}/image/<target>.oci.tar, with its index digest in <target>.digest (the
             action's declared output). Nothing is pushed
    package  push the image build recorded to params.image by digest only, with no tag (release
             moves channel tags such as :canary), and write IMAGE@sha256:... to
             {out}/image/<target>.ref. It refuses to push anything but the recorded digest. The
             registry login is the caller's (CI's) job
    deploy   load the recorded image's manifest for this machine into docker (checked against the
             built tarball), then run it with its port published on 127.0.0.1 only, wait for
             params.ready_path and probe params.probes; the container and the local image are
             removed on teardown

All of them run `qq_container.py` with docker and buildx from the machine (kinds.toml names no
toolchain for this kind), so no action is cached: buildx keeps its own layer cache, on a builder
named qq-recipes that stays after a run (`docker buildx rm qq-recipes` removes it). The build
context never includes `.qq` or the output folder. Digests are reproducible only when the
Dockerfile's own steps are: timestamps come from SOURCE_DATE_EPOCH, but a step that installs
moving packages gives a new digest each time.

params:
    dockerfile      the Dockerfile, relative to the repo root (default "Dockerfile")
    context         the build context directory (default ".")
    platforms       a list of platforms (default ["linux/amd64"]); several make a multi-arch image
    image           the registry repository `package` pushes to, such as "ghcr.io/quirq-ai/xo-space"
                    (required by package only)
    container_port  the port the image listens on, given to it as $PORT (default 8080)
    ready_path      the HTTP path that answers once it is up (default "/")
    probes          paths a deploy probes (default: [ready_path])
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from qqrecipes.contract import Adapter, ContractError, Service

HELPER = "{adapter}/qq_container.py"
KNOWN = {"dockerfile", "context", "platforms", "image", "container_port", "ready_path", "probes"}
PLATFORM = re.compile(r"^[a-z0-9]+/[a-z0-9_]+(/[a-z0-9]+)?$")
# A registry repository with no tag or digest: host[:port]/path, lower case. The host must look
# like one (a dot, a port or localhost), so a bare name never means Docker Hub by accident.
IMAGE = re.compile(r"(?:[a-z0-9-]+(?:\.[a-z0-9-]+)+|localhost)(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+")


def _relative(target, key: str, value) -> str:
    if not isinstance(value, str) or not value:
        raise ContractError(f"target {target.name!r} (container-image): params.{key} must be a non-empty path")
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or "\\" in value:
        raise ContractError(f"target {target.name!r} (container-image): params.{key} {value!r} must be a"
                            " path inside the repo, with no leading / and no ..")
    return p.as_posix()


class ContainerImage(Adapter):
    kind = "container-image"
    toolchain = None  # kinds.toml names none: docker and buildx come from the machine

    def _settings(self, target, ctx) -> dict:
        def fail(msg):
            raise ContractError(f"target {target.name!r} (container-image): {msg}")

        unknown = set(target.params) - KNOWN
        if unknown:
            fail(f"unknown params {sorted(unknown)}; known: {', '.join(sorted(KNOWN))}")
        dockerfile = _relative(target, "dockerfile", target.params.get("dockerfile", "Dockerfile"))
        context = _relative(target, "context", target.params.get("context", "."))
        if not (Path(ctx.repo) / dockerfile).is_file():
            fail(f"no Dockerfile at {dockerfile!r}; set params.dockerfile")
        if not (Path(ctx.repo) / context).is_dir():
            fail(f"params.context {context!r} is not a directory")
        platforms = target.params.get("platforms", ["linux/amd64"])
        if (not isinstance(platforms, list) or not platforms
                or not all(isinstance(p, str) and PLATFORM.fullmatch(p) for p in platforms)):
            fail("params.platforms must be a non-empty list such as [\"linux/amd64\", \"linux/arm64\"]")
        image = target.params.get("image")
        if image is not None and not (isinstance(image, str) and IMAGE.fullmatch(image)):
            fail(f"params.image {image!r} must be a registry repository such as ghcr.io/quirq-ai/name,"
                 " with no tag or digest")
        port = target.params.get("container_port", 8080)
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            fail("params.container_port must be a port number")
        return {"dockerfile": dockerfile, "context": context, "platforms": ",".join(platforms),
                "image": image, "port": port}

    def _helper(self, target, ctx, capability, name, args, **kw):
        return self.action(target, ctx, capability, name, ["python3", HELPER, *args], cacheable=False, **kw)

    def build(self, target, ctx):
        s = self._settings(target, ctx)
        return [self._helper(target, ctx, "build", "image",
                             ["build", "{out}/image", target.name, s["dockerfile"], s["context"], s["platforms"]],
                             outputs=(f"{{out}}/image/{target.name}.digest",))]

    def package(self, target, ctx):
        s = self._settings(target, ctx)
        if not s["image"]:
            raise ContractError(f"target {target.name!r} (container-image): package needs params.image,"
                                " the registry repository to push to")
        return [self._helper(target, ctx, "package", "push",
                             ["package", "{out}/image", target.name, s["dockerfile"], s["context"],
                              s["platforms"], s["image"]],
                             outputs=(f"{{out}}/image/{target.name}.ref",))]

    def deploy(self, target, ctx):
        s = self._settings(target, ctx)
        ready = str(target.params.get("ready_path", "/"))
        probes = target.params.get("probes", [ready])
        if not isinstance(probes, list) or not all(isinstance(p, str) for p in probes):
            raise ContractError(f"target {target.name!r} (container-image): params.probes must be a list of paths")
        # Loading is its own step, outside the readiness limit; serve only starts the loaded image.
        load = self._helper(target, ctx, "deploy", "load",
                            ["load", "{out}/image", target.name, s["dockerfile"], s["context"]])
        serve = self._helper(target, ctx, "deploy", "serve",
                             ["serve", "{out}/image", target.name, "{port}", str(s["port"])],
                             service=Service(ready_path=ready, probes=tuple(probes)))
        return [load, serve]


ADAPTER = ContainerImage()
