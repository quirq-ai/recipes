import shutil
import textwrap
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from qqsync.manifest import loads

from qqrecipes import loader
from qqrecipes.cli import main
from qqrecipes.contract import ContractError, State
from qqrecipes.plan import plan

ADAPTER_DIR = Path(loader.adapter_dir(loader.load("go-module")))
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")


def local_go() -> str:
    """The Go on PATH, as an exact version, so the end-to-end runs pass fetch's version check."""
    import subprocess
    if shutil.which("go") is None:
        return "1.27.5"
    out = subprocess.run(["go", "env", "GOVERSION"], capture_output=True, text=True).stdout.strip()
    return out.removeprefix("go")


def manifest(params="", version="1.27.5", srcs='["**"]', name="mod"):
    return textwrap.dedent(f"""\
        schema = "quirq-repo/1"
        [qq]
        version = "0.1.0"
        [toolchains.go]
        version = "{version}"
        source = "https://example.invalid/go.tar"
        digest = "sha256:{'1' * 64}"
        [[targets]]
        name = "{name}"
        kind = "go-module"
        srcs = {srcs}
        {params}
        """)


def actions(repo, capability, params="", **kw):
    plans = plan(loads(manifest(params, **kw)), capability, repo)
    return next(p for p in plans if p.capability == capability).actions


def module(root, test_body='if Add(2, 2) != 4 { t.Fatal("bad") }'):
    root.mkdir(parents=True, exist_ok=True)
    (root / "go.mod").write_text("module example.com/m\n\ngo 1.21\n")
    (root / "add.go").write_text("package m\n\nfunc Add(a, b int) int { return a + b }\n")
    (root / "add_test.go").write_text(
        f'package m\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {{ {test_body} }}\n\n'
        'func TestLater(t *testing.T) { t.Skip("later") }\n')
    return root


def test_capabilities_match_kinds_toml():
    adapter = loader.load("go-module")
    caps = adapter.capabilities()
    assert {c for c, s in caps.items() if s is State.IMPLEMENTED} == {"fetch", "build", "test"}
    assert adapter.toolchain == "go"


def test_fetch_checks_the_pinned_version_then_downloads(tmp_path):
    acts = actions(module(tmp_path), "fetch", version="1.27.5")
    assert [a.name for a in acts] == ["toolchain-check", "download"]
    assert acts[0].argv[-2:] == ("-version", "1.27.5")
    assert acts[1].argv == ("{toolchain:go}go", "mod", "download") and not acts[1].cacheable
    assert acts[0].toolchains[0][0] == "go"


@pytest.mark.parametrize("version", ["latest", "1.27", "1.27.5rc1", "1.270", "go1.27.5"])
def test_a_version_that_is_not_exact_is_refused(tmp_path, version):
    with pytest.raises(ContractError, match="exact Go version"):
        actions(module(tmp_path), "fetch", version=version)


def test_only_fetch_reaches_the_network(tmp_path):
    for cap in ("fetch", "build", "test"):
        for a in actions(module(tmp_path), cap):
            assert (dict(a.env).get("GOPROXY") == "off") is (cap != "fetch"), (cap, a.name)


def test_a_module_with_requirements_needs_its_go_sum(tmp_path):
    repo = module(tmp_path)
    (repo / "go.mod").write_text("module example.com/m\n\ngo 1.21\n\nrequire example.com/dep v1.0.0\n")
    with pytest.raises(ContractError, match="no go.sum"):
        actions(repo, "fetch")
    (repo / "go.sum").write_text("")
    assert [a.name for a in actions(repo, "fetch")] == ["toolchain-check", "download"]


def test_every_command_keeps_the_local_toolchain_and_a_readonly_module(tmp_path):
    for cap in ("fetch", "build", "test"):
        for a in actions(module(tmp_path), cap):
            env = dict(a.env)
            assert env["GOTOOLCHAIN"] == "local" and env["GOFLAGS"] == "-mod=readonly"


def test_build_compiles_and_writes_nothing(tmp_path):
    (a,) = actions(module(tmp_path), "build")
    assert a.argv == ("{toolchain:go}go", "build", "-o", "/dev/null", "./...")
    assert a.cacheable and a.workdir == "."


def test_test_vets_then_writes_junit(tmp_path):
    vet, test = actions(module(tmp_path), "test")
    assert vet.argv == ("{toolchain:go}go", "vet", "./...")
    assert test.argv[:3] == ("{toolchain:go}go", "run", "{adapter}/qq_gotest.go")
    assert test.junit == "{out}/junit/mod.go.xml" and test.argv[3] == test.junit


def test_params_dir_packages_and_vet(tmp_path):
    module(tmp_path / "cli")
    params = 'params = { dir = "cli", packages = ["./cmd/..."], vet = false }'
    (test,) = actions(tmp_path, "test", params, srcs='["cli/**"]')
    assert test.workdir == "cli" and test.argv[-1] == "./cmd/..."


@pytest.mark.parametrize("params, message", [
    ('params = { dir = "../x" }', "inside the repo"),
    ('params = { dir = "/abs" }', "inside the repo"),
    ('params = { dir = "nomod" }', "no go.mod"),
    ('params = { packages = [] }', "packages"),
    ('params = { packages = ["-exec=sh"] }', "packages"),
    ('params = { vet = "yes" }', "vet"),
    ('params = { flags = ["-race"] }', "unknown params"),
])
def test_bad_params_are_errors(tmp_path, params, message):
    module(tmp_path)
    (tmp_path / "nomod").mkdir()
    with pytest.raises(ContractError, match=message):
        actions(tmp_path, "build", params)


@needs_go
def test_a_module_builds_and_tests_end_to_end(tmp_path):
    repo = module(tmp_path / "repo")
    (repo / "infra").mkdir()
    (repo / "infra" / "repo.toml").write_text(manifest(version=local_go()))
    out = tmp_path / "out"
    for goal in ("fetch", "build", "test"):
        assert main(["execute", goal, "--repo", str(repo), "--out", str(out)]) == 0
    assert sorted(p.name for p in repo.iterdir()) == ["add.go", "add_test.go", "go.mod", "infra"]
    suite = ET.parse(out / "junit" / "mod.go.xml").getroot()
    assert (suite.get("tests"), suite.get("failures"), suite.get("skipped")) == ("2", "0", "1")


@needs_go
def test_a_failing_test_fails_and_is_named_in_junit(tmp_path):
    repo = module(tmp_path / "repo", test_body='t.Fatal("broken on purpose")')
    (repo / "infra").mkdir()
    (repo / "infra" / "repo.toml").write_text(manifest(version=local_go()))
    out = tmp_path / "out"
    assert main(["execute", "test", "--repo", str(repo), "--out", str(out)]) != 0
    suite = ET.parse(out / "junit" / "mod.go.xml").getroot()
    failed = [c.get("name") for c in suite.iter("testcase") if c.find("failure") is not None]
    assert failed == ["TestAdd"] and "broken on purpose" in suite.find(".//failure").text


@needs_go
def test_a_package_that_does_not_compile_is_a_failed_case(tmp_path):
    repo = module(tmp_path / "repo", test_body="undefined()")
    (repo / "infra").mkdir()
    (repo / "infra" / "repo.toml").write_text(manifest(version=local_go(), params='params = { vet = false }'))
    out = tmp_path / "out"
    assert main(["execute", "test", "--repo", str(repo), "--out", str(out)]) != 0
    suite = ET.parse(out / "junit" / "mod.go.xml").getroot()
    assert int(suite.get("failures")) >= 1
    # The compiler's own words reach both the JUnit and the log, not only "[build failed]".
    assert any("undefined" in (f.text or "") for f in suite.iter("failure"))
    assert "undefined" in (out / "logs" / "mod.test.test.log").read_text()


@needs_go
def test_a_module_with_one_command_leaves_no_binary(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "go.mod").write_text("module example.com/tool\n\ngo 1.21\n")
    (repo / "main.go").write_text("package main\n\nfunc main() {}\n")
    (repo / "infra").mkdir()
    (repo / "infra" / "repo.toml").write_text(manifest(version=local_go(), name="tool"))
    assert main(["execute", "build", "--repo", str(repo), "--out", str(tmp_path / "out")]) == 0
    assert sorted(p.name for p in repo.iterdir()) == ["go.mod", "infra", "main.go"]


def test_the_helper_uses_only_the_standard_library():
    src = (ADAPTER_DIR / "qq_gotest.go").read_text()
    block = src.split("import (", 1)[1].split(")", 1)[0]
    assert all("." not in line.split("/")[0] for line in block.split() if line.strip('"'))
