#!/usr/bin/env python3
"""Download portable Windows `srt-live-transmit.exe` and its runtime DLLs.

Fetches the official MSYS2 UCRT64 build of Haivision SRT (`libsrt`) along with
its runtime DLL dependencies directly from https://repo.msys2.org/mingw/ucrt64/
and extracts only the needed executables and DLLs into the local `bin/` folder.

No MSYS2 installation, admin privileges, or system PATH changes are required.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

REPO_BASE = "https://repo.msys2.org/mingw/ucrt64/"
DB_URL = REPO_BASE + "ucrt64.db"
ROOT_PACKAGE = "mingw-w64-ucrt-x86_64-srt"
USER_AGENT = "srt-logger-fetcher/0.1"

# Files we want to copy from ucrt64/bin/ into local bin/
KEEP_EXE_NAMES = {"srt-live-transmit.exe"}


def decompress_zstd(data: bytes) -> bytes:
    """Decompress zstd bytes using Python 3.14 stdlib or `zstandard` fallback."""
    try:
        from compression import zstd  # Python 3.14+ (PEP 784)

        return zstd.decompress(data)
    except ImportError:
        pass

    try:
        import zstandard  # type: ignore

        dctx = zstandard.ZstdDecompressor()
        with dctx.stream_reader(io.BytesIO(data)) as reader:
            return reader.read()
    except ImportError:
        pass

    # Fallback: Windows tar.exe or zstd on PATH
    raise RuntimeError(
        "Zstandard decompression requires Python 3.14+ (built-in) or "
        "`pip install zstandard` on Python 3.10-3.13."
    )


def fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def parse_desc(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("%") and line.endswith("%"):
            current = line[1:-1]
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
    return sections


def load_package_index() -> dict[str, dict[str, list[str]]]:
    print(f"Fetching MSYS2 UCRT64 package index from {DB_URL} ...")
    raw = fetch_bytes(DB_URL)

    # ucrt64.db is a zstd-compressed tar (or gzip in older mirrors)
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        tar_bytes = decompress_zstd(raw)
        tf = tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:")
    else:
        tf = tarfile.open(fileobj=io.BytesIO(raw), mode="r:*")

    index: dict[str, dict[str, list[str]]] = {}
    with tf:
        for member in tf.getmembers():
            if member.isfile() and member.name.endswith("/desc"):
                f = tf.extractfile(member)
                if f is None:
                    continue
                meta = parse_desc(f.read().decode("utf-8", errors="replace"))
                names = meta.get("NAME")
                if names:
                    index[names[0]] = meta
    return index


def resolve_dependencies(
    index: dict[str, dict[str, list[str]]], root: str
) -> list[dict[str, list[str]]]:
    """Recursively resolve runtime dependencies starting from `root`."""
    resolved: list[dict[str, list[str]]] = []
    visited: set[str] = set()
    queue = [root]

    while queue:
        pkg_name = queue.pop(0)
        # Strip version constraint like >=1.2.3
        pkg_name = re.split(r"[<>=]", pkg_name, maxsplit=1)[0].strip()
        if pkg_name in visited:
            continue
        meta = index.get(pkg_name)
        if meta is None:
            # Handle virtual provides if any
            for candidate in index.values():
                provides = [
                    re.split(r"[<>=]", p, maxsplit=1)[0].strip()
                    for p in candidate.get("PROVIDES", [])
                ]
                if pkg_name in provides:
                    meta = candidate
                    break
        if meta is None:
            continue

        actual_name = meta["NAME"][0]
        if actual_name in visited:
            continue
        visited.add(actual_name)
        resolved.append(meta)

        for dep in meta.get("DEPENDS", []):
            dep_clean = re.split(r"[<>=]", dep, maxsplit=1)[0].strip()
            # Skip non-runtime meta/data packages that aren't needed for DLLs
            if dep_clean.endswith("-ca-certificates"):
                continue
            queue.append(dep_clean)

    return resolved


def extract_bin_files(pkg_bytes: bytes, dest_dir: Path) -> list[str]:
    tar_bytes = decompress_zstd(pkg_bytes)
    extracted: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            if not member.name.startswith("ucrt64/bin/"):
                continue
            filename = Path(member.name).name
            lower = filename.lower()
            if lower.endswith(".dll") or lower in KEEP_EXE_NAMES:
                src = tf.extractfile(member)
                if src is None:
                    continue
                target = dest_dir / filename
                target.write_bytes(src.read())
                extracted.append(filename)
    return extracted


def main() -> int:
    project_root = Path(__file__).resolve().parent.parent
    bin_dir = project_root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    index = load_package_index()
    packages = resolve_dependencies(index, ROOT_PACKAGE)
    if not packages:
        print(f"ERROR: Could not find package {ROOT_PACKAGE} in MSYS2 index.")
        return 1

    print("Packages to download:")
    for meta in packages:
        print(f"  - {meta['NAME'][0]} ({meta['VERSION'][0]})")

    for meta in packages:
        filename = meta["FILENAME"][0]
        url = REPO_BASE + filename
        print(f"Downloading {filename} ...")
        data = fetch_bytes(url)
        files = extract_bin_files(data, bin_dir)
        if files:
            print(f"  Extracted: {', '.join(sorted(files))}")

    srt_exe = bin_dir / "srt-live-transmit.exe"
    if not srt_exe.exists():
        print("ERROR: srt-live-transmit.exe was not found after extraction.")
        return 1

    print("\nVerifying srt-live-transmit.exe ...")
    env = os.environ.copy()
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    result = subprocess.run(
        [str(srt_exe), "-version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    output = (result.stdout + result.stderr).strip()
    print(output)
    if result.returncode != 0:
        print(f"ERROR: srt-live-transmit exited with code {result.returncode}")
        return result.returncode

    print(f"\nSuccess! Portable SRT binaries installed in: {bin_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
