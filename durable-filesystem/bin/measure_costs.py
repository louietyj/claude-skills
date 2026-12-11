#!/usr/bin/env python3
"""Measure the download cost constants in cfs.py, against the live store.

Read-only: it lists and downloads, never writes. Run it from where cfs runs
(a cloud sandbox, behind its egress proxy), since the numbers are properties
of that network path as much as of Dropbox:

    python bin/measure_costs.py            # whole store
    python bin/measure_costs.py --root /drafts

It takes a minute or two and downloads up to a few hundred MB. Each experiment
prints its evidence, then the constant it implies; copy those into cfs.py with
the date. Dropbox serves a recently downloaded file faster, so a rerun reads
high: trust the first run in a sandbox, and when in doubt keep the lower
bandwidth, which only makes the planner split around binaries a little sooner.
The experiments:

  file      FILE_SECONDS: small files one at a time on one reused connection.
            Also prints what a fresh connection per request adds.
  workers   MIRROR_WORKERS: the same downloads at rising concurrency. Raise it
            while files/s keeps scaling and nothing is throttled (429).
  stream    STREAM_BYTES_PER_SECOND: the largest files, one at a time.
  link      LINK_BYTES_PER_SECOND: the largest files, all at once.
  zip       ZIP_REQUEST_SECONDS from folders of a few small files, then
            ZIP_SECONDS_PER_FILE from folders of 100+ files, net of the
            request and of their bytes at stream speed.
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cfs  # noqa: E402


def timed(endpoint: str, path: str) -> tuple[float, float, int]:
    """(seconds to first byte, seconds to read the body, bytes) on this thread's connection."""
    conn = cfs._connection("content.dropboxapi.com")
    start = time.monotonic()
    conn.request("POST", endpoint, body=b"", headers={
        "Authorization": f"Bearer {cfs.access_token()}",
        "Dropbox-API-Arg": cfs._api_arg({"path": path}),
    })
    resp = conn.getresponse()
    first = time.monotonic()
    data = resp.read()
    if resp.status != 200:
        raise SystemExit(f"{endpoint} {path}: HTTP {resp.status} {data[:200]!r}")
    return first - start, time.monotonic() - first, len(data)


def fresh_connection() -> None:
    pool = cfs._connections.__dict__.setdefault("pool", {})
    if "content.dropboxapi.com" in pool:
        pool.pop("content.dropboxapi.com").close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default="/", help="subtree to draw sample files and folders from")
    args = ap.parse_args()
    cfs.access_token()

    entries = cfs.list_tree(args.root)
    files = [e for e in entries if e[".tag"] == "file"]
    text = [e for e in files if os.path.splitext(e["path_lower"])[1] not in cfs.BINARY_SUFFIXES]
    small = [e["path_lower"] for e in text if e["size"] < 20_000]
    print(f"{args.root}: {len(files)} files, {len(text)} text, {len(small)} under 20 KB\n")
    if len(small) < 40:
        raise SystemExit("Too few small text files to measure; pick a bigger --root.")

    print("file")
    sample = random.sample(small, 40)
    timed("/2/files/download", sample[0])  # open the connection
    reused = [sum(timed("/2/files/download", p)[:2]) for p in sample[1:21]]
    fresh = []
    for p in sample[21:]:
        fresh_connection()
        start = time.monotonic()
        timed("/2/files/download", p)
        fresh.append(time.monotonic() - start)
    file_s = statistics.median(reused)
    print(f"  reused connection: median {file_s:.2f} s; fresh: median {statistics.median(fresh):.2f} s")
    print(f"  FILE_SECONDS = {file_s:.2f}\n")

    print("workers")
    pool_files = [p for p in small if p not in sample]
    random.shuffle(pool_files)
    for workers in (16, 32, 64, 128):
        batch, pool_files = pool_files[: workers * 4], pool_files[workers * 4 :]
        if len(batch) < workers * 2:
            print(f"  {workers}: not enough unused small files left")
            break
        start = time.monotonic()
        with ThreadPoolExecutor(workers) as pool:
            # content_download, so a 429 is retried exactly as in a real fetch.
            list(pool.map(lambda p: cfs.content_download({"path": p}), batch))
        elapsed = time.monotonic() - start
        print(f"  {workers:3d} workers: {len(batch) / elapsed:6.1f} files/s")
    print("  MIRROR_WORKERS = the highest count that still scaled\n")

    print("stream")
    # Separate files for each test, drawn afresh each run: a file downloaded
    # recently comes back faster, which overstates both rates.
    # Stream files are big enough that the connection's ramp-up is noise.
    large = [e for e in files if 20e6 < e["size"] < 100e6]
    medium = [e for e in files if 2e6 < e["size"] <= 20e6]
    if len(large) < 3 or len(medium) < 8:
        raise SystemExit("Too few files of 2-100 MB to measure bandwidth; pick a bigger --root.")
    streams = []
    for e in random.sample(large, 3):
        _, xfer, size = timed("/2/files/download", e["path_lower"])
        streams.append(size / xfer)
        print(f"  {size / 1e6:6.1f} MB at {size / xfer / 1e6:5.1f} MB/s")
    stream = statistics.median(streams)
    print(f"  STREAM_BYTES_PER_SECOND = {stream / 1e6:.0f}e6\n")

    print("link")
    start = time.monotonic()
    with ThreadPoolExecutor(8) as pool:
        sizes = [r[2] for r in pool.map(lambda e: timed("/2/files/download", e["path_lower"]), random.sample(medium, 8))]
    link = sum(sizes) / (time.monotonic() - start)
    print(f"  {len(sizes)} files, {sum(sizes) / 1e6:.0f} MB at once: {link / 1e6:.1f} MB/s")
    print(f"  LINK_BYTES_PER_SECOND = {link / 1e6:.0f}e6\n")

    print("zip")
    under: dict[str, list[int]] = {}
    for e in files:
        folder = cfs.parent_of(e["path_lower"])
        while folder != "/":
            totals = under.setdefault(folder, [0, 0])
            totals[0] += 1
            totals[1] += e["size"]
            folder = cfs.parent_of(folder)
    tiny = [f for f, (n, size) in under.items() if n <= 5 and size < 1e6][:10]
    many = sorted((f for f, (n, _) in under.items() if 100 <= n <= 1500), key=lambda f: under[f][0])
    many = many[:: max(1, len(many) // 6)][:6]
    request = statistics.median(sum(timed("/2/files/download_zip", f)[:2]) for f in tiny) if tiny else 0.5
    print(f"  {len(tiny)} folders of <= 5 small files: median {request:.2f} s")
    per_file = []
    for f in many:
        n, size = under[f]
        total = sum(timed("/2/files/download_zip", f)[:2])
        per_file.append((total - request - size / stream) / n)
        print(f"  {n:5d} files {size / 1e6:6.1f} MB: {total:5.2f} s -> {per_file[-1] * 1e3:.1f} ms/file")
    print(f"  ZIP_REQUEST_SECONDS = {request:.2f}")
    if per_file:
        print(f"  ZIP_SECONDS_PER_FILE = {statistics.median(per_file):.3f}")
    else:
        print("  ZIP_SECONDS_PER_FILE: no folder of 100+ files under --root")
    return 0


if __name__ == "__main__":
    sys.exit(main())
