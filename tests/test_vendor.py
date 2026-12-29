"""vendor (V1-SYN-01): a target's dependencies and their licences into {out}/vendor/<target>,
and fetch installing from that bundle alone."""
import json
import textwrap
import zipfile
from pathlib import Path

import pytest
from qqsync.manifest import loads

from qqrecipes import loader
from qqrecipes.cli import check_kinds, main
from qqrecipes.contract import OPTIONAL_CAPABILITIES, State
from qqrecipes.plan import plan, stages


def wheel(where: Path, name: str, version: str, meta_lines: list[str], licence: str | None = "MIT text\n"):
    """A minimal pure-Python wheel with one module."""
    dist = f"{name}-{version}.dist-info"
    path = where / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{name}.py", "VALUE = 1\n")
        z.writestr(f"{dist}/METADATA", "\n".join(["Metadata-Version: 2.4", f"Name: {name}",
                                                   f"Version: {version}", *meta_lines]) + "\n")
        z.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        if licence is not None:
            z.writestr(f"{dist}/licenses/LICENSE", licence)
        z.writestr(f"{dist}/RECORD", "")
    return path


@pytest.fixture
def repo(tmp_path):
    index = tmp_path / "index"
    index.mkdir()
    wheel(index, "qqmit", "1.0", ["License-Expression: MIT"])
    wheel(index, "qqclassic", "2.0", ["Classifier: License :: OSI Approved :: Apache Software License"])
    wheel(index, "qqunknown", "3.0", [], licence=None)
    work = tmp_path / "repo"
    (work / "infra").mkdir(parents=True)
    (work / "app.py").write_text("print('hi')\n")
    (work / "requirements.txt").write_text(f"--no-index\n--find-links {index}\nqqmit==1.0\nqqclassic==2.0\nqqunknown==3.0\n")
    (work / "infra" / "repo.toml").write_text(textwrap.dedent("""\
        schema = "quirq-repo/1"
        [qq]
        version = "0.1.0"
        [[targets]]
        name = "server"
        kind = "python-service"
        srcs = ["app.py", "requirements.txt"]
        """))
    return work


def test_vendor_is_optional_and_runs_alone():
    assert OPTIONAL_CAPABILITIES == ("vendor",)
    assert stages("vendor") == ("vendor",)  # no fetch or build first
    assert loader.load("node-app").capabilities()["vendor"] is State.MISSING  # unchanged adapters still load


def test_check_kinds_notes_vendor_without_failing():
    kinds = {"kind": [{"name": k, "phase": "v0", "toolchain": loader.load(k).toolchain,
                       "capabilities": [c for c, s in loader.load(k).capabilities().items()
                                        if s is State.IMPLEMENTED and c != "vendor"]}
                      for k in loader.available()]}
    problems, notes = check_kinds(kinds)
    assert problems == []
    assert any("python-service" in n and "vendor" in n for n in notes)
    # Listed but not implemented is still a problem.
    kinds["kind"][0]["capabilities"].append("vendor")
    name = kinds["kind"][0]["name"]
    if loader.load(name).capabilities()["vendor"] is State.MISSING:
        assert check_kinds(kinds)[0]


def test_vendor_plan_downloads_then_reports(repo):
    m = loads((repo / "infra" / "repo.toml").read_text())
    (p,) = plan(m, "vendor", repo)
    names = [a.name for a in p.actions]
    assert names[-4:] == ["download", "build-requires", "download-build", "licenses"] and all(not a.cacheable for a in p.actions)
    assert p.actions[-1].outputs == ("{out}/vendor/server/vendor.json",)


def test_vendor_then_offline_fetch(repo, tmp_path, monkeypatch):
    out = tmp_path / "out"
    assert main(["execute", "vendor", "--repo", str(repo), "--out", str(out)]) == 0
    base = out / "vendor" / "server"
    report = json.loads((base / "vendor.json").read_text())
    assert report["schema"] == "qq-vendor/1"
    by_name = {p["name"]: p for p in report["packages"]}
    assert by_name["qqmit"]["license"] == "MIT"
    assert by_name["qqclassic"]["license"] == "Apache-2.0"
    assert by_name["qqunknown"]["license"] is None  # never guessed
    # Every statement as written, so the mirror can judge it: the classifier names no version.
    assert by_name["qqclassic"]["license_statements"] == [
        {"field": "Classifier", "value": "License :: OSI Approved :: Apache Software License"}]
    assert {p["source"] for p in report["packages"]} == {"index"}
    assert by_name["qqmit"]["files"] == ["dists/qqmit-1.0-py3-none-any.whl"]
    (lic,) = by_name["qqmit"]["license_files"]
    assert (base / lic).read_text() == "MIT text\n"
    # Now install from the bundle alone: the requirements' own index line is gone, so only the
    # bundle can answer.
    (repo / "requirements.txt").write_text("qqmit==1.0\nqqclassic==2.0\nqqunknown==3.0\n")
    monkeypatch.setenv("QQ_VENDOR_DIR", str(out / "vendor"))
    monkeypatch.setenv("PIP_INDEX_URL", "http://127.0.0.1:9/simple")  # an index that cannot answer
    assert main(["execute", "fetch", "--repo", str(repo), "--out", str(tmp_path / "out2")]) == 0
    venv_python = repo / ".qq" / "venv" / "bin" / "python"
    import subprocess
    assert subprocess.run([str(venv_python), "-c", "import qqmit, qqclassic, qqunknown"]).returncode == 0


def test_a_git_dependency_is_marked_vcs(tmp_path):
    import subprocess
    import sys
    from qqrecipes.adapters import _vendor_python
    dists = tmp_path / "dists"
    dists.mkdir()
    with zipfile.ZipFile(dists / "own-tool-0.2.0.zip", "w") as z:
        z.writestr("own-tool/.git/HEAD", "ref: refs/heads/main\n")
        z.writestr("own-tool/README.md", "x\n")
    report = tmp_path / "vendor.json"
    subprocess.run([sys.executable, "-c", _vendor_python.SCRIPT, str(dists), str(report), str(tmp_path / "lic")],
                   check=True)
    (entry,) = json.loads(report.read_text())["packages"]
    assert entry == {"name": "own-tool", "version": "0.2.0", "source": "vcs", "license": None,
                     "license_statements": [], "files": ["dists/own-tool-0.2.0.zip"], "license_files": []}
