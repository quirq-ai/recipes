import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path

import pytest
from qqsync.manifest import loads

from qqrecipes import loader
from qqrecipes.cli import main
from qqrecipes.contract import ContractError, State
from qqrecipes.plan import plan

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "container-image"
BUSYBOX = "busybox:1.37@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028"


def docker_works():
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


needs_docker = pytest.mark.skipif(not docker_works(), reason="no docker daemon")


def manifest(params=""):
    return loads(textwrap.dedent(f"""\
        schema = "quirq-repo/1"
        [qq]
        version = "0.1.0"
        [[targets]]
        name = "img"
        kind = "container-image"
        srcs = ["Dockerfile"]
        {params}
        """))


def actions(repo, capability, params=""):
    plans = plan(manifest(params), capability, repo)
    return next(p for p in plans if p.capability == capability).actions


def repo(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    return tmp_path


def test_capabilities_match_kinds_toml():
    adapter = loader.load("container-image")
    caps = adapter.capabilities()
    assert {c for c, s in caps.items() if s is State.IMPLEMENTED} == {"build", "package", "deploy"}
    assert adapter.toolchain is None


def test_build_exports_every_platform_and_pushes_nothing(tmp_path):
    (a,) = actions(repo(tmp_path), "build", 'params = { platforms = ["linux/amd64", "linux/arm64"] }')
    assert a.argv == ("python3", "{adapter}/qq_container.py", "build", "{out}/image", "img", "Dockerfile", ".",
                      "linux/amd64,linux/arm64")
    assert not a.cacheable
    assert a.outputs == ("{out}/image/img.digest",)  # release sees the image digest


def test_package_pushes_by_digest_to_the_named_image(tmp_path):
    (a,) = actions(repo(tmp_path), "package", 'params = { image = "ghcr.io/quirq-ai/xo-space" }')
    assert a.argv[2] == "package" and a.argv[-1] == "ghcr.io/quirq-ai/xo-space"
    assert not a.cacheable  # a push must never be skipped as cached
    assert a.outputs == ("{out}/image/img.ref",)


def test_package_needs_an_image(tmp_path):
    with pytest.raises(ContractError, match="package needs params.image"):
        actions(repo(tmp_path), "package")


def test_deploy_loads_the_built_image_then_serves_it(tmp_path):
    load, serve = actions(repo(tmp_path), "deploy",
                          'params = { container_port = 5002, ready_path = "/health", probes = ["/health", "/"] }')
    assert load.argv[2:] == ("load", "{out}/image", "img", "Dockerfile", ".") and load.service is None
    assert serve.argv[2:] == ("serve", "{out}/image", "img", "{port}", "5002")
    assert serve.service.ready_path == "/health" and serve.service.probes == ("/health", "/")
    assert not load.cacheable and not serve.cacheable


@pytest.mark.parametrize("params, message", [
    ('params = { dockerfile = "../Dockerfile" }', "inside the repo"),
    ('params = { dockerfile = "Nope" }', "no Dockerfile"),
    ('params = { context = "missing" }', "not a directory"),
    ('params = { platforms = [] }', "platforms"),
    ('params = { platforms = ["linux/amd64 --push"] }', "platforms"),
    ('params = { image = "ghcr.io/quirq-ai/x:latest" }', "no tag or digest"),
    ('params = { image = "--push" }', "no tag or digest"),
    ('params = { image = "quirq-ai/xo-space" }', "no tag or digest"),  # no host: Docker Hub
    ('params = { image = "ghcr.io/quirq-ai/x\\n" }', "no tag or digest"),
    ('params = { container_port = 0 }', "port"),
    ('params = { container_port = true }', "port"),
    ('params = { tags = ["x"] }', "unknown params"),
])
def test_bad_params_are_errors(tmp_path, params, message):
    with pytest.raises(ContractError, match=message):
        actions(repo(tmp_path), "build", params)


@needs_docker
def test_example_builds_a_two_platform_image_and_deploys(tmp_path):
    rc = main(["execute", "deploy", "--repo", str(EXAMPLE), "--out", str(tmp_path)])
    logs = "".join(f"--- {p.name}\n{p.read_text()}" for p in sorted((tmp_path / "logs").glob("*.log")))
    assert rc == 0, logs
    digest = (tmp_path / "image" / "image.digest").read_text().strip()
    assert digest.startswith("sha256:") and len(digest) == 71
    assert (tmp_path / "image" / "image.oci.tar").stat().st_size > 0
    deployment = json.loads((tmp_path / "results.json").read_text())[-1]["deployment"]
    assert [p["path"] for p in deployment["probes"]] == ["/", "/index.html"]
    names = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout
    assert "qq-image-" not in names  # the container is removed on teardown
    images = subprocess.run(["docker", "images", "--format", "{{.Repository}}"], capture_output=True, text=True).stdout
    assert "qq-local/image" not in images  # and so is the local image
    # The recorded digest is the tarball's index, and the index holds every platform asked for.
    with tarfile.open(tmp_path / "image" / "image.oci.tar") as tar:
        assert [m["digest"] for m in json.loads(tar.extractfile("index.json").read())["manifests"]] == [digest]
        index = json.loads(tar.extractfile("blobs/sha256/" + digest.split(":")[1]).read())
    assert sorted(m["platform"]["architecture"] for m in index["manifests"]) == ["amd64", "arm64"]
    out = json.loads((tmp_path / "results.json").read_text())
    build = next(r for r in out if r.get("capability") == "build")
    assert build["output_digests"] == {"{out}/image/image.digest": "sha256:" + hashlib.sha256(
        (tmp_path / "image" / "image.digest").read_bytes()).hexdigest()}


@needs_docker
def test_digest_is_the_same_after_the_build_cache_is_emptied(tmp_path):
    first = tmp_path / "a"
    assert main(["execute", "build", "--repo", str(EXAMPLE), "--out", str(first)]) == 0
    subprocess.run(["docker", "buildx", "prune", "--all", "--force", "--builder", "qq-recipes"],
                   capture_output=True, check=True)
    second = tmp_path / "b"
    assert main(["execute", "build", "--repo", str(EXAMPLE), "--out", str(second)]) == 0
    assert (first / "image" / "image.digest").read_text() == (second / "image" / "image.digest").read_text()


@needs_docker
def test_results_and_logs_never_enter_the_image(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    (work / "Dockerfile").write_text("FROM scratch\nCOPY . /src/\n")
    (work / ".dockerignore").write_text("Dockerfile\n")
    (work / "app.txt").write_text("app\n")
    (work / ".qq" / "out").mkdir(parents=True)
    (work / ".qq" / "out" / "old.log").write_text("earlier run\n")
    (work / "infra").mkdir()
    (work / "infra" / "repo.toml").write_text(textwrap.dedent("""\
        schema = "quirq-repo/1"
        [qq]
        version = "0.1.0"
        [[targets]]
        name = "img"
        kind = "container-image"
        srcs = ["Dockerfile", "app.txt"]
        """))
    assert main(["execute", "build", "--repo", str(work)]) == 0  # --out defaults to REPO/.qq/out
    names = set()
    with tarfile.open(work / ".qq" / "out" / "image" / "img.oci.tar") as tar:
        for member in tar.getmembers():
            if not member.isfile() or member.size < 100:
                continue
            blob = tar.extractfile(member).read()
            try:
                with tarfile.open(fileobj=io.BytesIO(blob)) as layer:
                    names |= set(layer.getnames())
            except tarfile.TarError:
                pass  # a JSON blob
    assert "src/app.txt" in names
    assert not any(".qq" in n for n in names), names
    assert "src/Dockerfile" not in names  # the repo's own ignore rules still apply


# The helper itself, against a stand-in docker that records every call.
FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
log = Path(os.environ["FAKE_DOCKER_LOG"])
entry = {"argv": args}
if args[:2] == ["buildx", "build"]:
    df = Path(args[args.index("--file") + 1])
    ignore = df.with_name(df.name + ".dockerignore")
    entry["ignore"] = ignore.read_text() if ignore.exists() else None
    out = args[args.index("--output") + 1]
    digest = os.environ["FAKE_PUSH_DIGEST" if "push=true" in out else "FAKE_DIGEST"]
    Path(args[args.index("--metadata-file") + 1]).write_text(json.dumps({"containerimage.digest": digest}))
with log.open("a") as f:
    f.write(json.dumps(entry) + "\n")
if args[:1] == ["version"]:
    print("linux/amd64")
elif args[:2] == ["image", "inspect"]:
    print(os.environ.get("FAKE_ID", ""))
elif args[:1] == ["save"]:
    sys.exit(1)
'''

HELPER_PY = Path(__file__).resolve().parents[1] / "src" / "qqrecipes" / "adapters" / "container_image" / "qq_container.py"
D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64
CFG = "sha256:" + "c" * 64


@pytest.fixture
def fake(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    log = tmp_path / "docker.log"
    env = {**__import__("os").environ, "PATH": f"{bin_dir}:{__import__('os').environ['PATH']}",
           "FAKE_DOCKER_LOG": str(log), "FAKE_DIGEST": D1, "FAKE_PUSH_DIGEST": D1}
    work = repo(tmp_path / "repo") if (tmp_path / "repo").mkdir() is None else None
    out = work / ".qq" / "out" / "image"

    def helper(*args, **extra):
        p = subprocess.run([sys.executable, str(HELPER_PY), *args], env={**env, **extra}, cwd=work,
                           capture_output=True, text=True, timeout=60)
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        log.unlink(missing_ok=True)
        return p, calls

    return helper, work, out


def builds(calls):
    return [c for c in calls if c["argv"][:2] == ["buildx", "build"]]


def test_helper_build_asks_for_every_platform_and_records_the_reported_digest(fake):
    helper, work, out = fake
    p, calls = helper("build", str(out), "img", "Dockerfile", ".", "linux/amd64,linux/arm64")
    assert p.returncode == 0, p.stderr
    (b,) = builds(calls)
    argv = b["argv"]
    assert argv[argv.index("--platform") + 1] == "linux/amd64,linux/arm64"
    assert argv[argv.index("--builder") + 1] == "qq-recipes"
    output = argv[argv.index("--output") + 1]
    assert output.startswith("type=oci,dest=") and "push" not in output
    assert "SOURCE_DATE_EPOCH=0" in argv and "rewrite-timestamp=true" in output
    assert (out / "img.digest").read_text().strip() == D1
    rules = b["ignore"].splitlines()
    assert ".qq" in rules and "**/.qq" in rules  # results and logs never enter the context


def test_helper_package_pushes_only_by_digest_with_no_tag(fake):
    helper, work, out = fake
    helper("build", str(out), "img", "Dockerfile", ".", "linux/amd64")
    p, calls = helper("package", str(out), "img", "Dockerfile", ".", "linux/amd64", "ghcr.io/quirq-ai/x")
    assert p.returncode == 0, p.stderr
    pushes = [b for b in builds(calls) if "push=true" in b["argv"][b["argv"].index("--output") + 1]]
    (push,) = pushes
    output = push["argv"][push["argv"].index("--output") + 1]
    assert "name=ghcr.io/quirq-ai/x," in output and "push-by-digest=true" in output
    assert "--tag" not in push["argv"] and "-t" not in push["argv"]
    assert (out / "img.ref").read_text().strip() == f"ghcr.io/quirq-ai/x@{D1}"


def test_helper_package_refuses_to_push_an_image_that_is_not_the_built_one(fake):
    helper, work, out = fake
    helper("build", str(out), "img", "Dockerfile", ".", "linux/amd64")
    p, calls = helper("package", str(out), "img", "Dockerfile", ".", "linux/amd64", "ghcr.io/quirq-ai/x",
                      FAKE_DIGEST=D2)
    assert p.returncode != 0 and "nothing was pushed" in p.stderr
    assert not any("push=true" in b["argv"][b["argv"].index("--output") + 1] for b in builds(calls))
    assert not (out / "img.ref").exists()


def test_helper_package_fails_when_the_pushed_digest_differs(fake):
    helper, work, out = fake
    helper("build", str(out), "img", "Dockerfile", ".", "linux/amd64")
    p, _ = helper("package", str(out), "img", "Dockerfile", ".", "linux/amd64", "ghcr.io/quirq-ai/x",
                  FAKE_PUSH_DIGEST=D2)
    assert p.returncode != 0 and "not the built" in p.stderr
    assert not (out / "img.ref").exists()


def test_helper_package_needs_a_build_first(fake):
    helper, work, out = fake
    p, calls = helper("package", str(out), "img", "Dockerfile", ".", "linux/amd64", "ghcr.io/quirq-ai/x")
    assert p.returncode != 0 and "run build first" in p.stderr and not builds(calls)


def oci_tar(out, platforms=("amd64",), config=CFG):
    """A tiny OCI layout whose index is D1, with one manifest per platform, all with config CFG."""
    out.mkdir(parents=True, exist_ok=True)
    blobs = {}
    manifests = []
    for arch in platforms:
        m = json.dumps({"config": {"digest": config}}).encode()
        d = "sha256:" + hashlib.sha256(m).hexdigest()
        blobs[d] = m
        manifests.append({"digest": d, "platform": {"os": "linux", "architecture": arch}})
    blobs[D1] = json.dumps({"manifests": manifests}).encode()
    with tarfile.open(out / "img.oci.tar", "w") as tar:
        def add(name, data):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        add("index.json", json.dumps({"manifests": [{"digest": D1}]}).encode())
        for d, data in blobs.items():
            add(f"blobs/sha256/{d.split(':')[1]}", data)
    (out / "img.digest").write_text(D1 + "\n")


def test_helper_load_checks_the_config_against_the_built_tarball(fake):
    helper, work, out = fake
    oci_tar(out, ("amd64", "arm64"))
    p, calls = helper("load", str(out), "img", "Dockerfile", ".", FAKE_ID=CFG)
    assert p.returncode == 0, p.stderr
    (b,) = builds(calls)
    assert b["argv"][b["argv"].index("--platform") + 1] == "linux/amd64"  # this machine's only
    assert (out / "img.local").read_text().startswith("qq-local/img:")


def test_helper_load_refuses_and_removes_an_image_that_differs(fake):
    helper, work, out = fake
    oci_tar(out)
    p, calls = helper("load", str(out), "img", "Dockerfile", ".", FAKE_ID="sha256:" + "d" * 64)
    assert p.returncode != 0 and "not" in p.stderr
    assert any(c["argv"][:2] == ["image", "rm"] for c in calls)
    assert not (out / "img.local").exists()


def test_helper_load_refuses_a_platform_the_image_lacks(fake):
    helper, work, out = fake
    oci_tar(out, ("arm64",))
    p, calls = helper("load", str(out), "img", "Dockerfile", ".", FAKE_ID=CFG)
    assert p.returncode != 0 and "no manifest for linux/amd64" in p.stderr and not builds(calls)


def test_helper_serve_binds_loopback_and_removes_only_its_own_container_and_image(fake):
    helper, work, out = fake
    out.mkdir(parents=True)
    (out / "img.local").write_text("qq-local/img:abc\n")
    p, calls = helper("serve", str(out), "img", "40123", "5002")
    assert p.returncode == 0, p.stderr
    kinds = [c["argv"][:2] for c in calls]
    (run,) = [c["argv"] for c in calls if c["argv"][:1] == ["run"]]
    assert run[run.index("-p") + 1] == "127.0.0.1:40123:5002"
    assert run[-1] == "qq-local/img:abc" and "--rm" in run
    name = run[run.index("--name") + 1]
    assert name.startswith("qq-img-40123-") and len(name) > len("qq-img-40123-")
    removes = [c["argv"] for c in calls if c["argv"][:2] == ["rm", "-f"]]
    assert removes == [["rm", "-f", name]]  # after the run, and only the container it made
    assert kinds.index(["run", "--rm"]) < kinds.index(["rm", "-f"])
    assert ["image", "rm", "qq-local/img:abc"] in [c["argv"] for c in calls]
    assert not (out / "img.local").exists()


def test_helper_builds_nothing_without_a_daemon(fake, tmp_path):
    helper, work, out = fake
    script = tmp_path / "bin" / "docker"
    script.write_text(FAKE_DOCKER.replace("args = sys.argv[1:]", "args = sys.argv[1:]\nif args[:1] == ['info']: sys.exit(1)"))
    p, calls = helper("build", str(out), "img", "Dockerfile", ".", "linux/amd64")
    assert p.returncode != 0 and "daemon is not running" in p.stderr
    assert not any(c["argv"][:2] == ["buildx", "create"] for c in calls)


def test_helper_says_plainly_when_docker_is_not_installed(fake, tmp_path):
    helper, work, out = fake
    p, _ = helper("build", str(out), "img", "Dockerfile", ".", "linux/amd64", PATH="/nonexistent")
    assert p.returncode == 2 and "docker is not installed" in p.stderr and "Traceback" not in p.stderr


def test_helper_leaves_the_whole_out_folder_out_of_the_context(fake):
    helper, work, out = fake
    results = work / "results" / "image"
    p, calls = helper("build", str(results), "img", "Dockerfile", ".", "linux/amd64")
    assert p.returncode == 0, p.stderr
    (b,) = builds(calls)
    assert "results" in b["ignore"].splitlines()  # logs and results.json too, not just image/


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_helper_cancel_stops_the_build_and_removes_its_temp_folder(fake, tmp_path, sig):
    import os
    import signal
    import time
    helper, work, out = fake
    script = tmp_path / "bin" / "docker"
    # The stand-in build notes a SIGTERM (as buildx stops on one), then exits.
    script.write_text(FAKE_DOCKER.replace(
        'if args[:2] == ["buildx", "build"]:',
        'if args[:2] == ["buildx", "build"]:\n'
        '    import signal, time\n'
        '    signal.signal(signal.SIGTERM, lambda *a: (Path(os.environ["FAKE_PID"] + ".term").write_text("term"), sys.exit(0)))\n'
        '    Path(os.environ["FAKE_PID"]).write_text(str(os.getpid()))\n'
        '    time.sleep(60)\n'
        'if False:'))
    pidfile = tmp_path / "build.pid"
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_DOCKER_LOG": str(tmp_path / "l"),
           "FAKE_DIGEST": D1, "FAKE_PUSH_DIGEST": D1, "FAKE_PID": str(pidfile), "TMPDIR": str(tmp_path / "tmp")}
    (tmp_path / "tmp").mkdir()
    # Its own session, so the signal reaches the helper alone and the helper must pass it on.
    proc = subprocess.Popen([sys.executable, str(HELPER_PY), "build", str(out), "img", "Dockerfile", ".",
                             "linux/amd64"], env=env, cwd=work, start_new_session=True)
    deadline = time.monotonic() + 20
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    proc.send_signal(getattr(signal, sig))
    assert proc.wait(timeout=20) == 128 + getattr(signal, sig)
    assert (tmp_path / "build.pid.term").read_text() == "term"  # the build was told to stop
    assert list((tmp_path / "tmp").iterdir()) == []


def init_git(work):
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)


@pytest.mark.parametrize("out_rel, message", [
    (".", "is the build context"),
    ("!res", "read as a pattern"),
    ("#out", "read as a pattern"),
    ("res[1]", "read as a pattern"),
    ("b\\s", "read as a pattern"),
    ("with space", "read as a pattern"),
    ("src", "holds files git tracks"),
])
def test_helper_refuses_an_output_folder_it_cannot_leave_out_safely(fake, out_rel, message):
    helper, work, out = fake
    (work / "src").mkdir()
    (work / "src" / "main.py").write_text("x = 1\n")
    init_git(work)
    p, calls = helper("build", str(work / out_rel / "image"), "img", "Dockerfile", ".", "linux/amd64")
    assert p.returncode == 2 and message in p.stderr, p.stderr
    assert not builds(calls)


def test_helper_accepts_a_plain_untracked_output_folder(fake):
    helper, work, out = fake
    init_git(work)
    p, calls = helper("build", str(work / "results" / "image"), "img", "Dockerfile", ".", "linux/amd64")
    assert p.returncode == 0, p.stderr
    assert "results" in builds(calls)[0]["ignore"].splitlines()


@needs_docker
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_cancelling_qqrecipes_stops_the_build(tmp_path, sig):
    import os
    import signal
    import time
    work = tmp_path / "repo"
    (work / "infra").mkdir(parents=True)
    (work / "Dockerfile").write_text(f"FROM {BUSYBOX}\nRUN sleep 30 # {tmp_path.name}\n")
    (work / "infra" / "repo.toml").write_text(textwrap.dedent("""\
        schema = "quirq-repo/1"
        [qq]
        version = "0.1.0"
        [[targets]]
        name = "img"
        kind = "container-image"
        srcs = ["Dockerfile"]
        """))
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    proc = subprocess.Popen([sys.executable, "-m", "qqrecipes.cli", "execute", "build", "--repo", str(work)],
                            env={**os.environ, "TMPDIR": str(tmp)})
    log = work / ".qq" / "out" / "logs" / "img.build.image.log"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and not (log.exists() and "sleep 30" in log.read_text()):
        time.sleep(0.2)
    assert log.exists() and "sleep 30" in log.read_text(), "the build never reached its sleep"
    proc.send_signal(getattr(signal, sig))  # qqrecipes alone, as a CI cancel or Ctrl-C does
    proc.wait(timeout=60)
    time.sleep(1)
    builds = subprocess.run(["pgrep", "-f", f"buildx build .*{work}"], capture_output=True, text=True).stdout
    assert builds.strip() == "", "a docker buildx build outlived the cancel"
    assert list(tmp.iterdir()) == []
