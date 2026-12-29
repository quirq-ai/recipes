import sys
from pathlib import Path

import pytest
from xml.etree import ElementTree as ET

from qqrecipes import runner
from qqrecipes.contract import Action

DIGEST = "sha256:" + "0" * 64


def act(argv, **kw):
    return Action(target="t", capability="test", name="n", argv=tuple(argv), input_root_digest=DIGEST, **kw)


def test_passing_action_gets_a_synthesized_junit_case(tmp_path):
    env = runner.Env(repo=tmp_path, out=tmp_path / "out")
    r = runner.run(act(["sh", "-c", "mkdir -p o && echo hi > o/f"], outputs=("o",)), env)
    assert r.ok and r.output_digests["o"].startswith("sha256:")
    case = ET.parse(r.junit).getroot().find("testcase")
    assert case.get("name") == "test:n" and case.find("failure") is None


def test_failing_action_records_failure_and_log_tail(tmp_path):
    env = runner.Env(repo=tmp_path, out=tmp_path / "out")
    r = runner.run(act(["sh", "-c", "echo boom; exit 3"]), env)
    assert r.exit_code == 3
    failure = ET.parse(r.junit).getroot().find("testcase/failure")
    assert failure.get("message") == "exit code 3" and "boom" in failure.text


def test_native_junit_is_kept(tmp_path):
    env = runner.Env(repo=tmp_path, out=tmp_path / "out")
    xml = '<testsuite tests="1"><testcase name="real"/></testsuite>'
    r = runner.run(act(["sh", "-c", f"mkdir -p \"$OUT\" && echo '{xml}' > \"$OUT/j.xml\""],
                       env=(("OUT", "{out}"),), junit="{out}/j.xml"), env)
    assert r.ok and r.junit.name == "j.xml"


def test_nonzero_exit_without_failures_in_native_junit_is_still_a_failure(tmp_path):
    env = runner.Env(repo=tmp_path, out=tmp_path / "out")
    r = runner.run(act(["sh", "-c", "mkdir -p \"$OUT\"; echo '<testsuite/>' > \"$OUT/j.xml\"; exit 2"],
                       env=(("OUT", "{out}"),), junit="{out}/j.xml"), env)
    assert ET.parse(r.junit).getroot().find("testcase/failure") is not None


def test_missing_command_and_timeout(tmp_path):
    env = runner.Env(repo=tmp_path, out=tmp_path / "out")
    assert runner.run(act(["qq-no-such-command"]), env).exit_code == 127
    assert runner.run(act(["sleep", "5"], timeout_s=1), env).exit_code == 124


def test_toolchain_placeholder(tmp_path):
    ambient = runner.Env(repo=tmp_path, out=tmp_path)
    assert ambient.resolve("{toolchain:sh}sh", "t") == "sh"
    pinned = runner.Env(repo=tmp_path, out=tmp_path, toolchains={"sh": tmp_path / "tc"})
    assert pinned.resolve("{toolchain:sh}sh", "t") == f"{(tmp_path / 'tc').resolve()}/bin/sh"
    assert pinned.resolve("{nothing}", "t") == "{nothing}"


def test_stale_junit_is_never_reported(tmp_path):
    env = runner.Env(repo=tmp_path, out=tmp_path / "out")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "j.xml").write_text('<testsuite><testcase name="old"><failure/></testcase></testsuite>')
    r = runner.run(act(["true"], junit="j.xml"), env)
    assert r.ok and r.junit.name != "j.xml"
    assert not (tmp_path / "out" / "j.xml").exists()


def test_relative_junit_is_under_out(tmp_path):
    env = runner.Env(repo=tmp_path, out=tmp_path / "out")
    r = runner.run(act(["sh", "-c", "mkdir -p \"$OUT\" && echo '<testsuite/>' > \"$OUT/r.xml\""],
                       env=(("OUT", "{out}"),), junit="r.xml"), env)
    assert r.junit == (tmp_path / "out" / "r.xml").resolve()


def test_adapter_placeholder_needs_a_package_adapter(tmp_path):
    env = runner.Env(repo=tmp_path, out=tmp_path)
    try:
        env.resolve("{adapter}/x", "t")
    except ValueError as e:
        assert "not a package" in str(e)
    else:
        raise AssertionError("expected ValueError")


def test_ambient_qq_settings_do_not_reach_the_command(tmp_path, monkeypatch):
    monkeypatch.setenv("QQ_PROPERTY_EXAMPLES", "7")
    show = [sys.executable, "-c", "import os, sys; sys.exit(os.environ.get('QQ_PROPERTY_EXAMPLES', 'unset') != 'unset')"]
    assert runner.run(act(show), runner.Env(repo=tmp_path, out=tmp_path / "out")).ok
    keyed = act(show, env=(("QQ_PROPERTY_EXAMPLES", "7"),))
    assert not runner.run(keyed, runner.Env(repo=tmp_path, out=tmp_path / "out")).ok


def test_a_run_on_the_tool_from_path_is_not_cacheable(tmp_path):
    a = act([sys.executable, "-c", "pass"], toolchains=(("py", "{pin}"),))
    assert not runner.run(a, runner.Env(repo=tmp_path, out=tmp_path / "out")).cacheable
    pinned = runner.Env(repo=tmp_path, out=tmp_path / "out", toolchains={"py": tmp_path})
    assert runner.run(a, pinned).cacheable


def test_an_output_may_name_the_out_folder(tmp_path):
    env = runner.Env(repo=tmp_path / "repo", out=tmp_path / "out")
    (tmp_path / "repo").mkdir()
    r = runner.run(act(["sh", "-c", "mkdir -p \"$0\" && echo d > \"$0/x.digest\"", "{out}/img"],
                       outputs=("{out}/img/x.digest",)), env)
    assert r.ok and r.output_digests["{out}/img/x.digest"].startswith("sha256:")


# A command that starts a grandchild, as a helper running docker does. The grandchild notes the
# SIGTERM it gets, then exits.
GRANDCHILD = r"""
import os, signal, subprocess, sys, time
marker = sys.argv[1]
child = subprocess.Popen([sys.executable, "-c", '''
import signal, sys, time
def on_term(*_):
    open(sys.argv[1], "w").write("term")
    sys.exit(0)
signal.signal(signal.SIGTERM, on_term)
open(sys.argv[1] + ".pid", "w").write(str(__import__("os").getpid()))
time.sleep(120)
''', marker])
child.wait()
"""


def _alive(pid: int) -> bool:
    try:
        import os
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().split()[2] == "Z")


def _gone(pid: int, seconds: float = 5) -> bool:
    import time
    deadline = time.monotonic() + seconds  # a killed process takes a moment to finish exiting
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _alive(pid)


def _wait_for(path: Path, seconds: float = 20) -> None:
    import time
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)


def test_a_timeout_stops_the_whole_process_group(tmp_path):
    marker = tmp_path / "marker"
    env = runner.Env(repo=tmp_path, out=tmp_path / "out")
    r = runner.run(act([sys.executable, "-c", GRANDCHILD, str(marker)], timeout_s=2), env)
    assert r.exit_code == 124
    assert marker.read_text() == "term"  # the grandchild was asked to stop, not just orphaned
    assert _gone(int((tmp_path / "marker.pid").read_text()))


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT", "SIGHUP", "SIGQUIT"])
def test_a_cancel_stops_the_whole_process_group(tmp_path, sig):
    import os
    import signal
    import subprocess
    import textwrap
    marker = tmp_path / "marker"
    # The CLI's own handling: SIGTERM raises SystemExit, SIGINT KeyboardInterrupt.
    driver = textwrap.dedent(f"""
        import signal, sys
        from pathlib import Path
        from qqrecipes import runner
        from qqrecipes.contract import Action
        from qqrecipes import cli
        for s in cli.CANCEL_SIGNALS:  # as `qqrecipes execute` sets them
            signal.signal(s, cli._cancelled)
        a = Action(target="t", capability="build", name="n", input_root_digest="sha256:" + "0" * 64,
                   argv=(sys.executable, "-c", {GRANDCHILD!r}, {str(marker)!r}))
        runner.run(a, runner.Env(repo=Path({str(tmp_path)!r}), out=Path({str(tmp_path / 'out')!r})))
    """)
    proc = subprocess.Popen([sys.executable, "-c", driver])
    _wait_for(tmp_path / "marker.pid")
    grandchild = int((tmp_path / "marker.pid").read_text())
    proc.send_signal(getattr(signal, sig))  # only the runner's process, as CI or a terminal does
    proc.wait(timeout=30)
    assert marker.read_text() == "term"
    assert _gone(grandchild)
    del os


# A command that ignores TERM and INT, so only the SIGKILL stops it.
STUBBORN = r"""
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.signal(signal.SIGINT, signal.SIG_IGN)
open(sys.argv[1], "w").write(str(os.getpid()))
time.sleep(120)
"""


@pytest.mark.parametrize("first, second", [("SIGTERM", "SIGTERM"), ("SIGINT", "SIGTERM"), ("SIGTERM", "SIGHUP")])
def test_a_second_signal_during_the_grace_period_kills_at_once(tmp_path, first, second):
    import signal
    import subprocess
    import textwrap
    import time
    pidfile = tmp_path / "pid"
    driver = textwrap.dedent(f"""
        import signal, sys
        from pathlib import Path
        from qqrecipes import cli, runner
        from qqrecipes.contract import Action
        for s in cli.CANCEL_SIGNALS:
            signal.signal(s, cli._cancelled)
        a = Action(target="t", capability="build", name="n", input_root_digest="sha256:" + "0" * 64,
                   argv=(sys.executable, "-c", {STUBBORN!r}, {str(pidfile)!r}))
        runner.run(a, runner.Env(repo=Path({str(tmp_path)!r}), out=Path({str(tmp_path / 'out')!r})))
    """)
    proc = subprocess.Popen([sys.executable, "-c", driver])
    _wait_for(pidfile)
    action = int(pidfile.read_text())
    proc.send_signal(getattr(signal, first))
    time.sleep(1.5)
    assert _alive(action)  # still inside the grace period
    started = time.monotonic()
    proc.send_signal(getattr(signal, second))
    proc.wait(timeout=15)
    assert time.monotonic() - started < 10  # not the rest of the 20 s grace
    assert _gone(action)
