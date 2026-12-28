import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from qqsync.manifest import loads

from qqrecipes import loader
from qqrecipes.contract import ContractError, State
from qqrecipes.plan import plan

ADAPTER_DIR = Path(loader.adapter_dir(loader.load("static-docs")))
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def manifest(params="", srcs='["**/*.html"]'):
    return loads(textwrap.dedent(f"""\
        schema = "quirq-repo/1"
        [qq]
        version = "0.1.0"
        [toolchains.node]
        version = "24"
        source = "https://example.invalid/node.tar"
        digest = "sha256:{'1' * 64}"
        [[targets]]
        name = "site"
        kind = "static-docs"
        srcs = {srcs}
        {params}
        """))


def build_actions(repo, params="", **kw):
    plans = plan(manifest(params, **kw), "build", repo)
    return next(p for p in plans if p.capability == "build").actions


def npm_repo(tmp_path, scripts=None, lock=True):
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "index.md").write_text("# Hi\n")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts if scripts is not None
                                                       else {"build": "astro build"}}))
    if lock:
        (tmp_path / "package-lock.json").write_text("{}")
    return tmp_path


def test_capabilities_match_kinds_toml():
    adapter = loader.load("static-docs")
    caps = adapter.capabilities()
    assert {c for c, s in caps.items() if s is State.IMPLEMENTED} == {"build", "deploy"}
    assert caps["package"] is State.MISSING and caps["test"] is State.MISSING
    assert adapter.toolchain is None  # kinds.toml names no toolchain for static-docs


def test_npm_site_installs_builds_then_checks_links(tmp_path):
    acts = build_actions(npm_repo(tmp_path), srcs='["src/**", "package.json", "package-lock.json"]')
    assert [a.name for a in acts] == ["install", "build", "links"]
    assert acts[0].argv == ("{toolchain:node}npm", "ci", "--no-audit", "--no-fund", "--ignore-scripts")
    assert not acts[0].cacheable
    assert acts[1].argv == ("{toolchain:node}npm", "run", "build") and acts[1].outputs == ("dist",)
    links = acts[2]
    assert links.argv == ("{toolchain:node}node", "{adapter}/qq_linkcheck.mjs", "dist",
                          "{out}/junit/site.links.xml", "/")
    assert links.junit == "{out}/junit/site.links.xml"
    assert not links.cacheable  # it reads the build's output, which the input root does not cover
    assert all(dict(a.toolchains).keys() == {"node"} for a in acts)


def test_plain_site_is_only_link_checked_and_cacheable(tmp_path):
    (tmp_path / "index.html").write_text("<a href='a.html'>a</a>")
    (tmp_path / "a.html").write_text("ok")
    acts = build_actions(tmp_path)
    assert [a.name for a in acts] == ["links"]
    assert acts[0].argv[2] == "." and acts[0].cacheable


def test_params_site_base_and_dir(tmp_path):
    (tmp_path / "docs").mkdir()
    npm_repo(tmp_path / "docs")
    acts = build_actions(tmp_path, 'params = { dir = "docs", site = "out", base = "/wiki" }',
                         srcs='["docs/**"]')
    assert {a.workdir for a in acts} == {"docs"}
    assert acts[-1].argv[2:] == ("out", "{out}/junit/site.links.xml", "/wiki/")


@pytest.mark.parametrize("params,needle", [
    ('params = { builder = "make" }', "params.builder"),
    ('params = { site = "../elsewhere" }', "inside the repo"),
    ('params = { site = "/abs" }', "inside the repo"),
    ('params = { dir = "missing" }', "no directory"),
    ('params = { base = "//host" }', "params.base"),
    ('params = { colour = "blue" }', "unknown params"),
])
def test_bad_params_are_contract_errors(tmp_path, params, needle):
    (tmp_path / "index.html").write_text("x")
    with pytest.raises(ContractError, match=needle):
        build_actions(tmp_path, params)


def test_npm_needs_a_lockfile_and_a_build_script(tmp_path):
    with pytest.raises(ContractError, match="package-lock.json"):
        npm_repo(tmp_path / "a", lock=False)
        build_actions(tmp_path, 'params = { dir = "a" }', srcs='["a/src/**"]')
    with pytest.raises(ContractError, match="no `build` script"):
        npm_repo(tmp_path / "b", scripts={})
        build_actions(tmp_path, 'params = { dir = "b" }', srcs='["b/src/**"]')


def test_deploy_serves_the_site(tmp_path):
    (tmp_path / "index.html").write_text("x")
    plans = plan(manifest('params = { base = "/docs", probes = ["/docs/", "/docs/a"] }'), "deploy", tmp_path)
    serve = next(p for p in plans if p.capability == "deploy").actions[0]
    assert serve.argv == ("{toolchain:node}node", "{adapter}/qq_serve.mjs", ".", "{port}", "/docs/")
    assert serve.service.ready_path == "/docs/" and serve.service.probes == ("/docs/", "/docs/a")
    assert not serve.cacheable


def linkcheck(site: Path, out: Path, base="/"):
    junit = out / "links.xml"
    proc = subprocess.run(["node", str(ADAPTER_DIR / "qq_linkcheck.mjs"), str(site), str(junit), base],
                          capture_output=True, text=True, timeout=60)
    return proc, junit


def write(root: Path, files: dict):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


@needs_node
def test_linkcheck_passes_a_good_site(tmp_path):
    site = tmp_path / "site"
    write(site, {
        "index.html": textwrap.dedent("""\
            <link rel="stylesheet" href="/a.css"><a href="guide/">g</a><a href="guide/#x">g</a>
            <a href="page">extensionless</a><img src='img.png'><a href=about.html>a</a>
            <a href="https://example.invalid/missing">ext</a><a href="//cdn.invalid/x">cdn</a>
            <a href="mailto:x@y">m</a><a href="#top">top</a><a href="?q=1">q</a>
            <script>const u = '<a href="nowhere.html">';</script><!-- <a href="gone.html"> -->
            <p>text that says href="not-a-link"</p><a href="a%20b.html">space</a>
            <a href="x.html?v=1&amp;w=2">entity</a>"""),
        "guide/index.html": "<a href='../index.html'>up</a>",
        "page.html": "x", "a.css": "", "img.png": "", "about.html": "", "a b.html": "", "x.html": "",
        "data.md": "[a stray](nowhere.md)",  # a built site's Markdown is data, not a page
    })
    proc, junit = linkcheck(site, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "0 broken" in proc.stdout and 'failures="0"' in junit.read_text()


@needs_node
def test_linkcheck_fails_broken_links_and_escapes(tmp_path):
    site = tmp_path / "site"
    write(site, {
        "index.html": '<a href="missing.html">x</a><a href="../outside.html">y</a><a href="/docs/a.html">z</a>',
        "a.html": "",
    })
    (tmp_path / "outside.html").write_text("")
    proc, junit = linkcheck(site, tmp_path, base="/")
    assert proc.returncode == 1
    assert "broken: index.html -> missing.html" in proc.stdout
    assert "broken: index.html -> ../outside.html" in proc.stdout  # never leaves the site
    assert "/docs/a.html" in proc.stdout
    report = junit.read_text()
    assert 'name="index.html"' in report and "3 broken" in report


@needs_node
def test_linkcheck_base_and_markdown_folders(tmp_path):
    site = tmp_path / "site"
    write(site, {"index.html": '<a href="/wiki/a/">a</a><a href="/other/">b</a>', "a/index.html": ""})
    proc, _ = linkcheck(site, tmp_path, base="/wiki")
    assert proc.returncode == 1 and "-> /other/" in proc.stdout and "/wiki/a/" not in proc.stdout
    md = tmp_path / "md"
    write(md, {"README.md": "[ok](guide.md) [dir](sub) [bad](nope.md)\n```\n[code](skip.md)\n```\n`[x](y.md)`",
               "guide.md": "", "sub/README.md": ""})
    proc, _ = linkcheck(md, tmp_path)
    assert proc.returncode == 1 and "-> nope.md" in proc.stdout
    assert "skip.md" not in proc.stdout and "y.md" not in proc.stdout


@needs_node
def test_linkcheck_missing_site_says_build_first(tmp_path):
    proc, _ = linkcheck(tmp_path / "nope", tmp_path)
    assert proc.returncode == 1 and "build it first" in proc.stderr


@needs_node
def test_example_builds_and_deploys(tmp_path):
    from qqrecipes.cli import main
    example = Path(__file__).resolve().parents[1] / "examples" / "static-docs"
    assert main(["execute", "build", "--repo", str(example), "--out", str(tmp_path / "b")]) == 0
    assert main(["execute", "deploy", "--repo", str(example), "--out", str(tmp_path / "d")]) == 0
    deployment = json.loads((tmp_path / "d" / "results.json").read_text())[-1]["deployment"]
    assert [p["path"] for p in deployment["probes"]] == ["/", "/guide/", "/assets/site.css"]
