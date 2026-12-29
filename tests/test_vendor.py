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
    assert set(entry.pop("sha256")) == {"dists/own-tool-0.2.0.zip"}
    assert entry == {"name": "own-tool", "version": "0.2.0", "source": "vcs", "license": None,
                     "license_statements": [], "files": ["dists/own-tool-0.2.0.zip"], "license_files": []}


def run_script(script, *args):
    import subprocess
    import sys
    return subprocess.run([sys.executable, "-c", script, *map(str, args)], capture_output=True, text=True)


def report_of(tmp_path, dists):
    from qqrecipes.adapters import _vendor_python
    report = tmp_path / "vendor.json"
    p = run_script(_vendor_python.SCRIPT, dists, report, tmp_path / "licenses")
    assert p.returncode == 0, p.stderr
    return {e["name"]: e for e in json.loads(report.read_text())["packages"]}


def test_only_the_top_level_metadata_counts(tmp_path):
    dists = tmp_path / "dists"
    dists.mkdir()
    path = wheel(dists, "gplpkg", "1.0", ["License-Expression: GPL-3.0-only"])
    with zipfile.ZipFile(path, "a") as z:  # a nested METADATA saying something else
        z.writestr("gplpkg-1.0.dist-info/x/METADATA", "Metadata-Version: 2.4\nName: gplpkg\nVersion: 1.0\n"
                   "License-Expression: MIT\n")
    e = report_of(tmp_path, dists)["gplpkg"]
    assert e["license"] == "GPL-3.0-only"
    assert e["license_statements"] == [{"field": "License-Expression", "value": "GPL-3.0-only"}]


@pytest.mark.parametrize("bad_name, bad_version", [
    ("../../escape", "1.0"), ("/abs/escape", "1.0"), ("ok", "../../x"), ("repo/.qq/venv/site", "packages")])
def test_a_hostile_name_or_version_writes_nothing_outside(tmp_path, bad_name, bad_version):
    dists = tmp_path / "work" / "dists"
    dists.mkdir(parents=True)
    with zipfile.ZipFile(dists / "evil-1.0-py3-none-any.whl", "w") as z:
        z.writestr("evil-1.0.dist-info/METADATA", f"Metadata-Version: 2.4\nName: {bad_name}\nVersion: {bad_version}\n"
                   "License-Expression: MIT\n")
        z.writestr("evil-1.0.dist-info/licenses/license.pth", "import os\n")
    import tarfile, io
    with tarfile.open(dists / "evilsd-1.0.tar.gz", "w:gz") as t:
        for n, data in [("evilsd-1.0/PKG-INFO", f"Metadata-Version: 2.1\nName: {bad_name}\nVersion: {bad_version}\n"),
                        ("evilsd-1.0/LICENSE", "x\n")]:
            info = tarfile.TarInfo(n)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data.encode()))
    before = {p for p in tmp_path.rglob("*")}
    entries = report_of(tmp_path / "work", dists)
    written = {p for p in tmp_path.rglob("*")} - before
    lic = (tmp_path / "work" / "licenses").resolve()
    assert all(p.resolve() == lic or p.resolve().is_relative_to(lic) or p.name == "vendor.json" for p in written), written
    for e in entries.values():  # the metadata names another package: its licence is not taken from it
        assert e["license"] is None and e["license_files"] == []


def test_report_has_sha256_long_licence_marked_and_sdist_licence_folders(tmp_path):
    import io, tarfile, hashlib
    dists = tmp_path / "dists"
    dists.mkdir()
    long_text = "x" * 5000
    wheel(dists, "longlic", "1.0", [f"License: {long_text}", "License: second line"])
    with tarfile.open(dists / "bz-2.0.tar.bz2", "w:bz2") as t:
        for n, data in [("bz-2.0/PKG-INFO", "Metadata-Version: 2.1\nName: bz\nVersion: 2.0\nLicense-Expression: MIT\n"),
                        ("bz-2.0/LICENSES/MIT.txt", "MIT text\n")]:
            info = tarfile.TarInfo(n)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data.encode()))
    (dists / "odd-1.0.rpm").write_bytes(b"x")
    e = report_of(tmp_path, dists)
    w = e["longlic"]
    assert w["sha256"]["dists/longlic-1.0-py3-none-any.whl"] == hashlib.sha256(
        (dists / "longlic-1.0-py3-none-any.whl").read_bytes()).hexdigest()
    assert [s.get("cut_at") for s in w["license_statements"]] == [4000, None]
    assert w["license_statements"][1]["value"] == "second line"
    assert e["bz"]["license"] == "MIT" and e["bz"]["license_files"] == ["licenses/bz-2.0/LICENSES/MIT.txt"]
    assert e["odd-1.0.rpm"]["note"].startswith("unsupported file type") and e["odd-1.0.rpm"]["license"] is None


def test_build_requirements_must_be_plain(tmp_path):
    import io, tarfile
    from qqrecipes.adapters import _vendor_python
    dists = tmp_path / "dists"
    dists.mkdir()
    for name, req in [("good", '["setuptools>=68", "wheel"]'), ("bad", '["--extra-index-url http://127.0.0.1:9/evil"]')]:
        with tarfile.open(dists / f"{name}-1.0.tar.gz", "w:gz") as t:
            data = f'[build-system]\nrequires = {req}\n'.encode()
            info = tarfile.TarInfo(f"{name}-1.0/pyproject.toml")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    p = run_script(_vendor_python.BUILD_REQUIRES, dists, tmp_path / "req.txt")
    assert p.returncode != 0 and "extra-index-url" in p.stderr and not (tmp_path / "req.txt").exists()
    (dists / "bad-1.0.tar.gz").unlink()
    assert run_script(_vendor_python.BUILD_REQUIRES, dists, tmp_path / "req.txt").returncode == 0
    assert (tmp_path / "req.txt").read_text() == "setuptools>=68\nwheel\n"


@pytest.mark.parametrize("line, ok", [
    ("requests==2.0", True), ("own @ git+https://github.com/o/own@abc", True), ("--find-links ./local", True),
    ("--find-links https://example.invalid/w", False), ("-f http://example.invalid/w", False),
    ("pkg @ https://example.invalid/pkg-1.0.whl", False), ("https://example.invalid/pkg-1.0.tar.gz", False),
    ("--index-url https://example.invalid/simple", True),  # ignored under --no-index
])
def test_offline_check(tmp_path, line, ok):
    from qqrecipes.adapters import _vendor_python
    (tmp_path / "inner.txt").write_text(line + "\n")
    (tmp_path / "req.txt").write_text("-r inner.txt\n")
    assert (run_script(_vendor_python.OFFLINE_CHECK, tmp_path / "req.txt").returncode == 0) is ok


def test_offline_fetch_plan_is_isolated_and_checked(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("QQ_VENDOR_DIR", str(tmp_path / "bundle"))
    m = loads((repo / "infra" / "repo.toml").read_text())
    (p,) = plan(m, "fetch", repo)
    names = [a.name for a in p.actions]
    assert names[-2:] == ["offline-check", "install"]
    argv = p.actions[-1].argv
    assert argv[argv.index("pip") + 1] == "--isolated"
    assert "--no-index" in argv and argv[argv.index("--find-links") + 1] == str(tmp_path / "bundle" / "server" / "dists")
    monkeypatch.delenv("QQ_VENDOR_DIR")
    (p,) = plan(m, "fetch", repo)
    assert "--no-index" not in p.actions[-1].argv  # unchanged without a bundle


def test_vendor_twice_reports_only_this_run(repo, tmp_path):
    out = tmp_path / "out"
    assert main(["execute", "vendor", "--repo", str(repo), "--out", str(out)]) == 0
    stale = out / "vendor" / "server" / "dists" / "stale-9.9-py3-none-any.whl"
    stale.write_bytes(b"old")
    assert main(["execute", "vendor", "--repo", str(repo), "--out", str(out)]) == 0
    assert not stale.exists()
    names = {p["name"] for p in json.loads((out / "vendor" / "server" / "vendor.json").read_text())["packages"]}
    assert names == {"qqmit", "qqclassic", "qqunknown"}
