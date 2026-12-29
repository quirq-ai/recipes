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
        licences, extra = {}, new_extra()
        for n in names:
            parts = n.split("/")
            if not parts[-1] or any(x in ("", ".", "..") for x in parts) or n == metas[0]:
                continue
            if parts[0] == top and len(parts) >= 2:
                if len(parts) >= 3 and parts[1] == "sboms":
                    extra["sboms"]["/".join(parts[1:])] = z.read(n)
                elif is_licence(parts[1:]):
                    licences["/".join(parts[1:])] = z.read(n)
            else:
                note_inner(extra, parts, lambda n=n: z.read(n))
        return meta_text, licences, False, extra
COMPILED = re.compile(r"\.(so(\.[0-9.]+)?|pyd|dylib|dll)$", re.I)
def new_extra():
    return {"nested_licences": {}, "nested_metadata": [], "sboms": {}, "compiled": []}
def note_inner(extra, parts, read):
    # What a distribution carries for other projects: their licence files and metadata (vendored
    # packages) and compiled libraries, so a reviewer can see what the top-level licence does not say.
    path = "/".join(parts)
    if COMPILED.search(parts[-1]):
        extra["compiled"].append(path)
    elif parts[-1] in ("METADATA", "PKG-INFO") and len(parts) >= 2:
        meta = email.parser.Parser().parsestr(read().decode("utf-8", "replace"))
        extra["nested_metadata"].append({"path": path, "name": meta.get("Name"), "version": meta.get("Version"),
                                         "license_statements": statements(meta)})
    elif is_licence(parts[1:] if len(parts) > 1 else parts):
        extra["nested_licences"][path] = read()
def sbom_licences(data):
    # Licence ids and names an SBOM (CycloneDX or SPDX JSON) states, as written.
    found = set()
    try:
        doc = json.loads(data)
    except ValueError:
        return ["(unreadable SBOM)"]
    def licences_of(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k in ("licenseConcluded", "licenseDeclared") and isinstance(v, str):
                    found.add(v)
                elif k == "licenses" and isinstance(v, list):
                    for item in v:
                        lic = item.get("license", item) if isinstance(item, dict) else {}
                        for key in ("id", "name", "expression"):
                            if isinstance(lic, dict) and isinstance(lic.get(key), str):
                                found.add(lic[key])
                        if isinstance(item, dict) and isinstance(item.get("expression"), str):
                            found.add(item["expression"])
                else:
                    licences_of(v)
        elif isinstance(x, list):
            for v in x:
                licences_of(v)
    licences_of(doc)
    return sorted(found)
def read_sdist(p, f):
    meta_text, licences, vcs = None, {}, False
    if f.endswith(".zip"):
        with zipfile.ZipFile(p) as z:
            vcs = any("/.git/" in n for n in z.namelist())  # pip packs a git dependency's checkout as a zip
            items = [(n, (lambda n=n: z.read(n))) for n in z.namelist() if not n.endswith("/")]
            meta_text, licences, extra = scan_sdist(items)
            return meta_text, licences, vcs, extra
    with tarfile.open(p) as t:
        items = [(m.name, (lambda m=m: t.extractfile(m).read())) for m in t.getmembers() if m.isfile()]
        meta_text, licences, extra = scan_sdist(items)
        return meta_text, licences, False, extra
def scan_sdist(items):
    # Exactly one top folder, and at most one PKG-INFO directly in it: anything else is unreadable.
    tops = {n.split("/")[0] for n, _ in items}
    if len(tops) != 1 or any(len(n.split("/")) < 2 for n, _ in items):
        raise ValueError(f"{len(tops)} top-level folders or files at the top, expected one folder")
    infos = [read for n, read in items if n.count("/") == 1 and n.endswith("/PKG-INFO")]
    if len(infos) > 1:
        raise ValueError(f"{len(infos)} PKG-INFO files, expected one")
    meta_text = infos[0]().decode("utf-8", "replace") if infos else None
    licences, extra = {}, new_extra()
    for n, read in items:
        parts = n.split("/")
        if any(x in ("", ".", "..") for x in parts[1:]) or n.count("/") == 1 and n.endswith("/PKG-INFO"):
            continue
        if 2 <= len(parts) <= 4 and is_licence(parts[1:]):
            licences["/".join(parts[1:])] = read()
        elif len(parts) > 2:
            note_inner(extra, parts[1:], read)
    return meta_text, licences, extra
def inside(path, folder):
    real, root = os.path.realpath(path), os.path.realpath(folder)
    return real.startswith(root + os.sep)
def same_name(a, b):
    return re.sub(r"[-_.]+", "-", a or "").lower() == re.sub(r"[-_.]+", "-", b or "").lower()
def same_version(a, b):
    try:
        from pip._vendor.packaging.version import Version
        return str(Version(a)) == str(Version(b))
    except Exception:
        return (a or "").lower() == (b or "").lower()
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
            meta_text, licences, vcs, extra = read_wheel(p)
        else:
            meta_text, licences, vcs, extra = read_sdist(p, f)
    except Exception as e:  # a corrupt or odd archive is listed, never a traceback
        entries.append({**base, "name": f, "version": None, "note": f"could not read: {e}"})
        continue
    meta = email.parser.Parser().parsestr(meta_text or "")
    # The name and version come from the file name; the metadata counts only when it names the same.
    name, version = name_from_file(f)
    if not (plain(name, NAME) and plain(version, VERSION)):
        entries.append({**base, "name": f, "version": None,
                        "note": "file name gives no plain name and version; not read"})
        continue
    if meta_text and not (same_name(meta.get("Name"), name) and same_version(meta.get("Version"), version)):
        entries.append({**base, "name": name, "version": version,
                        "note": "its metadata names another package or version than its file; licence not read"})
        continue
    dest = os.path.join(lic_dir, f"{name}-{version}")
    copied = []
    for rel, data in sorted(licences.items()):
        out = os.path.join(dest, *rel.split("/"))
        if not inside(out, dest):
            raise SystemExit(f"qq: refusing to write {out!r}: outside {dest}")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as h:
            h.write(data)
        rel_out = os.path.relpath(out, os.path.dirname(report))
        copied.append(rel_out)
        base["sha256"][rel_out] = hashlib.sha256(data).hexdigest()
    def write(rel, data, into):
        out = os.path.join(dest, *rel.split("/"))
        if not inside(out, dest):
            raise SystemExit(f"qq: refusing to write {out!r}: outside {dest}")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as h:
            h.write(data)
        rel_out = os.path.relpath(out, os.path.dirname(report))
        into.append(rel_out)
        base["sha256"][rel_out] = hashlib.sha256(data).hexdigest()
    nested, sboms = [], []
    for rel, data in sorted(extra["nested_licences"].items()):
        write("nested/" + rel, data, nested)
    for rel, data in sorted(extra["sboms"].items()):
        write(rel, data, sboms)
    entries.append({**base, "name": name, "version": version, "source": "vcs" if vcs else "index",
                    "license": spdx(meta) if meta_text else None,
                    "license_statements": statements(meta) if meta_text else [],
                    "license_files": copied, "nested_license_files": nested,
                    "nested_metadata": extra["nested_metadata"],
                    "sbom": {"files": sboms, "licenses": sorted({l for d in extra["sboms"].values()
                                                                  for l in sbom_licences(d)})},
                    "compiled": {"count": len(extra["compiled"]), "files": extra["compiled"][:50]}})
with open(report, "w") as h:
    json.dump({"schema": "qq-vendor/1", "packages": entries}, h, indent=2, sort_keys=True)
print(f"qq: {len(entries)} distributions, {sum(e['license'] is None for e in entries)} with no readable licence")
'''


# The build requirements of every source distribution in DIST_DIR (pyproject.toml's
# [build-system] requires, or setuptools when it has none), one per line in OUT, so vendor can
# download them too: installing an sdist offline builds it, and that needs its backend. Only plain
# requirements pass: an entry that is an option or names a URL is refused.
BUILD_REQUIRES = r'''
import os, sys, tarfile, tomllib, zipfile
dist_dir, out = sys.argv[1:3]
from pip._vendor.packaging.requirements import InvalidRequirement, Requirement
def plain(r):
    # A PEP 508 requirement with no URL: pip's own parser decides, so `name (>=1)` and `===` pass and
    # an option, a URL or anything after `;` that is not a marker does not.
    if not isinstance(r, str) or r.strip().startswith("-") or "://" in r:
        return False
    try:
        return Requirement(r).url is None
    except InvalidRequirement:
        return False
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
        if plain(r):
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
import email.parser, os, re, sys, tarfile, zipfile
from pip._internal.network.session import PipSession
from pip._internal.req.req_file import RequirementsFileParser, get_line_parser
URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"]*")
requirements, dists = sys.argv[1], sys.argv[2]
def remote(link):
    # A link the bundle cannot stand in for: any URL but a git repo or a local file.
    link = link.strip().strip("'\"")
    return "://" in link and not link.lower().startswith(("git+", "file:"))
bad = []
# pip's own parser: the same includes (-r, -c, -rFILE), option spellings and ${VAR} expansion.
for line in RequirementsFileParser(PipSession(), get_line_parser(None)).parse(requirements, constraint=False):
    where = f"{line.filename}:{line.lineno}"
    for link in (getattr(line.opts, "find_links", None) or []) if line.opts else []:
        if remote(link) or (link.startswith("$") and "{" in link):
            bad.append(f"{where}: --find-links {link}")
    if line.requirement and any(remote(u) for u in URL.findall(line.requirement)):
        bad.append(f"{where}: {line.requirement}")
    elif line.requirement and "://" in line.requirement and not URL.findall(line.requirement):
        bad.append(f"{where}: {line.requirement}")
# The bundle's own packages may not depend on a URL either (Requires-Dist: name @ https://...).
for f in sorted(os.listdir(dists)) if os.path.isdir(dists) else []:
    p, metas = os.path.join(dists, f), []
    try:
        if f.endswith(".whl"):
            with zipfile.ZipFile(p) as z:
                metas = [z.read(n).decode("utf-8", "replace") for n in z.namelist()
                         if len(n.split("/")) == 2 and n.endswith(".dist-info/METADATA")]
        elif f.endswith(".zip"):
            with zipfile.ZipFile(p) as z:
                metas = [z.read(n).decode("utf-8", "replace") for n in z.namelist()
                         if len(n.split("/")) == 2 and n.endswith("/PKG-INFO")]
        elif f.endswith((".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
            with tarfile.open(p) as t:
                metas = [t.extractfile(m).read().decode("utf-8", "replace") for m in t.getmembers()
                         if m.isfile() and len(m.name.split("/")) == 2 and m.name.endswith("/PKG-INFO")]
    except Exception as e:
        bad.append(f"{f}: could not read: {e}")
    for text in metas:
        for dep in email.parser.Parser().parsestr(text).get_all("Requires-Dist") or []:
            if any(remote(u) for u in URL.findall(dep)):
                bad.append(f"{f}: Requires-Dist: {dep}")
if bad:
    sys.exit("qq: offline fetch installs only from the bundle (and git repos); these would download"
             " from elsewhere:\n  " + "\n  ".join(bad))
print("qq: requirements and bundle name no other download source")
'''

# Empties a folder (made if missing), so a second vendor into the same {out} reports only this run.
CLEAN = r'''
import os, shutil, sys
for d in sys.argv[1:]:
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
'''
