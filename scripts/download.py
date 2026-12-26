"""
Download files, resuming where an earlier attempt stopped.

    download.py --seconds N URL FILE BYTES MD5|- [URL FILE BYTES MD5|- ...]

Each file is written to FILE.part, which is kept when the download stops and
continued by the next attempt, also in another job. It becomes FILE once it
has the right size and md5. Files already there are not downloaded again.
Stops after N seconds, to end before the job's walltime does. Exits with 1
if a file is missing at the end, after trying all of them.

Standard library and curl only.
"""

import argparse
import hashlib
import os
import subprocess
import sys
import time

#: Attempts in a row that get nothing before a file is given up, and the
#: seconds to wait after the first of them (doubled each time).
ATTEMPTS = 6
WAIT = 30


def md5_of(path):
    digest = hashlib.md5()
    with open(path, "rb") as f:
        while block := f.read(8 << 20):
            digest.update(block)
    return digest.hexdigest()


def sources(url, md5):
    """
    The URL, and for ENA the same file without TLS: its https server is
    sometimes down while the others work. Only with an md5 to check.
    """
    host = "https://ftp.sra.ebi.ac.uk/"
    if md5 and url.startswith(host):
        return [url] + [f"{s}://{url[len('https://'):]}" for s in ("http", "ftp")]
    return [url]


def size_of(path):
    return os.path.getsize(path) if os.path.exists(path) else 0


def curl(url, part, seconds):
    """Continue `part` from `url`; curl's exit status."""
    return subprocess.run(
        ["curl", "-fsSL", "--continue-at", "-", "--connect-timeout", "60",
         # give up a connection that stalls; old files can take minutes to start
         "--speed-limit", "10000", "--speed-time", "600",
         "--max-time", str(max(1, int(seconds))), "-o", part, url]).returncode


def fetch(url, path, size, md5, deadline, wait):
    """Download one file; True if it is there and right."""
    if size_of(path) == size and (not md5 or md5_of(path) == md5):
        print(f"already downloaded: {path}", flush=True)
        return True
    part = f"{path}.part"
    failures = 0
    while failures < ATTEMPTS:
        for source in sources(url, md5):
            before = size_of(part)
            if before > size:
                os.remove(part)
                before = 0
            status = 0
            if before < size:
                if time.time() >= deadline:
                    print(f"out of time: {path} has {before} of {size} bytes", flush=True)
                    return False
                print(f"{source}: from byte {before} of {size}", flush=True)
                status = curl(source, part, deadline - time.time())
            now = size_of(part)
            if now == size:
                if not md5 or md5_of(part) == md5:
                    os.replace(part, path)
                    return True
                print(f"{path}: wrong md5, starting over", flush=True)
                os.remove(part)
            elif status in (0, 33):
                # the whole file, but not of the size given; or a server
                # that cannot continue a download
                print(f"{path}: got {now} bytes, not {size}, starting over", flush=True)
                if now:
                    os.remove(part)
            elif now > before:
                failures = 0
                break  # it was cut off: continue at once
        else:
            failures += 1
            if failures < ATTEMPTS:
                time.sleep(max(0, min(wait * 2 ** (failures - 1), deadline - time.time())))
    print(f"giving up: {url}", flush=True)
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--seconds", type=float, required=True)
    parser.add_argument("files", nargs="+", metavar="URL FILE BYTES MD5")
    args = parser.parse_args(argv)
    if len(args.files) % 4:
        parser.error("give URL FILE BYTES MD5 for each file")
    deadline = time.time() + args.seconds
    files = [args.files[i:i + 4] for i in range(0, len(args.files), 4)]
    done = [fetch(url, path, int(size), None if md5 == "-" else md5, deadline, WAIT)
            for url, path, size, md5 in files]
    print(f"{sum(done)} of {len(done)} files downloaded", flush=True)
    sys.exit(0 if all(done) else 1)


if __name__ == "__main__":
    main()
