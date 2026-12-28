import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from qqsync.manifest import loads

from qqrecipes import loader
from qqrecipes.cli import main
from qqrecipes.contract import ContractError, State
from qqrecipes.plan import plan

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "container-image"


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
    assert a.argv == ("bash", "{adapter}/qq_container.sh", "build", "{out}/image", "img", "Dockerfile", ".",
                      "linux/amd64,linux/arm64")
    assert not a.cacheable


def test_package_pushes_by_digest_to_the_named_image(tmp_path):
    (a,) = actions(repo(tmp_path), "package", 'params = { image = "ghcr.io/quirq-ai/xo-space" }')
    assert a.argv[2] == "package" and a.argv[-1] == "ghcr.io/quirq-ai/xo-space"


def test_package_needs_an_image(tmp_path):
    with pytest.raises(ContractError, match="package needs params.image"):
        actions(repo(tmp_path), "package")


def test_deploy_serves_on_the_given_port_and_probes(tmp_path):
    (a,) = actions(repo(tmp_path), "deploy",
                   'params = { container_port = 5002, ready_path = "/health", probes = ["/health", "/"] }')
    assert a.argv[-2:] == ("{port}", "5002")
    assert a.service.ready_path == "/health" and a.service.probes == ("/health", "/")


@pytest.mark.parametrize("params, message", [
    ('params = { dockerfile = "../Dockerfile" }', "inside the repo"),
    ('params = { dockerfile = "Nope" }', "no Dockerfile"),
    ('params = { context = "missing" }', "not a directory"),
    ('params = { platforms = [] }', "platforms"),
    ('params = { platforms = ["linux/amd64 --push"] }', "platforms"),
    ('params = { image = "ghcr.io/quirq-ai/x:latest" }', "no tag or digest"),
    ('params = { image = "--push" }', "no tag or digest"),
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
