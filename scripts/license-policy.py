#!/usr/bin/env python3
"""License policy check for a repository's shipped dependencies.

    python3 license-policy.py [repo-dir] [--exceptions FILE] [--ecosystems dotnet,npm,cargo]
                              [--own Burtson.,@burtson-labs/]   first-party prefixes, skipped
                              [--python PATH]                    interpreter for `python`

Checks, in whatever the repository contains:

  .NET    every package in each obj/project.assets.json (run `dotnet restore`
          first), judged by its .nuspec in the NuGet global packages folder:
          a <license type="expression"> SPDX expression, or a known license URL.
  npm     every non-dev package in each package-lock.json (lockfile v2/v3
          records each package's license), or, when node_modules is installed,
          every package.json under it that is not marked dev in the lockfile.
  Rust    every package `cargo metadata` resolves for each Cargo.lock
          (normal and build dependencies; dev-dependencies are skipped).
  Python  (only with --ecosystems python) every distribution installed in
          the environment of --python, which should hold the runtime
          dependencies only (`uv sync --locked --no-dev`): PEP 639
          License-Expression, else the License field when it is an SPDX id,
          else the "License ::" trove classifiers.

A package fails when its license is denied (GPL, LGPL, AGPL, SSPL, BUSL,
Elastic, Commons Clause, Six Labors Split, proprietary/commercial) or is on
the COMMERCIAL list below (Six Labors ImageSharp 3.2 and later). A package
whose license cannot be read (a license file instead of an expression, no
license field) is a warning, not a failure, so a new repository is not
blocked on manifests it cannot fix; put the decision in the exceptions file.

Exceptions file (default .github/license-exceptions.json in the repo):

    {"Some.Package@1.2.3": {"license": "MIT", "reason": "LICENSE file is MIT"},
     "other@2.0.0": {"license": null, "reason": "pending decision"}}

`license` is what to treat the package as; null records a known violation
awaiting a decision (warned on every run, never fails). A disallowed license
that was reviewed and accepted for a stated use is recorded with its real
license and the decision, and passes:

     "lib@1.0.0": {"license": "LGPL-3.0", "decision": "approved",
                   "approvedBy": "Name", "date": "2026-11-28",
                   "scope": "which app, how it is used", "reason": "why"}

`approvedBy` and `date` are required for an approval to count. An exception
that matches nothing fails, so the file stays short; pinning an approval to
a version means an upgrade is reviewed again.

Exit status: 1 on any violation or stale exception, else 0.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ALLOWED = {
    "MIT", "MIT-0", "Apache-2.0", "ISC", "BSD-2-Clause", "BSD-3-Clause", "0BSD",
    "Zlib", "CC0-1.0", "CC-BY-4.0", "BlueOak-1.0.0", "Unicode-3.0",
    "Unicode-DFS-2016", "Python-2.0", "PSF-2.0", "Unlicense", "BSL-1.0",
    "WTFPL", "MS-PL", "PostgreSQL", "CDLA-Permissive-2.0", "X11",
    # Permissive (Pillow: MIT-CMU; regex: CNRI-Python; HPND family).
    "MIT-CMU", "CNRI-Python", "HPND",
    # File-level copyleft: allowed when shipped unmodified.
    "MPL-2.0",
}
DENIED = re.compile(
    r"GPL|SSPL|BUSL|Elastic|Commons[- ]?Clause|Split|Six ?Labors|Proprietary|"
    r"Commercial|UNLICENSED", re.I)

# (package id, lowercase) -> minimum version that is commercially licensed.
COMMERCIAL = {
    "sixlabors.imagesharp": (3, 2, 0),
}

# Legacy NuGet <licenseUrl> values that name a license unambiguously.
LICENSE_URLS = {
    "https://github.com/dotnet/corefx/blob/master/license.txt": "MIT",
    "https://github.com/dotnet/core/blob/master/license.txt": "MIT",
    "https://licenses.nuget.org/mit": "MIT",
    "https://licenses.nuget.org/apache-2.0": "Apache-2.0",
    "https://opensource.org/licenses/mit": "MIT",
    "http://opensource.org/licenses/mit": "MIT",
    "https://www.apache.org/licenses/license-2.0": "Apache-2.0",
    "http://www.apache.org/licenses/license-2.0": "Apache-2.0",
    "https://www.apache.org/licenses/license-2.0.html": "Apache-2.0",
    "http://www.apache.org/licenses/license-2.0.html": "Apache-2.0",
    "http://go.microsoft.com/fwlink/?linkid=329770": "MS-NETLIB",
    "https://go.microsoft.com/fwlink/?linkid=329770": "MS-NETLIB",
}
# The old Microsoft .NET Library license: redistributable with an app.
ALLOWED.add("MS-NETLIB")

# First-party packages (ours, not third-party): skipped. --own overrides.
OWN_PREFIXES = ("Burtson.", "@burtson-labs/", "burtson-")

SKIP_DIRS = {"node_modules", ".git", "bin", "target", "dist", ".next", "vendor"}


def tokens(expr):
    return expr.replace("(", " ( ").replace(")", " ) ").split()


def satisfies(expr, unknown_ok=False):
    """True/False for an SPDX expression, None when it cannot be parsed.

    Cargo's legacy "MIT/Apache-2.0" means OR. An id that is neither allowed
    nor denied counts as `unknown_ok`.
    """
    expr = re.sub(r"SEE LICENSE IN \S+", "LicenseRef-see-file", str(expr or ""), flags=re.I)
    expr = re.sub(r"\s*/\s*", " OR ", expr)
    t = tokens(expr)
    if not t:
        return None
    pos = [0]

    def peek():
        return t[pos[0]] if pos[0] < len(t) else None

    def primary():
        if pos[0] >= len(t):
            raise ValueError("end")
        tok = t[pos[0]]
        pos[0] += 1
        if tok == "(":
            v = disj()
            if peek() != ")":
                raise ValueError(")")
            pos[0] += 1
            return v
        if tok.upper() in ("AND", "OR", "WITH", ")"):
            raise ValueError(tok)
        ident = tok.rstrip("+")
        if (peek() or "").upper() == "WITH":
            pos[0] += 2
            if pos[0] > len(t):
                raise ValueError("with")
        if DENIED.search(ident):
            return False
        return ident in ALLOWED or unknown_ok

    def conj():
        v = primary()
        while (peek() or "").upper() == "AND":
            pos[0] += 1
            v = primary() and v
        return v

    def disj():
        v = conj()
        while (peek() or "").upper() == "OR":
            pos[0] += 1
            v = conj() or v
        return v

    try:
        v = disj()
        return v if pos[0] == len(t) else None
    except ValueError:
        return None


def version_tuple(v):
    nums = re.findall(r"\d+", v.split("-")[0])
    return tuple(int(n) for n in (nums + ["0", "0", "0"])[:3])


def walk(root, name):
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not (x == "obj" and name != "project.assets.json")]
        if name in files:
            yield Path(d) / name


# ---------------------------------------------------------------- .NET
def nuget_root():
    env = os.environ.get("NUGET_PACKAGES")
    return Path(env) if env else Path.home() / ".nuget" / "packages"


def nuspec_license(pkg, version, roots):
    for root in roots:
        d = Path(root) / pkg.lower() / version.lower()
        specs = list(d.glob("*.nuspec")) if d.is_dir() else []
        if not specs:
            continue
        text = specs[0].read_text("utf-8", "replace")
        m = re.search(r"<license\s+type=\"expression\"[^>]*>([^<]+)</license>", text)
        if m:
            return m.group(1).strip(), None
        if re.search(r"<license\s+type=\"file\"", text):
            return None, "license file (not an SPDX expression)"
        m = re.search(r"<licenseUrl>([^<]+)</licenseUrl>", text)
        if m:
            url = m.group(1).strip().lower().rstrip("/")
            if url in LICENSE_URLS:
                return LICENSE_URLS[url], None
            return None, f"license URL {m.group(1).strip()}"
        return None, "no license in nuspec"
    return None, "package not in the NuGet packages folder (restore first)"


def dotnet_packages(repo):
    out = {}
    for assets in walk(repo, "project.assets.json"):
        data = json.loads(assets.read_text("utf-8"))
        roots = list((data.get("packageFolders") or {}).keys()) or [str(nuget_root())]
        for key, lib in (data.get("libraries") or {}).items():
            if lib.get("type") != "package":
                continue
            name, version = key.split("/", 1)
            out.setdefault(f"{name}@{version}", (name, version, roots, str(assets.relative_to(repo))))
    for key, (name, version, roots, where) in sorted(out.items()):
        commercial = COMMERCIAL.get(name.lower())
        if commercial and version_tuple(version) >= commercial:
            yield key, "LicenseRef-Commercial", None, where
            continue
        lic, why = nuspec_license(name, version, roots)
        yield key, lic, why, where


# ---------------------------------------------------------------- npm
def npm_packages(repo):
    seen = set()
    for lock in walk(repo, "package-lock.json"):
        data = json.loads(lock.read_text("utf-8"))
        for path, meta in (data.get("packages") or {}).items():
            if not path or meta.get("dev") or meta.get("link"):
                continue
            name = meta.get("name") or path.rsplit("node_modules/", 1)[-1]
            version = meta.get("version")
            if not version:
                continue
            key = f"{name}@{version}"
            if key in seen:
                continue
            seen.add(key)
            lic = meta.get("license")
            if isinstance(lic, dict):
                lic = lic.get("type")
            nm = lock.parent / path / "package.json"
            if not lic and nm.is_file():
                try:
                    lic = json.loads(nm.read_text("utf-8")).get("license")
                except ValueError:
                    pass
            yield key, lic, None if lic else "no license field", str(lock.relative_to(repo))


# ---------------------------------------------------------------- Rust
def cargo_packages(repo):
    seen = set()
    for lock in walk(repo, "Cargo.lock"):
        manifest = lock.parent / "Cargo.toml"
        if not manifest.is_file():
            continue
        try:
            raw = subprocess.run(
                ["cargo", "metadata", "--format-version", "1", "--locked", "--manifest-path", str(manifest)],
                check=True, capture_output=True, text=True).stdout
        except (OSError, subprocess.CalledProcessError) as e:
            print(f"::warning title=cargo metadata failed::{manifest}: {e}")
            continue
        meta = json.loads(raw)
        pkgs = {p["id"]: p for p in meta["packages"]}
        members = set(meta.get("workspace_members") or [])
        nodes = {n["id"]: n for n in (meta.get("resolve") or {}).get("nodes", [])}
        keep, stack = set(), list(members)
        while stack:
            pid = stack.pop()
            if pid in keep:
                continue
            keep.add(pid)
            for dep in nodes.get(pid, {}).get("deps", []):
                kinds = [k.get("kind") for k in dep.get("dep_kinds", [])]
                if any(k != "dev" for k in kinds):
                    stack.append(dep["pkg"])
        for pid in keep - members:
            p = pkgs[pid]
            key = f"{p['name']}@{p['version']}"
            if key in seen:
                continue
            seen.add(key)
            lic = p.get("license")
            yield key, lic, None if lic else "license-file only", str(lock.relative_to(repo))


# ---------------------------------------------------------------- Python
# Trove classifier -> SPDX id. Unlisted classifiers are left to the License field.
CLASSIFIERS = {
    "MIT License": "MIT", "MIT No Attribution License (MIT-0)": "MIT-0",
    "Apache Software License": "Apache-2.0", "BSD License": "BSD-3-Clause",
    "ISC License (ISCL)": "ISC", "Python Software Foundation License": "PSF-2.0",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0", "The Unlicense (Unlicense)": "Unlicense",
    "zlib/libpng License": "Zlib", "Boost Software License 1.0 (BSL-1.0)": "BSL-1.0",
    "CC0 1.0 Universal (CC0 1.0) Public Domain Dedication": "CC0-1.0",
    "GNU General Public License (GPL)": "GPL", "GNU General Public License v2 (GPLv2)": "GPL-2.0",
    "GNU General Public License v3 (GPLv3)": "GPL-3.0",
    "GNU Lesser General Public License v2 (LGPLv2)": "LGPL-2.0",
    "GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0",
    "GNU Library or Lesser General Public License (LGPL)": "LGPL",
    "GNU Affero General Public License v3": "AGPL-3.0",
    "Server Side Public License (SSPL)": "SSPL-1.0",
}
PY_DUMP = r'''
import json, importlib.metadata as m
out = []
for d in m.distributions():
    md = d.metadata
    out.append({"name": md.get("Name"), "version": md.get("Version"),
                "expr": md.get("License-Expression"), "license": md.get("License"),
                "classifiers": [c for c in (md.get_all("Classifier") or []) if c.startswith("License ::")]})
print(json.dumps(out))
'''
SPDX_ID = re.compile(r"^[A-Za-z0-9.+-]+( (AND|OR|WITH) [A-Za-z0-9.+-]+)*$")
TOOLING = {"pip", "setuptools", "wheel", "uv"}


def python_packages(repo, python):
    if not python:
        print("::warning title=No Python environment::pass --python <venv>/bin/python")
        return
    try:
        raw = subprocess.run([python, "-I", "-c", PY_DUMP], check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"::warning title=Python environment unreadable::{python}: {e}")
        return
    seen = set()
    for d in json.loads(raw):
        name = (d.get("name") or "").lower().replace("_", "-")
        if not name or name in TOOLING:
            continue
        key = f"{name}@{d.get('version')}"
        if key in seen:
            continue
        seen.add(key)
        lic = d.get("expr")
        if not lic and d.get("license") and SPDX_ID.match(d["license"].strip()):
            lic = d["license"].strip()
        if not lic and d.get("classifiers"):
            ids = [CLASSIFIERS.get(c.split(" :: ")[-1]) for c in d["classifiers"]]
            ids = [i for i in ids if i]
            if ids:
                lic = " OR ".join(sorted(set(ids)))
        yield key, lic, None if lic else "no SPDX license metadata", python


def main(argv):
    args = list(argv)
    exc_path = None
    ecos = {"dotnet", "npm", "cargo"}
    if "--exceptions" in args:
        i = args.index("--exceptions"); exc_path = args[i + 1]; del args[i:i + 2]
    own = OWN_PREFIXES
    if "--own" in args:
        i = args.index("--own"); own = tuple(x for x in args[i + 1].split(",") if x); del args[i:i + 2]
    if "--ecosystems" in args:
        i = args.index("--ecosystems"); ecos = set(args[i + 1].split(",")); del args[i:i + 2]
    python = None
    if "--python" in args:
        i = args.index("--python"); python = args[i + 1]; del args[i:i + 2]
    repo = Path(args[0] if args else ".").resolve()
    exc_file = Path(exc_path) if exc_path else repo / ".github" / "license-exceptions.json"
    exceptions = json.loads(exc_file.read_text("utf-8")) if exc_file.is_file() else {}

    sources = [("dotnet", dotnet_packages), ("npm", npm_packages), ("cargo", cargo_packages),
               ("python", lambda r: python_packages(r, python))]
    used, errors, warnings, approved, counts = set(), [], [], [], {}
    for eco, fn in sources:
        if eco not in ecos:
            continue
        for key, lic, why, where in fn(repo):
            if own and key.startswith(own):
                continue
            counts[eco] = counts.get(eco, 0) + 1
            exc = exceptions.get(key)
            if exc is not None:
                used.add(key)
                if exc.get("license") is None:
                    warnings.append(f"{eco} {key}: decision pending ({exc.get('reason', '')})")
                    continue
                if exc.get("decision") == "approved" and exc.get("approvedBy") and exc.get("date"):
                    approved.append(
                        f"{eco} {key}: {exc['license']}, approved by {exc['approvedBy']} on {exc['date']}"
                        f" (scope: {exc.get('scope') or 'not stated'})")
                    continue
                lic, why = exc["license"], None
            if lic is None:
                warnings.append(f"{eco} {key}: {why} [{where}]")
                continue
            strict, lenient = satisfies(lic), satisfies(lic, unknown_ok=True)
            if strict:
                continue
            if lenient is False or (lenient is None and DENIED.search(str(lic))):
                errors.append(f"{eco} {key}: {lic} [{where}]")
            else:
                warnings.append(f"{eco} {key}: unrecognised license {lic!r} [{where}]")
    stale = sorted(set(exceptions) - used)
    for a in approved:
        print(f"Approved exception: {a}")
    for w in warnings:
        print(f"::warning title=License not verified::{w}")
    for e in errors:
        print(f"::error title=Disallowed license::{e}")
    for s in stale:
        print(f"::error title=Stale license exception::{s} is in {exc_file.name} but not a dependency; remove it")
    summary = ", ".join(f"{n} {e}" for e, n in counts.items()) or "no dependencies found"
    print(f"License policy: {summary}; {len(errors)} disallowed, {len(warnings)} unverified, {len(approved)} approved exception(s), {len(stale)} stale exception(s).")
    return 1 if errors or stale else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
