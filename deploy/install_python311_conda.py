#!/usr/bin/env python3
"""Install a self-contained CPython 3.11 from conda-forge, with no apt and no conda binary.

Why this exists: the E2E VM had apt/launchpad/github blocked, so python3.11 could not be
installed the normal way. Paths are configurable so the interpreter can live OUTSIDE the
project tree (pytest must not collect stdlib test packages from inside the repo).

Usage (as root):
    python3 deploy/install_python311_conda.py
    TRIO_PY_PREFIX=/opt/python311 python3 deploy/install_python311_conda.py

Result: $TRIO_PY_PREFIX/bin/python3.11 (default /opt/python311)
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

CHANNEL = os.environ.get(
    "TRIO_CONDA_CHANNEL", "https://conda.anaconda.org/conda-forge/linux-64"
)
PREFIX = Path(os.environ.get("TRIO_PY_PREFIX", "/opt/python311"))
CACHE = Path(os.environ.get("TRIO_PKG_CACHE", "/opt/conda-pkgs"))
TOOLS = Path(os.environ.get("TRIO_TOOLS_DIR", "/opt/py311-tools"))
REPODATA = Path(os.environ.get("TRIO_REPODATA", "/tmp/trio_repodata.json"))
PYVER = os.environ.get("TRIO_PY_VERSION", "3.11")


# ---------------------------------------------------------------- versions
def vkey(v: str):
    parts = re.split(r"[._\-+]", v)
    out = []
    for p in parts:
        for tok in re.findall(r"\d+|[A-Za-z]+", p):
            out.append((0, int(tok), "") if tok.isdigit() else (1, 0, tok.lower()))
    return tuple(out)


def cmp_ver(a: str, b: str) -> int:
    ka, kb = vkey(a), vkey(b)
    return (ka > kb) - (ka < kb)


def satisfies(version: str, spec: str) -> bool:
    """spec like '>=1.2,<2.0a0' or '3.11.*' or '*'."""
    if not spec or spec == "*":
        return True
    for raw in spec.split(","):
        raw = raw.strip()
        if not raw:
            continue
        m = re.match(r"^(>=|<=|==|!=|>|<|=)?\s*(.+)$", raw)
        op, ver = m.group(1) or "==", m.group(2).strip()
        if op == "=":
            op = "=="
        if ver.endswith(".*"):
            if not version.startswith(ver[:-2].rstrip(".") + ".") and version != ver[:-2]:
                return False
            continue
        c = cmp_ver(version, ver)
        if op == "==" and c != 0:
            return False
        if op == "!=" and c == 0:
            return False
        if op == ">=" and c < 0:
            return False
        if op == "<=" and c > 0:
            return False
        if op == ">" and c <= 0:
            return False
        if op == "<" and c >= 0:
            return False
    return True


def build_matches(build: str, pattern: str) -> bool:
    if not pattern or pattern == "*":
        return True
    rx = "^" + re.escape(pattern).replace(r"\*", ".*") + "$"
    return re.match(rx, build) is not None


# ---------------------------------------------------------------- repodata
def fetch_repodata() -> Path:
    if REPODATA.exists() and REPODATA.stat().st_size > 1024:
        print(f"using cached repodata: {REPODATA}")
        return REPODATA
    url = f"{CHANNEL}/current_repodata.json"
    print(f"fetching {url}")
    REPODATA.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=180) as r, open(REPODATA, "wb") as fh:
        shutil.copyfileobj(r, fh, 1 << 20)
    return REPODATA


def load_records():
    with open(fetch_repodata()) as fh:
        d = json.load(fh)
    recs: dict[str, list[dict]] = {}
    for sect in ("packages.conda", "packages"):
        for fn, rec in (d.get(sect) or {}).items():
            rec = dict(rec)
            rec["fn"] = fn
            rec["_sect"] = sect
            recs.setdefault(rec["name"], []).append(rec)
    for name in recs:
        recs[name].sort(key=lambda r: vkey(r["version"]), reverse=True)
    return recs


# ---------------------------------------------------------------- resolve
def parse_dep(dep: str):
    dep = dep.strip()
    if not dep:
        return None
    bits = dep.split()
    name = bits[0]
    ver = bits[1] if len(bits) > 1 else ""
    build = bits[2] if len(bits) > 2 else ""
    return name, ver, build


def resolve(recs, roots):
    chosen: dict[str, dict] = {}
    queue = list(roots)
    guard = 0
    while queue:
        guard += 1
        if guard > 5000:
            raise SystemExit("resolver runaway")
        dep = parse_dep(queue.pop(0))
        if dep is None:
            continue
        name, ver_spec, build_spec = dep
        if name.startswith("__"):
            continue  # virtual package (__glibc, __unix, ...)
        if name in chosen:
            continue
        cands = recs.get(name)
        if not cands:
            print(f"  ! no candidate for {name}")
            continue
        pick = None
        for r in cands:
            if satisfies(r["version"], ver_spec) and build_matches(r.get("build", ""), build_spec):
                pick = r
                break
        if pick is None:
            print(f"  ! no match for {name} {ver_spec} {build_spec}")
            continue
        chosen[name] = pick
        for d in pick.get("depends") or []:
            queue.append(d)
    return chosen


# ---------------------------------------------------------------- fetch
def download(fn: str) -> Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    dest = CACHE / fn
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    url = f"{CHANNEL}/{fn}"
    print(f"  get {fn}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=300) as r, open(tmp, "wb") as fh:
        shutil.copyfileobj(r, fh, 1 << 20)
    tmp.rename(dest)
    return dest


def _zstandard():
    """conda-forge '*.conda' files need zstandard; install it privately if absent."""
    try:
        import zstandard  # noqa: F401

        return __import__("zstandard")
    except ImportError:
        pass
    print(f"zstandard missing -> installing into {TOOLS}")
    TOOLS.mkdir(parents=True, exist_ok=True)
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "--target", str(TOOLS), "zstandard"]
    )
    sys.path.insert(0, str(TOOLS))
    import zstandard

    return zstandard


def extract(path: Path, prefix: Path) -> None:
    prefix.mkdir(parents=True, exist_ok=True)
    if path.name.endswith(".conda"):
        zstandard = _zstandard()
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.startswith("pkg-") and n.endswith(".tar.zst")]
            if not names:
                raise SystemExit(f"no pkg-*.tar.zst inside {path.name}")
            with z.open(names[0]) as fh:
                dctx = zstandard.ZstdDecompressor()
                with dctx.stream_reader(fh) as sr:
                    with tarfile.open(fileobj=sr, mode="r|") as tf:
                        tf.extractall(prefix)
    else:
        with tarfile.open(path, "r:bz2") as tf:
            tf.extractall(prefix)


def main() -> int:
    recs = load_records()
    target = [r for r in recs.get("python", []) if r["version"].startswith(PYVER)]
    if not target:
        print(f"no python {PYVER} in repodata")
        return 2
    print("python candidates:", ", ".join(r["version"] for r in target[:3]))

    chosen = resolve(recs, [f"python {PYVER}.*", "pip"])
    print(f"\nresolved {len(chosen)} packages:")
    for name in sorted(chosen):
        r = chosen[name]
        print(f"   {name:22s} {r['version']:14s} {r.get('build', '')}")

    print("\ndownloading...")
    paths = [download(r["fn"]) for r in chosen.values()]

    print(f"\nextracting into {PREFIX} ...")
    if PREFIX.exists():
        shutil.rmtree(PREFIX)
    PREFIX.mkdir(parents=True, exist_ok=True)
    for p in paths:
        extract(p, PREFIX)

    py = PREFIX / "bin" / "python3.11"
    print("\nverify:", py)
    rc = subprocess.call([str(py), "-V"])
    rc |= subprocess.call(
        [
            str(py),
            "-c",
            "import ssl, sqlite3, zlib, lzma, bz2, ctypes, hashlib, json; "
            'print("stdlib extensions OK")',
        ]
    )
    if rc == 0:
        # Keep the interpreter usable by the service user but not world-writable.
        subprocess.call(["chmod", "-R", "go+rX", str(PREFIX)])
        print(f"\nOK: {py}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
