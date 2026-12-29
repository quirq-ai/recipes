import json
from pathlib import Path

from qqrecipes import cli, loader


def use_fake(monkeypatch):
    monkeypatch.setattr(loader, "PACKAGE", "fake_adapters")


def test_execute_runs_the_goal_and_writes_results(repo, monkeypatch, capsys):
    use_fake(monkeypatch)
    assert cli.main(["execute", "build", "--repo", str(repo), "--target", "app"]) == 0
    records = json.loads((repo / ".qq/out/results.json").read_text())
    builds = [r for r in records if r.get("capability") == "build"]
    assert [r["target"] for r in builds] == ["lib", "app"]
    assert builds[0]["output_digests"]["out"].startswith("sha256:")


def test_execute_fails_on_a_failing_test(repo, monkeypatch, capsys):
    use_fake(monkeypatch)
    text = (repo / "infra/repo.toml").read_text().replace(
        'srcs = ["a.txt"]', 'srcs = ["a.txt"]\nparams = { test = "exit 1" }')
    (repo / "infra/repo.toml").write_text(text)
    assert cli.main(["execute", "test", "--repo", str(repo)]) == 1
    assert "FAIL app test:check" in capsys.readouterr().out


def test_plan_json_shows_declared_missing(repo, monkeypatch, capsys):
    use_fake(monkeypatch)
    assert cli.main(["plan", "test", "--repo", str(repo), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {"target": "docs", "capability": "test", "state": "missing"}.items() <= next(
        r for r in rows if r["target"] == "docs" and r["capability"] == "test").items()


def test_bad_manifest_is_a_clear_error(tmp_path, capsys):
    (tmp_path / "infra").mkdir()
    (tmp_path / "infra/repo.toml").write_text('schema = "nope"\n')
    assert cli.main(["plan", "build", "--repo", str(tmp_path)]) == 1
    assert "qqrecipes:" in capsys.readouterr().err


def test_check_kinds(monkeypatch):
    use_fake(monkeypatch)
    cfg = {"kind": [
        {"name": "shell-tool", "phase": "year-one", "capabilities": ["fetch", "build", "test", "run"],
         "toolchain": "sh"},
        {"name": "docs-only", "phase": "year-one", "capabilities": ["build", "deploy"]},
        {"name": "later-kind", "phase": "later", "capabilities": ["build"]},
    ]}
    monkeypatch.setattr(loader, "available", lambda package=None: ["docs-only", "shell-tool"])
    problems, notes = cli.check_kinds(cfg)
    assert notes == ["later-kind (later): no adapter yet"]
    assert len(problems) == 1 and problems[0].startswith("docs-only:")


import subprocess

import pytest


@pytest.mark.parametrize("out, message", [(".", "is or contains the repo"), ("..", "is or contains the repo"),
                                          ("lib", "holds files git tracks")])
def test_execute_refuses_an_output_folder_before_writing_to_it(repo, monkeypatch, capsys, out, message):
    use_fake(monkeypatch)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    before = sorted(p.relative_to(repo.parent) for p in repo.parent.rglob("*") if ".git" not in p.parts)
    assert cli.main(["execute", "build", "--repo", str(repo), "--out", str(repo / out)]) != 0
    assert message in capsys.readouterr().err
    after = sorted(p.relative_to(repo.parent) for p in repo.parent.rglob("*") if ".git" not in p.parts)
    assert after == before  # no logs, junit or results.json written anywhere


def test_execute_accepts_an_untracked_output_folder(repo, monkeypatch):
    use_fake(monkeypatch)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    assert cli.main(["execute", "build", "--repo", str(repo), "--out", str(repo / "results"),
                     "--target", "app"]) == 0
    assert (repo / "results" / "results.json").exists()


def test_execute_keeps_an_ignored_hangup_as_nohup_sets_it(repo, monkeypatch):
    import signal
    use_fake(monkeypatch)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    assert cli.main(["execute", "build", "--repo", str(repo), "--target", "app"]) == 0
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) is cli._cancelled


def test_nohup_qqrecipes_survives_a_hangup(repo, tmp_path):
    import signal
    import sys
    import textwrap
    import time
    # The build sleeps, then writes its output; a HUP to qqrecipes (a closed terminal) must not stop it.
    text = (repo / "infra/repo.toml").read_text().replace(
        'srcs = ["a.txt"]', 'srcs = ["a.txt"]\nparams = { build = "sleep 2 && echo ok > built" }')
    (repo / "infra/repo.toml").write_text(text)
    driver = textwrap.dedent(f"""
        import signal, sys
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # what nohup does before it starts the program
        sys.path.insert(0, {str(Path(__file__).parent)!r})
        from qqrecipes import cli, loader
        loader.PACKAGE = "fake_adapters"
        sys.exit(cli.main(["execute", "build", "--repo", {str(repo)!r}, "--target", "app"]))
    """)
    proc = subprocess.Popen([sys.executable, "-c", driver])
    time.sleep(1.0)
    proc.send_signal(signal.SIGHUP)
    assert proc.wait(timeout=30) == 0
    assert (repo / "built").read_text() == "ok\n"


def test_execute_reads_the_output_folder_name_literally(repo, monkeypatch):
    use_fake(monkeypatch)
    (repo / "results.txt").write_text("tracked\n")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    assert cli.main(["execute", "build", "--repo", str(repo), "--out", str(repo / "res*"), "--target", "app"]) == 0
