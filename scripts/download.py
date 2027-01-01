"""
Download files, resuming where an earlier attempt stopped.

    download.py --seconds N URL FILE BYTES MD5|- [URL FILE BYTES MD5|- ...]

Each file is written to FILE.part, which is kept when the download stops and
continued by the next attempt, also in another job. It becomes FILE once it
has the right size and md5. Files already there are not downloaded again.
Only the URL given is used: of files that came whole from ENA's http server,
three of three had a wrong md5 (2026-12-30), and its ftp server refused.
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

#: Seconds to wait after an attempt that gets nothing (doubled each time, up
#: to LONGEST_WAIT), and for how long to go on like that before a file is given
#: up: ENA's server can answer 503 for a while.
WAIT = 30
LONGEST_WAIT = 600
PATIENCE = 6 * 3600
#: Attempts in a row before a file is given up that the server says is not
#: there (4xx), or started over because the server cannot continue a download.
#: Other answers in between start the count again: a busy server (503) now and
#: then says 403 as well.
ATTEMPTS = 6
#: A reply of at most this many bytes, for a larger file, is a message and not
#: the file, whatever its status: ENA's server sent 797 bytes as a success.
SHORT = 100_000
#: Times a file may turn out wrong when it is complete before it is given up.
WRONG = 3


def md5_of(path):
    digest = hashlib.md5()
    with open(path, "rb") as f:
        while block := f.read(8 << 20):
            digest.update(block)
    return digest.hexdigest()


def size_of(path):
    return os.path.getsize(path) if os.path.exists(path) else 0


def curl(url, part, seconds):
    """Continue `part` from `url`; curl's exit status and the HTTP status."""
    done = subprocess.run(
        ["curl", "-fsSL", "--continue-at", "-", "--connect-timeout", "60",
         # give up a connection that stalls; old files can take minutes to start
         "--speed-limit", "10000", "--speed-time", "600",
         "--max-time", str(max(1, int(seconds))),
         "--write-out", "%{http_code}", "-o", part, url],
        stdout=subprocess.PIPE, text=True)
    return done.returncode, int(done.stdout or 0)


def fetch(url, path, size, md5, deadline, wait):
    """Download one file; True if it is there and right."""
    if size_of(path) == size and (not md5 or md5_of(path) == md5):
        print(f"already downloaded: {path}", flush=True)
        return True
    part = f"{path}.part"
    failures = wrong = 0  # attempts in a row that got nothing; complete but wrong
    refused = no_resume = 0  # attempts in a row with that answer
    progress = time.time()

    def pause(times):
        time.sleep(max(0, min(wait * 2 ** (times - 1), LONGEST_WAIT,
                              deadline - time.time())))

    while True:
        before = size_of(part)
        if before > size:
            os.remove(part)
            before = 0
        status = code = 0
        if before < size:
            if time.time() >= deadline:
                print(f"out of time: {path} has {before} of {size} bytes", flush=True)
                return False
            print(f"{url}: from byte {before} of {size}", flush=True)
            status, code = curl(url, part, deadline - time.time())
        now = size_of(part)
        short = before == 0 < now <= SHORT < size
        if short:
            with open(part, "rb") as f:
                print(f"{url}: got a message, not the file: {f.read(200)!r}", flush=True)
            os.remove(part)
            now = 0

        if not short and (now == size or status == 0):  # complete
            if now == size and (not md5 or md5_of(part) == md5):
                os.replace(part, path)
                return True
            problem = "wrong md5" if now == size else f"got {now} bytes, not {size}"
            if now:
                os.remove(part)
            wrong += 1
            if wrong >= WRONG:
                print(f"giving up: {url}: {problem}, {wrong} times. Are the size and "
                      f"md5 in the sample table right?", flush=True)
                return False
            print(f"{path}: {problem}, starting over", flush=True)
            pause(wrong)
            failures = refused = no_resume = 0
            progress = time.time()
        elif now > before:  # it was cut off: continue at once
            failures = refused = no_resume = 0
            progress = time.time()
        else:
            failures += 1
            no_resume = no_resume + 1 if status == 33 else 0
            missing = 400 <= code < 500 and code not in (408, 429)
            refused = refused + 1 if missing else 0
            if no_resume >= ATTEMPTS:
                print(f"{path}: the server cannot continue a download, starting over",
                      flush=True)
                os.remove(part)
                failures = no_resume = 0
                continue
            if refused >= ATTEMPTS or time.time() - progress >= PATIENCE:
                print(f"giving up: {url}: nothing in {failures} attempts "
                      f"(HTTP status {code}, curl {status})", flush=True)
                return False
            pause(failures)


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
