"""qq_container.py: the container-image adapter's helper (recipes). Needs docker with buildx.

    qq_container.py build   OUT TAG DOCKERFILE CONTEXT PLATFORMS
        build the image for every platform (comma-separated), export it as an OCI layout tarball to
        OUT/<TAG>.oci.tar and write its index digest to OUT/<TAG>.digest; pushes nothing
    qq_container.py package OUT TAG DOCKERFILE CONTEXT PLATFORMS IMAGE
        push the image `build` recorded in OUT/<TAG>.digest to IMAGE, by digest only (no tag), and
        write IMAGE@sha256:... to OUT/<TAG>.ref. It rebuilds from the build cache and refuses to
        push, or fails after the push, when the result is not that digest
    qq_container.py load    OUT TAG DOCKERFILE CONTEXT
        put the recorded image's manifest for this machine's platform into the local docker, check
        that its config is the one in OUT/<TAG>.oci.tar, and write the local name to OUT/<TAG>.local
    qq_container.py serve   OUT TAG PORT CONTAINER_PORT
        run the loaded image with CONTAINER_PORT published on 127.0.0.1:PORT; when told to stop,
        remove the container and the local image

Every build runs on a docker-container builder named qq-recipes, created if missing (the docker
driver exports OCI and builds several platforms only with the containerd image store). It stays
after a run, with its layer cache; remove it with `docker buildx rm qq-recipes`.

The build context never includes `.qq` or the output folder, whatever the repo's .dockerignore
says, so results and logs cannot end up inside the image. Timestamps come from SOURCE_DATE_EPOCH
(the context's last commit time, or 0), so the digest depends only on the inputs when the
Dockerfile's own steps are reproducible; steps that fetch moving packages are not.
"""
from __future__ import annotations

import io
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

BUILDER = "qq-recipes"
# The BuildKit image the builder runs, by digest (moby/buildkit v0.35.2).
BUILDKIT = "moby/buildkit:v0.35.2@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c"
LABEL = "dev.quirq.recipes.container-image"


def die(msg: str, code: int = 2):
    print(f"qq: {msg}", file=sys.stderr)
    sys.exit(code)


class Cancelled(SystemExit):
    """TERM or INT: unwind, so a running child is stopped and temporary folders are removed."""


def _cancel(signum, _frame):
    raise Cancelled(128 + signum)


def run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    print("+ " + " ".join(argv), flush=True)
    try:
        child = subprocess.Popen(argv, **kw)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127)  # the tool is not installed
    try:
        return subprocess.CompletedProcess(argv, child.wait())
    except BaseException:
        child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        raise


def need(argv: list[str], what: str):
    if run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        die(what)


def preflight():
    need(["docker", "--version"], "docker is not installed")
    need(["docker", "buildx", "version"], "docker buildx is not installed")
    need(["docker", "info"], "the docker daemon is not running")


def ensure_builder():
    if run(["docker", "buildx", "inspect", BUILDER], stdout=subprocess.DEVNULL,
           stderr=subprocess.DEVNULL).returncode == 0:
        return
    if run(["docker", "buildx", "create", "--name", BUILDER, "--driver", "docker-container",
            "--driver-opt", f"image={BUILDKIT}"]).returncode != 0:
        die(f"could not create the {BUILDER} buildx builder")


def source_date_epoch(context: Path) -> str:
    try:
        p = subprocess.run(["git", "-C", str(context), "log", "-1", "--format=%ct"],
                           capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return "0"  # no git: timestamps are 0
    t = p.stdout.strip()
    return t if p.returncode == 0 and t.isdigit() else "0"


SAFE_RULE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9._-]*(/[A-Za-z0-9_.][A-Za-z0-9._-]*)*")


def out_in_context(out_root: Path, context: Path) -> str | None:
    """The output folder's path inside the build context, or None when it is outside.

    Refused, rather than escaped: the context itself (nothing could be left out), a name an ignore
    rule would read as a pattern (`!`, `#`, `*`, `[`, `\\`, spaces...), and a folder holding files
    git tracks (leaving it out would drop sources from the image)."""
    try:
        rel = out_root.resolve().relative_to(context.resolve()).as_posix()
    except ValueError:
        return None
    if rel == ".":
        die(f"the output folder {out_root} is the build context; use a folder inside it, such as .qq/out")
    if not SAFE_RULE.fullmatch(rel):
        die(f"the output folder {rel!r} has characters an ignore rule would read as a pattern;"
            " use letters, digits, '.', '_', '-' and '/'")
    try:
        tracked = subprocess.run(["git", "-C", str(context), "ls-files", "--", rel],
                                 capture_output=True, text=True, check=False).stdout.strip()
    except FileNotFoundError:
        tracked = ""
    if tracked:
        die(f"the output folder {rel!r} holds files git tracks; leaving it out would drop them from"
            " the image. Use another folder, such as .qq/out")
    return rel


def ignore_file(dockerfile: Path, context: Path, out: Path, workdir: Path) -> Path:
    """A copy of the Dockerfile with a Dockerfile-specific ignore file that also leaves out .qq
    and the output folder. BuildKit reads <Dockerfile>.dockerignore next to the file it builds,
    in place of the context's .dockerignore, so the repo's own rules are kept and ours added."""
    own = dockerfile.with_name(dockerfile.name + ".dockerignore")
    base = own if own.is_file() else context / ".dockerignore"
    rules = base.read_text() if base.is_file() else ""
    extra = [".qq", "**/.qq"]
    rel = out_in_context(out.parent, context)  # OUT is {out}/image: leave out the whole {out}
    if rel is not None:
        extra.append(rel)
    copy = workdir / "Dockerfile"
    copy.write_bytes(dockerfile.read_bytes())
    (workdir / "Dockerfile.dockerignore").write_text(rules.rstrip("\n") + "\n" + "\n".join(extra) + "\n")
    return copy


def buildx(dockerfile: Path, context: Path, out: Path, platforms: str, output: str, meta: Path,
           extra: list[str] = ()) -> str:
    """Run one build on the qq-recipes builder; return the image digest buildx reports."""
    epoch = source_date_epoch(context)
    with tempfile.TemporaryDirectory(prefix="qq-container-") as tmp:
        df = ignore_file(dockerfile, context, out, Path(tmp))
        argv = ["docker", "buildx", "build", "--builder", BUILDER, "--file", str(df),
                "--platform", platforms, "--provenance=false", "--sbom=false",
                "--build-arg", f"SOURCE_DATE_EPOCH={epoch}", "--metadata-file", str(meta),
                "--output", f"{output},rewrite-timestamp=true", *extra, str(context)]
        env = {**os.environ, "SOURCE_DATE_EPOCH": epoch}
        if run(argv, env=env).returncode != 0:
            die("docker buildx build failed", 1)
    try:
        digest = json.loads(meta.read_text())["containerimage.digest"]
    except (OSError, ValueError, KeyError):
        die(f"buildx wrote no image digest to {meta}", 1)
    if not (isinstance(digest, str) and digest.startswith("sha256:") and len(digest) == 71):
        die(f"buildx reported {digest!r}, not a sha256 digest", 1)
    return digest


def recorded(out: Path, tag: str) -> str:
    f = out / f"{tag}.digest"
    if not f.is_file():
        die(f"{f} is missing: run build first")
    return f.read_text().strip()


def oci_blob(tar: tarfile.TarFile, digest: str) -> dict:
    algo, hexd = digest.split(":", 1)
    m = tar.extractfile(f"blobs/{algo}/{hexd}")
    if m is None:
        die(f"the OCI tarball has no blob {digest}", 1)
    return json.loads(m.read())


def platform_config(oci: Path, index_digest: str, platform: str) -> str:
    """The config digest of PLATFORM's manifest in the OCI tarball whose index is INDEX_DIGEST."""
    os_, arch = platform.split("/", 1)
    with tarfile.open(oci) as tar:
        top = json.loads(tar.extractfile("index.json").read())
        digests = [m["digest"] for m in top.get("manifests", [])]
        if index_digest not in digests:
            die(f"{oci} does not hold {index_digest}", 1)
        doc = oci_blob(tar, index_digest)
        if "manifests" in doc:
            for m in doc["manifests"]:
                p = m.get("platform", {})
                if (p.get("os"), p.get("architecture")) == (os_, arch):
                    return oci_blob(tar, m["digest"])["config"]["digest"]
            die(f"the image has no manifest for {platform}; add it to params.platforms to deploy here")
        return doc["config"]["digest"]


def cmd_build(out: Path, tag: str, dockerfile: Path, context: Path, platforms: str):
    out.mkdir(parents=True, exist_ok=True)
    digest = buildx(dockerfile, context, out, platforms, f"type=oci,dest={out / (tag + '.oci.tar')}",
                    out / f"{tag}.build.json")
    (out / f"{tag}.digest").write_text(digest + "\n")
    print(f"qq: built {tag} {digest} for {platforms}")


def cmd_package(out: Path, tag: str, dockerfile: Path, context: Path, platforms: str, image: str):
    want = recorded(out, tag)
    # Rebuild from the cache without pushing first: never push an image other than the recorded one.
    with tempfile.TemporaryDirectory(prefix="qq-container-") as tmp:
        again = buildx(dockerfile, context, out, platforms, f"type=oci,dest={tmp}/check.tar",
                       Path(tmp) / "check.json")
    if again != want:
        die(f"rebuilding gives {again}, not the built {want}; nothing was pushed", 1)
    pushed = buildx(dockerfile, context, out, platforms,
                    f"type=image,name={image},push-by-digest=true,name-canonical=true,push=true",
                    out / f"{tag}.package.json")
    if pushed != want:
        die(f"pushed {image}@{pushed}, which is not the built {want}", 1)
    (out / f"{tag}.ref").write_text(f"{image}@{pushed}\n")
    print(f"qq: pushed {image}@{pushed}")


def host_platform() -> str:
    p = subprocess.run(["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"],
                       capture_output=True, text=True, check=False)
    if p.returncode != 0 or "/" not in p.stdout:
        die("could not read the docker daemon's platform")
    return p.stdout.strip()


def cmd_load(out: Path, tag: str, dockerfile: Path, context: Path):
    want = recorded(out, tag)
    platform = host_platform()
    config = platform_config(out / f"{tag}.oci.tar", want, platform)
    name = f"qq-local/{tag}:{want.split(':')[1][:12]}-{secrets.token_hex(4)}"
    buildx(dockerfile, context, out, platform, f"type=docker,name={name}", out / f"{tag}.load.json")
    got = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", name],
                         capture_output=True, text=True, check=False).stdout.strip()
    # The classic store names an image by its config digest; the containerd store by its manifest.
    # Either way the image must have the config recorded in the built OCI tarball.
    if got != config and _config_of_local(name) != config:
        run(["docker", "image", "rm", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        die(f"the image built for {platform} has config {got}, not {config} from {want}", 1)
    (out / f"{tag}.local").write_text(name + "\n")
    print(f"qq: loaded {name} ({platform} of {want})")


def _config_of_local(name: str) -> str | None:
    """The config digest of a local image in the containerd store, or None."""
    p = subprocess.run(["docker", "save", name], capture_output=True, check=False)
    if p.returncode != 0:
        return None
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
        try:
            manifest = json.loads(tar.extractfile("manifest.json").read())
        except (KeyError, AttributeError, ValueError):
            return None
    cfg = manifest[0].get("Config", "") if manifest else ""
    return "sha256:" + Path(cfg).name if cfg else None


def cmd_serve(out: Path, tag: str, port: str, cport: str):
    local = out / f"{tag}.local"
    if not local.is_file():
        die(f"{local} is missing: run load first")
    image = local.read_text().strip()
    name = f"qq-{tag}-{port}-{secrets.token_hex(4)}"  # never the name of a container we did not make
    argv = ["docker", "run", "--rm", "--init", "--name", name, "--label", f"{LABEL}=1",
            "-p", f"127.0.0.1:{port}:{cport}", "-e", f"PORT={cport}", image]
    print("+ " + " ".join(argv), flush=True)
    child = subprocess.Popen(argv)

    def stop():
        subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=False)

    told = []

    def term(signum, _frame):
        # Only stop the container here: the main thread is inside child.wait(), which must not be
        # entered again from a handler. It returns once the docker client sees its container go.
        told.append(signum)
        stop()

    signal.signal(signal.SIGTERM, term)
    signal.signal(signal.SIGINT, term)
    code = child.wait()
    stop()
    subprocess.run(["docker", "image", "rm", image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   check=False)
    local.unlink(missing_ok=True)
    sys.exit(128 + told[0] if told else code)


def main(argv: list[str]) -> None:
    if not argv:
        die("usage: qq_container.py build|package|load|serve ...")
    mode, args = argv[0], argv[1:]
    shapes = {"build": 5, "package": 6, "load": 4, "serve": 4}
    if mode not in shapes:
        die(f"unknown mode {mode!r}; use build, package, load or serve")
    if len(args) != shapes[mode]:
        die(f"{mode} takes {shapes[mode]} arguments, got {len(args)}")
    preflight()
    out, tag = Path(args[0]), args[1]
    if mode == "serve":  # serve has its own handler, which stops the container
        cmd_serve(out, tag, args[2], args[3])
        return
    signal.signal(signal.SIGTERM, _cancel)
    signal.signal(signal.SIGINT, _cancel)
    ensure_builder()
    dockerfile, context = Path(args[2]), Path(args[3])
    if not dockerfile.is_file():
        die(f"no Dockerfile at {dockerfile}")
    if mode == "build":
        cmd_build(out, tag, dockerfile, context, args[4])
    elif mode == "package":
        cmd_package(out, tag, dockerfile, context, args[4], args[5])
    else:
        cmd_load(out, tag, dockerfile, context)


if __name__ == "__main__":
    main(sys.argv[1:])
