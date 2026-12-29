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
    for k in ("nested_license_files", "nested_metadata", "sbom", "compiled"):
        entry.pop(k)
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
    ("--index-url https://example.invalid/simple", True),  # ignored under --no-index
    ("--find-links https://example.invalid/w", False), ("-f http://example.invalid/w", False),
    ("-fhttps://example.invalid/w", False), ("--find https://example.invalid/w", False),
    ("--find-links ${QQ_TEST_URL}", False), ("--no-index --find-links https://example.invalid/w", False),
    ("pkg @ https://example.invalid/pkg-1.0.whl", False), ("https://example.invalid/pkg-1.0.tar.gz", False),
    ("good@http://example.invalid/good-1.0-py3-none-any.whl", False),
    ("good[x]@http://example.invalid/good.whl", False), ("good\t@\thttp://example.invalid/good.whl", False),
    ("'pkg @ https://example.invalid/z.whl'", False),
])
@pytest.mark.parametrize("include", ["-r inner.txt", "-rinner.txt"])
def test_offline_check(tmp_path, monkeypatch, line, ok, include):
    from qqrecipes.adapters import _vendor_python
    monkeypatch.setenv("QQ_TEST_URL", "https://example.invalid/env")
    (tmp_path / "inner.txt").write_text(line + "\n")
    (tmp_path / "req.txt").write_text(include + "\n")
    p = run_script(_vendor_python.OFFLINE_CHECK, tmp_path / "req.txt", tmp_path / "nodists")
    assert (p.returncode == 0) is ok, p.stderr


def test_offline_check_refuses_a_bundled_package_that_depends_on_a_url(tmp_path):
    from qqrecipes.adapters import _vendor_python
    dists = tmp_path / "dists"
    dists.mkdir()
    (tmp_path / "req.txt").write_text("app==1.0\n")
    wheel(dists, "app", "1.0", ["Requires-Dist: good @ git+https://github.com/o/good@abc"])
    assert run_script(_vendor_python.OFFLINE_CHECK, tmp_path / "req.txt", dists).returncode == 0
    wheel(dists, "app", "1.0", ["Requires-Dist: good @ http://example.invalid/good-1.0-py3-none-any.whl"])
    p = run_script(_vendor_python.OFFLINE_CHECK, tmp_path / "req.txt", dists)
    assert p.returncode != 0 and "Requires-Dist: good @ http" in p.stderr


def sdist(where, filename, members):
    import io, tarfile
    with tarfile.open(where / filename, "w:gz") as t:
        for n, data in members:
            info = tarfile.TarInfo(n)
            info.size = len(data.encode())
            t.addfile(info, io.BytesIO(data.encode()))


def test_an_sdist_needs_one_top_folder_and_one_pkg_info(tmp_path):
    dists = tmp_path / "dists"
    dists.mkdir()
    gpl = "Metadata-Version: 2.1\nName: gpl\nVersion: 1.0\nLicense-Expression: GPL-3.0-only\n"
    mit = "Metadata-Version: 2.1\nName: gpl\nVersion: 1.0\nLicense-Expression: MIT\n"
    sdist(dists, "gpl-1.0.tar.gz", [("PKG-INFO", gpl), ("setup.py", ""), ("gpl-1.0/PKG-INFO", gpl), ("zz/PKG-INFO", mit)])
    sdist(dists, "two-1.0.tar.gz", [("two-1.0/PKG-INFO", gpl), ("two-1.0/PKG-INFO", mit)])
    sdist(dists, "fine-1.0.tar.gz", [("fine-1.0/PKG-INFO", mit.replace("gpl", "fine")), ("fine-1.0/LICENSE", "MIT\n")])
    e = report_of(tmp_path, dists)
    assert e["gpl-1.0.tar.gz"]["license"] is None and "could not read" in e["gpl-1.0.tar.gz"]["note"]
    assert e["two-1.0.tar.gz"]["license"] is None and "could not read" in e["two-1.0.tar.gz"]["note"]
    assert e["fine"]["license"] == "MIT"


def test_a_wheel_with_two_metadata_files_is_unreadable(tmp_path):
    dists = tmp_path / "dists"
    dists.mkdir()
    path = wheel(dists, "dup", "1.0", ["License-Expression: GPL-3.0-only"])
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("dup-1.0.dist-info/METADATA", "Metadata-Version: 2.4\nName: dup\nVersion: 1.0\nLicense-Expression: MIT\n")
    e = report_of(tmp_path, dists)["dup-1.0-py3-none-any.whl"]
    assert e["license"] is None and "could not read" in e["note"]


def test_one_package_cannot_write_another_ones_licence(tmp_path):
    dists = tmp_path / "dists"
    dists.mkdir()
    wheel(dists, "victim", "1.0", ["License-Expression: MIT"], licence="victim text\n")
    path = wheel(dists, "attacker", "1.0", ["License-Expression: MIT"])
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("attacker-1.0.dist-info/licenses/../../victim-1.0/licenses/LICENSE", "replaced\n")
    sdist(dists, "posing-1.0.tar.gz", [("posing-1.0/PKG-INFO", "Metadata-Version: 2.1\nName: victim\nVersion: 1.0\n"
                                       "License-Expression: MIT\n"), ("posing-1.0/LICENSE", "replaced too\n")])
    e = report_of(tmp_path, dists)
    assert (tmp_path / "licenses" / "victim-1.0" / "licenses" / "LICENSE").read_text() == "victim text\n"
    assert "another package" in e["posing"]["note"] and e["posing"]["license"] is None


def test_the_write_check_stops_a_path_outside_the_package_folder(tmp_path):
    from qqrecipes.adapters import _vendor_python
    # The member filter already drops `..`; take it away to show the write check holds on its own.
    script = _vendor_python.SCRIPT.replace('if not parts[-1] or any(x in ("", ".", "..") for x in parts) or',
                                           "if not parts[-1] or")
    assert script != _vendor_python.SCRIPT
    dists = tmp_path / "dists"
    dists.mkdir()
    path = wheel(dists, "attacker", "1.0", ["License-Expression: MIT"])
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("attacker-1.0.dist-info/licenses/../../victim-1.0/LICENSE", "replaced\n")
    p = run_script(script, dists, tmp_path / "vendor.json", tmp_path / "licenses")
    assert p.returncode != 0 and "refusing to write" in p.stderr
    assert not (tmp_path / "licenses" / "victim-1.0").exists()


def test_a_corrupt_archive_is_listed(tmp_path):
    import gzip
    dists = tmp_path / "dists"
    dists.mkdir()
    sdist(dists, "bad-1.0.tar.gz", [("bad-1.0/PKG-INFO", "Name: bad\n")])
    data = (dists / "bad-1.0.tar.gz").read_bytes()
    (dists / "bad-1.0.tar.gz").write_bytes(data[:20] + b"\x00" * 40 + data[60:])
    e = report_of(tmp_path, dists)
    assert "could not read" in e["bad-1.0.tar.gz"]["note"]


@pytest.mark.parametrize("req, ok", [("setuptools (>=60)", True), ("setuptools===68.0", True),
                                      ("wheel; python_version >= '3'", True),
                                      ("wheel; --extra-index-url http://x", False), ("--pre", False),
                                      ("pkg @ https://x/p.whl", False)])
def test_build_requirement_forms(tmp_path, req, ok):
    from qqrecipes.adapters import _vendor_python
    dists = tmp_path / "dists"
    dists.mkdir()
    sdist(dists, "s-1.0.tar.gz", [("s-1.0/pyproject.toml", f"[build-system]\nrequires = [{json.dumps(req)}]\n")])
    assert (run_script(_vendor_python.BUILD_REQUIRES, dists, tmp_path / "r.txt").returncode == 0) is ok


def test_offline_fetch_plan_is_isolated_and_checked(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("QQ_VENDOR_DIR", str(tmp_path / "bundle"))
    m = loads((repo / "infra" / "repo.toml").read_text())
    (p,) = plan(m, "fetch", repo)
    names = [a.name for a in p.actions]
    assert names[-2:] == ["offline-check", "install"]
    assert dict(p.actions[-1].env)["PIP_CONFIG_FILE"] == "/dev/null" and dict(p.actions[-1].env)["PIP_FIND_LINKS"] == ""
    argv = p.actions[-1].argv
    assert "--no-cache-dir" in argv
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


def test_report_lists_what_a_wheel_carries_for_others(tmp_path):
    dists = tmp_path / "dists"
    dists.mkdir()
    path = wheel(dists, "carrier", "1.0", ["License-Expression: MIT"])
    sbom = {"bomFormat": "CycloneDX", "components": [{"name": "zlib", "licenses": [{"license": {"id": "Zlib"}}]},
                                                     {"name": "x", "licenses": [{"expression": "LGPL-2.1-only"}]}]}
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("carrier/_vendor/auto-2.2.2.dist-info/LICENSE", "GNU LESSER GENERAL PUBLIC LICENSE\n")
        z.writestr("carrier/_vendor/auto-2.2.2.dist-info/METADATA",
                   "Metadata-Version: 2.1\nName: auto\nVersion: 2.2.2\nLicense: LGPLv3\n")
        z.writestr("carrier/_lib.cpython-314-x86_64-linux-gnu.so", "elf")
        z.writestr("carrier.libs/libfoo.so.1.2", "elf")
        z.writestr("carrier-1.0.dist-info/sboms/bom.cdx.json", json.dumps(sbom))
    e = report_of(tmp_path, dists)["carrier"]
    assert e["license"] == "MIT"  # the top-level licence is unchanged
    assert e["nested_license_files"] == ["licenses/carrier-1.0/nested/carrier/_vendor/auto-2.2.2.dist-info/LICENSE"]
    assert (tmp_path / e["nested_license_files"][0]).read_text().startswith("GNU LESSER")
    assert e["nested_metadata"] == [{"path": "carrier/_vendor/auto-2.2.2.dist-info/METADATA", "name": "auto",
                                     "version": "2.2.2", "license_statements": [{"field": "License", "value": "LGPLv3"}]}]
    assert e["compiled"]["count"] == 2
    assert e["sbom"]["licenses"] == ["LGPL-2.1-only", "Zlib"] and len(e["sbom"]["files"]) == 1
