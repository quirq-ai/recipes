"""The installed package carries every file an adapter runs from {adapter}/ (presubmit installs
with -e, which would hide a file the wheel leaves out)."""
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADAPTERS = ROOT / "src" / "qqrecipes" / "adapters"


def referenced() -> set[str]:
    names = set()
    for module in ADAPTERS.glob("*/__init__.py"):
        for name in re.findall(r"\{adapter\}/([A-Za-z0-9_.-]+)", module.read_text()):
            names.add(f"qqrecipes/adapters/{module.parent.name}/{name}")
    return names


def test_the_wheel_holds_every_adapter_helper(tmp_path):
    wanted = referenced()
    assert "qqrecipes/adapters/container_image/qq_container.py" in wanted
    # Build from a clean copy: setuptools reuses a build/ folder left in the tree.
    src = tmp_path / "src"
    shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", ".qq", "build", "*.egg-info", "__pycache__"))
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--quiet", "--no-deps",
                    "-w", str(tmp_path / "dist"), str(src)], check=True)
    (wheel,) = (tmp_path / "dist").glob("qqrecipes-*.whl")
    with zipfile.ZipFile(wheel) as z:
        missing = wanted - set(z.namelist())
    assert not missing, f"left out of the wheel (add them to package-data in pyproject.toml): {sorted(missing)}"
