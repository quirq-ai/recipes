"""Licence report for a folder of Python distributions (wheels and sdists), run by `vendor` with
the target's own interpreter: `python -c SCRIPT DIST_DIR REPORT LICENCE_DIR`.

For every distribution it writes one entry to REPORT (JSON, `qq-vendor/1`): name, version, its
source (`index`, or `vcs` for a git dependency, which a mirror leaves out and a build fetches from
its own repo at the pinned commit), the
licence as an SPDX expression when the metadata says it plainly (License-Expression, else the
`License ::` classifiers), every licence statement as written (`license_statements`: field and
value), the artifact file, and the licence files copied under LICENCE_DIR. A
licence it cannot read is null, never guessed: the mirror leaves such a package out.
"""

SCRIPT = r'''
import email.parser, json, os, re, sys, tarfile, zipfile
dist_dir, report, lic_dir = sys.argv[1:4]
CLASSIFIERS = {
    "MIT License": "MIT", "BSD License": None, "Apache Software License": "Apache-2.0",
    "ISC License (ISCL)": "ISC", "Python Software Foundation License": "PSF-2.0",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0", "The Unlicense (Unlicense)": "Unlicense",
    "Zero-Clause BSD (0BSD)": "0BSD", "zlib/libpng License": "Zlib",
    "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication": "CC0-1.0",
}
LICENCE_NAMES = ("license", "licence", "copying", "notice", "authors")
def spdx(meta):
    expr = (meta.get("License-Expression") or "").strip()
    if expr:
        return expr
    plain = (meta.get("License") or "").strip()
    if plain and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+-]*", plain) and len(plain) <= 40:
        return plain  # an old `License:` field that is one bare identifier, such as "MIT"
    found = []
    for c in meta.get_all("Classifier") or []:
        if c.startswith("License :: "):
            name = c.split(" :: ")[-1]
            if name in CLASSIFIERS and CLASSIFIERS[name]:
                found.append(CLASSIFIERS[name])
            else:
                return None  # a licence we do not map (BSD has several kinds): unknown, not guessed
    if len(set(found)) == 1:
        return found[0]
    if found:
        return " OR ".join(sorted(set(found)))  # classifiers list choices; any one allowed is enough
    return None
def statements(meta):
    # Every licence statement in the metadata, as written, so a mirror can judge how plainly the
    # licence is stated (a long `License:` text is cut, never interpreted).
    out = []
    for field in ("License-Expression", "License"):
        value = (meta.get(field) or "").strip()
        if value:
            out.append({"field": field, "value": value[:200]})
    for c in meta.get_all("Classifier") or []:
        if c.startswith("License :: "):
            out.append({"field": "Classifier", "value": c.strip()})
    return out
def is_licence(path):
    base = os.path.basename(path).lower()
    return base.startswith(LICENCE_NAMES) or "/licenses/" in path.lower() or "/licences/" in path.lower()
entries = []
for f in sorted(os.listdir(dist_dir)):
    p = os.path.join(dist_dir, f)
    meta_text, licences, source = None, {}, "index"
    try:
        if f.endswith(".whl"):
            with zipfile.ZipFile(p) as z:
                for n in z.namelist():
                    top = n.split("/")[0]
                    if top.endswith(".dist-info") and n.endswith("/METADATA"):
                        meta_text = z.read(n).decode("utf-8", "replace")
                    elif top.endswith(".dist-info") and is_licence(n) and not n.endswith("/"):
                        licences[n] = z.read(n)
        elif f.endswith(".tar.gz"):
            with tarfile.open(p) as t:
                for m in t.getmembers():
                    parts = m.name.split("/")
                    if not m.isfile() or len(parts) != 2:
                        continue
                    if parts[1] == "PKG-INFO":
                        meta_text = t.extractfile(m).read().decode("utf-8", "replace")
                    elif is_licence(m.name):
                        licences[m.name] = t.extractfile(m).read()
        elif f.endswith(".zip"):  # an sdist as a zip
            with zipfile.ZipFile(p) as z:
                if any("/.git/" in n for n in z.namelist()):
                    source = "vcs"  # pip packs a git dependency's checkout as a zip
                for n in z.namelist():
                    parts = n.split("/")
                    if len(parts) != 2 or not parts[1]:
                        continue
                    if parts[1] == "PKG-INFO":
                        meta_text = z.read(n).decode("utf-8", "replace")
                    elif is_licence(n):
                        licences[n] = z.read(n)
        else:
            continue
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as e:
        entries.append({"name": f, "version": None, "source": "index", "license": None, "files": [f],
                        "license_files": [],
                        "note": f"could not read: {e}"})
        continue
    meta = email.parser.Parser().parsestr(meta_text or "")
    name, version = meta.get("Name") or f, meta.get("Version")
    dest = os.path.join(lic_dir, f"{name}-{version}")
    copied = []
    for n, data in sorted(licences.items()):
        out = os.path.join(dest, *[x for x in n.split("/")[1:] if x not in ("", ".", "..")])
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as h:
            h.write(data)
        copied.append(os.path.relpath(out, os.path.dirname(report)))
    if source == "vcs" and not meta_text:
        name = f[:-len(".zip")].rsplit("-", 1)[0]
        version = f[:-len(".zip")].rsplit("-", 1)[-1]
    entries.append({"name": name, "version": version, "source": source,
                    "license": spdx(meta) if meta_text else None,
                    "license_statements": statements(meta) if meta_text else [],
                    "files": [os.path.relpath(p, os.path.dirname(report))], "license_files": copied})
with open(report, "w") as h:
    json.dump({"schema": "qq-vendor/1", "packages": entries}, h, indent=2)
print(f"qq: {len(entries)} distributions, {sum(e['license'] is None for e in entries)} with no readable licence")
'''


# The build requirements of every source distribution in DIST_DIR (pyproject.toml's
# [build-system] requires, or setuptools when it has none), one per line in OUT, so vendor can
# download them too: installing an sdist offline builds it, and that needs its backend.
BUILD_REQUIRES = r'''
import os, sys, tarfile, tomllib, zipfile
dist_dir, out = sys.argv[1:3]
reqs = set()
for f in sorted(os.listdir(dist_dir)):
    p = os.path.join(dist_dir, f)
    text = None
    if f.endswith(".tar.gz"):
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
    reqs.update(found if isinstance(found, list) and found else ["setuptools>=40.8.0", "wheel"])
with open(out, "w") as h:
    h.write("".join(r + "\n" for r in sorted(reqs)))
print(f"qq: {len(reqs)} build requirements for source distributions")
'''
