"""container-image: a container image built from a Dockerfile, pinned by digest (V1-REC-01).

    build    build the image for every platform in params.platforms and export it as an OCI
             tarball, {out}/image/<target>.oci.tar, with its index digest in <target>.digest.
             Nothing is pushed
    package  build the same and push it to params.image by digest only, with no tag (release moves
             channel tags such as :canary); the pushed reference, IMAGE@sha256:..., is written to
             {out}/image/<target>.ref. The registry login is the caller's (CI's) job
    deploy   build for this machine, run the container with its port published on 127.0.0.1, wait
             for params.ready_path and probe params.probes; the container is removed on teardown

All three run `qq_container.sh` with docker and buildx from the machine (kinds.toml names no
toolchain for this kind), so no action is cached: buildx keeps its own layer cache.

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

HELPER = "{adapter}/qq_container.sh"
KNOWN = {"dockerfile", "context", "platforms", "image", "container_port", "ready_path", "probes"}
PLATFORM = re.compile(r"^[a-z0-9]+/[a-z0-9_]+(/[a-z0-9]+)?$")
# A registry repository with no tag or digest: host[:port]/path, lower case.
IMAGE = re.compile(r"^[a-z0-9.-]+(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)+$")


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
                or not all(isinstance(p, str) and PLATFORM.match(p) for p in platforms)):
            fail("params.platforms must be a non-empty list such as [\"linux/amd64\", \"linux/arm64\"]")
        image = target.params.get("image")
        if image is not None and not (isinstance(image, str) and IMAGE.match(image)):
            fail(f"params.image {image!r} must be a registry repository such as ghcr.io/quirq-ai/name,"
                 " with no tag or digest")
        port = target.params.get("container_port", 8080)
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            fail("params.container_port must be a port number")
        return {"dockerfile": dockerfile, "context": context, "platforms": ",".join(platforms),
                "image": image, "port": port}

    def build(self, target, ctx):
        s = self._settings(target, ctx)
        return [self.action(target, ctx, "build", "image",
                            ["bash", HELPER, "build", "{out}/image", target.name, s["dockerfile"],
                             s["context"], s["platforms"]], cacheable=False)]

    def package(self, target, ctx):
        s = self._settings(target, ctx)
        if not s["image"]:
            raise ContractError(f"target {target.name!r} (container-image): package needs params.image,"
                                " the registry repository to push to")
        return [self.action(target, ctx, "package", "push",
                            ["bash", HELPER, "package", "{out}/image", target.name, s["dockerfile"],
                             s["context"], s["platforms"], s["image"]], cacheable=False)]

    def deploy(self, target, ctx):
        s = self._settings(target, ctx)
        ready = str(target.params.get("ready_path", "/"))
        probes = target.params.get("probes", [ready])
        if not isinstance(probes, list) or not all(isinstance(p, str) for p in probes):
            raise ContractError(f"target {target.name!r} (container-image): params.probes must be a list of paths")
        argv = ["bash", HELPER, "serve", target.name, s["dockerfile"], s["context"], "{port}", str(s["port"])]
        return [self.action(target, ctx, "deploy", "serve", argv, cacheable=False,
                            service=Service(ready_path=ready, probes=tuple(probes)))]


ADAPTER = ContainerImage()
