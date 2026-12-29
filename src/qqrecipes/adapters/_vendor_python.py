"""Scripts that `vendor` and offline `fetch` run with the target's own interpreter.

SCRIPT: `python -c SCRIPT DIST_DIR REPORT LICENCE_DIR` writes the licence report (JSON,
`qq-vendor/1`) for a folder of distributions (wheels and sdists). Per distribution: name, version,
its source (`index`, or `vcs` for a git dependency, which a mirror leaves out and a build fetches
from its own repo at the pinned commit), the licence as an SPDX expression when the metadata says it
plainly (License-Expression, else one `License ::` classifier), every licence statement as written
(`license_statements`), each file with its sha256, and the licence files copied under LICENCE_DIR.
A licence it cannot read is null, never guessed: the mirror leaves such a package out.

Only the distribution's own metadata counts: a wheel's top-level `<name>.dist-info/METADATA` and an
sdist's top-level `PKG-INFO`. Name and version must be plain (they name a folder), and nothing is
written outside LICENCE_DIR. A file it cannot read, or of a type it does not know, is listed with a
note and no licence.

BUILD_REQUIRES: the build requirements of every sdist, one per line, for `pip download`. An entry
that is not a plain requirement (an option, a URL) is refused.

OFFLINE_CHECK: refuses a requirements file that would download from anywhere but the bundle and a
git repo: a `--find-links` URL or a direct archive URL.
"""

SCRIPT = r'''
import email.parser, hashlib, json, os, re, sys, tarfile, zipfile
dist_dir, report, lic_dir = sys.argv[1:4]
lic_root = os.path.realpath(lic_dir)
CLASSIFIERS = {
    "MIT License": "MIT", "BSD License": None, "Apache Software License": "Apache-2.0",
    "ISC License (ISCL)": "ISC", "Python Software Foundation License": "PSF-2.0",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0", "The Unlicense (Unlicense)": "Unlicense",
    "Zero-Clause BSD (0BSD)": "0BSD", "zlib/libpng License": "Zlib",
    "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication": "CC0-1.0",
}
LICENCE_NAMES = ("license", "licence", "copying", "notice", "authors")
LICENCE_DIRS = ("licenses", "licences", "license", "licence")
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?")
VERSION = re.compile(r"[A-Za-z0-9!+_.-]{1,64}")
STATEMENT_MAX = 4000
SDISTS = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".zip")
def plain(value, pattern):
    return isinstance(value, str) and bool(pattern.fullmatch(value)) and ".." not in value
def spdx(meta):
    expr = (meta.get("License-Expression") or "").strip()
    if expr:
        return expr
    plain_licence = [v.strip() for v in meta.get_all("License") or [] if v.strip()]
    if len(plain_licence) == 1 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+-]*", plain_licence[0]) \
            and len(plain_licence[0]) <= 40:
        return plain_licence[0]  # an old `License:` field that is one bare identifier, such as "MIT"
    found = set()
    for c in meta.get_all("Classifier") or []:
        if c.startswith("License :: "):
            name = c.split(" :: ")[-1]
            if name in CLASSIFIERS and CLASSIFIERS[name]:
                found.add(CLASSIFIERS[name])
            else:
                return None  # a licence we do not map (BSD has several kinds): unknown, not guessed
    if len(found) == 1:
        return found.pop()
    # TODO(expert): classifiers do not say whether several are a choice or all apply (recipes #24).
    return " OR ".join(sorted(found)) if found else None
def statements(meta):
    # Every licence statement in the metadata, as written. A very long text is cut, and says so.
    out = []
    for field in ("License-Expression", "License"):
        for value in meta.get_all(field) or []:
            value = value.strip()
            if value:
                st = {"field": field, "value": value[:STATEMENT_MAX]}
                if len(value) > STATEMENT_MAX:
                    st["cut_at"] = STATEMENT_MAX
                out.append(st)
    for c in meta.get_all("Classifier") or []:
        if c.startswith("License :: "):
            out.append({"field": "Classifier", "value": c.strip()})
    return out
def is_licence(rel_parts):
    # A path inside the distribution's own top folder (or dist-info): a licence-like file at its
    # top, or any file under a licences folder.
    base = rel_parts[-1].lower()
    return base.startswith(LICENCE_NAMES) or any(p.lower() in LICENCE_DIRS for p in rel_parts[:-1])
def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
def name_from_file(f):
    stem = f
    for ext in (".whl",) + SDISTS:
        if stem.endswith(ext):
            stem = stem[:-len(ext)]
            break
    if f.endswith(".whl"):
        parts = stem.split("-")
        return (parts[0], parts[1]) if len(parts) >= 5 else (None, None)
    name, _, version = stem.rpartition("-")
    return name or None, version or None
def read_wheel(p):
    with zipfile.ZipFile(p) as z:
        names = z.namelist()
        metas = [n for n in names if len(n.split("/")) == 2 and n.split("/")[0].endswith(".dist-info")
                 and n.split("/")[1] == "METADATA"]
        if len(metas) != 1:
            raise ValueError(f"{len(metas)} top-level *.dist-info/METADATA files, expected 1")
        top = metas[0].split("/")[0]
        meta_text = z.read(metas[0]).decode("utf-8", "replace")
        licences = {}
        for n in names:
            parts = n.split("/")
            if parts[0] == top and len(parts) >= 2 and parts[-1] and n != metas[0] and is_licence(parts[1:]):
                licences["/".join(parts[1:])] = z.read(n)
        return meta_text, licences, False
def read_sdist(p, f):
    meta_text, licences, vcs = None, {}, False
    if f.endswith(".zip"):
        with zipfile.ZipFile(p) as z:
            vcs = any("/.git/" in n for n in z.namelist())  # pip packs a git dependency's checkout as a zip
            items = [(n, (lambda n=n: z.read(n))) for n in z.namelist() if not n.endswith("/")]
            return scan_sdist(items) + (vcs,)
    with tarfile.open(p) as t:
        items = [(m.name, (lambda m=m: t.extractfile(m).read())) for m in t.getmembers() if m.isfile()]
        return scan_sdist(items) + (False,)
def scan_sdist(items):
    meta_text, licences = None, {}
    for n, read in items:
        parts = n.split("/")
        if len(parts) < 2 or any(x in ("", ".", "..") for x in parts[1:]):
            continue
        if len(parts) == 2 and parts[1] == "PKG-INFO":
            meta_text = read().decode("utf-8", "replace")
        elif len(parts) <= 4 and is_licence(parts[1:]):
            licences["/".join(parts[1:])] = read()
    return meta_text, licences
def inside(path):
    real = os.path.realpath(path)
    return real == lic_root or real.startswith(lic_root + os.sep)
os.makedirs(lic_dir, exist_ok=True)
entries = []
for f in sorted(os.listdir(dist_dir)):
    p = os.path.join(dist_dir, f)
    rel_file = os.path.relpath(p, os.path.dirname(report))
    base = {"files": [rel_file], "sha256": {rel_file: sha256(p)}, "license_files": [],
            "license_statements": [], "license": None, "source": "index"}
    if not (f.endswith(".whl") or f.endswith(SDISTS)):
        entries.append({**base, "name": f, "version": None, "note": "unsupported file type; not read"})
        continue
    try:
        if f.endswith(".whl"):
            meta_text, licences, vcs = read_wheel(p)
        else:
            meta_text, licences, vcs = read_sdist(p, f)
    except (OSError, ValueError, zipfile.BadZipFile, tarfile.TarError, EOFError) as e:
        entries.append({**base, "name": f, "version": None, "note": f"could not read: {e}"})
        continue
    meta = email.parser.Parser().parsestr(meta_text or "")
    name, version = meta.get("Name"), meta.get("Version")
    if not (plain(name, NAME) and plain(version, VERSION)):
        name, version = name_from_file(f)
        if not (plain(name, NAME) and plain(version, VERSION)):
            entries.append({**base, "name": f, "version": None,
                            "note": "name or version is not plain; licence files not copied"})
            continue
        meta_text = meta_text if vcs else None  # metadata naming another package is not trusted
        if not vcs:
            entries.append({**base, "name": name, "version": version,
                            "note": "its metadata names another package or none; licence not read"})
            continue
    dest = os.path.join(lic_dir, f"{name}-{version}")
    copied = []
    for rel, data in sorted(licences.items()):
        out = os.path.join(dest, *rel.split("/"))
        if not inside(out):
            raise SystemExit(f"qq: refusing to write {out!r}: outside {lic_dir}")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as h:
            h.write(data)
        rel_out = os.path.relpath(out, os.path.dirname(report))
        copied.append(rel_out)
        base["sha256"][rel_out] = hashlib.sha256(data).hexdigest()
    entries.append({**base, "name": name, "version": version, "source": "vcs" if vcs else "index",
                    "license": spdx(meta) if meta_text else None,
                    "license_statements": statements(meta) if meta_text else [],
                    "license_files": copied})
with open(report, "w") as h:
    json.dump({"schema": "qq-vendor/1", "packages": entries}, h, indent=2, sort_keys=True)
print(f"qq: {len(entries)} distributions, {sum(e['license'] is None for e in entries)} with no readable licence")
'''


# The build requirements of every source distribution in DIST_DIR (pyproject.toml's
# [build-system] requires, or setuptools when it has none), one per line in OUT, so vendor can
# download them too: installing an sdist offline builds it, and that needs its backend. Only plain
# requirements pass: an entry that is an option or names a URL is refused.
BUILD_REQUIRES = r'''
import os, re, sys, tarfile, tomllib, zipfile
dist_dir, out = sys.argv[1:3]
PLAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,\s-]*\])?\s*([<>=!~]=?\s*[A-Za-z0-9.*+!_-]+\s*(,\s*[<>=!~]=?\s*[A-Za-z0-9.*+!_-]+\s*)*)?(;[^\n\r]*)?")
reqs, bad = set(), []
for f in sorted(os.listdir(dist_dir)):
    p = os.path.join(dist_dir, f)
    text = None
    if f.endswith((".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        with tarfile.open(p) as t:
            for m in t.getmembers():
                if m.isfile() and len(m.name.split("/")) == 2 and m.name.endswith("/pyproject.toml"):
                    text = t.extractfile(m).read().decode("utf-8", "replace")
    elif f.endswith(".zip"):
        with zipfile.ZipFile(p) as z:
            for n in z.namelist():
                if len(n.split("/")) == 2 and n.endswith("/pyproject.toml"):
                    text = z.read(n).decode("utf-8", "replace")
    else:
        continue
    try:
        found = tomllib.loads(text).get("build-system", {}).get("requires") if text else None
    except tomllib.TOMLDecodeError:
        found = None
    for r in (found if isinstance(found, list) and found else ["setuptools>=40.8.0", "wheel"]):
        if isinstance(r, str) and PLAIN.fullmatch(r.strip()) and "://" not in r:
            reqs.add(r.strip())
        else:
            bad.append(f"{f}: {r!r}")
if bad:
    sys.exit("qq: build requirements that are not plain requirements (an option or a URL), refused:\n  "
             + "\n  ".join(bad))
with open(out, "w") as h:
    h.write("".join(r + "\n" for r in sorted(reqs)))
print(f"qq: {len(reqs)} build requirements for source distributions")
'''


# Offline fetch installs from the bundle alone, so a requirements file (and the files it includes)
# may not name another place to download from: a --find-links URL or a direct archive URL. A git
# URL is allowed: a git dependency is never mirrored and is fetched from its repo.
OFFLINE_CHECK = r'''
import os, re, sys
URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
bad, seen = [], set()
def check(path):
    path = os.path.realpath(path)
    if path in seen:
        return
    seen.add(path)
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split(" #", 1)[0].strip()
            if not line or line.startswith("#"):
                continue
            words = line.replace("=", " ", 1).split() if line.startswith("-") else [line]
            opt = words[0]
            if opt in ("-r", "--requirement", "-c", "--constraint") and len(words) > 1:
                check(os.path.join(os.path.dirname(path), words[1]))
            elif opt in ("-f", "--find-links") and len(words) > 1 and URL.match(words[1]) \
                    and not words[1].lower().startswith("file:"):
                bad.append(f"{path}: {line}")
            elif not line.startswith("-"):
                url = line.split("@", 1)[1].strip() if " @ " in line or "@ " in line else line
                if URL.match(url) and not url.lower().startswith(("git+", "file:")):
                    bad.append(f"{path}: {line}")
check(sys.argv[1])
if bad:
    sys.exit("qq: offline fetch installs only from the bundle (and git repos); these lines would download"
             " from elsewhere:\n  " + "\n  ".join(bad))
print("qq: requirements name no other download source")
'''

# Empties a folder (made if missing), so a second vendor into the same {out} reports only this run.
CLEAN = r'''
import os, shutil, sys
for d in sys.argv[1:]:
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
'''
