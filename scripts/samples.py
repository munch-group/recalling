"""
The sample table: which reads belong to which sample, and each sample's sex.

A tab-separated file with a header line, one line per sequencing run (a
pair of FASTQ files):

    sample  sex  r1  r2  r1_md5  r2_md5  r1_bytes  r2_bytes

- `sample`: the sample's name (letters, digits, `_`, `.`, `-`). A sample
  with several runs has several lines; its runs are concatenated.
- `sex`: F or M, the genetic sex (from coverage, see the `sex` step), which
  sets the ploidy of the sex chromosomes. May be empty until known; calling
  waits for it. Must be the same on all of a sample's lines.
- `r1`, `r2`: the FASTQ files (gzipped): a path, relative to the folder
  holding the table, or an https/http/ftp URL, which the `reads` target
  downloads.
- `r1_md5`, `r2_md5` (optional): md5 of the files, checked after download
  (and for local files too).
- `r1_bytes`, `r2_bytes` (optional for local files): file sizes, used to
  choose the number of mapping shards. Required for URLs.

recalling_workflow.py imports this file when the workflow is defined.
Standard library only. As a program it makes a sample table from other
tables (the lines are sorted by sample):

    samples.py from-panel supplementary_table_2.txt [--column BAM_FOLDER --value X] > samples.tsv
    samples.py from-ena filereport.tsv > samples.tsv

`from-panel` reads the primate diversity panel's supplementary table 2 (one
line per FASTQ file; sex from GENETIC_SEX); `from-ena` reads an ENA file
report with the fields sample_alias, fastq_ftp, fastq_md5 and fastq_bytes,
e.g. saved from
https://www.ebi.ac.uk/ena/portal/api/filereport?accession=PRJEB59576&result=read_run&fields=sample_alias,fastq_ftp,fastq_md5,fastq_bytes
Both turn the FTP paths into https URLs.
"""

import argparse
import csv
import os
import re
import sys

COLUMNS = ["sample", "sex", "r1", "r2", "r1_md5", "r2_md5", "r1_bytes", "r2_bytes"]
REQUIRED = ["sample", "r1", "r2"]
URL = re.compile(r"^(https?|ftp)://")
NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
MD5 = re.compile(r"^[0-9a-f]{32}$")


class SamplesError(ValueError):
    pass


def is_url(value):
    return bool(URL.match(value))


def read(path):
    """
    {sample: {"sex": 'F'|'M'|None, "runs": [run, ...]}} in the table's order;
    each run a dict with r1, r2 (local paths made relative to the table's
    folder are returned as absolute paths), md5s and bytes (None if not given).
    """
    base = os.path.dirname(os.path.abspath(path))
    samples = {}
    with open(path, newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        fields = reader.fieldnames or []
        missing = [c for c in REQUIRED if c not in fields]
        if missing:
            raise SamplesError(f"{path}: missing column(s) {', '.join(missing)}")
        unknown = [c for c in fields if c not in COLUMNS]
        if unknown:
            raise SamplesError(f"{path}: unknown column(s) {', '.join(unknown)} "
                               f"(allowed: {' '.join(COLUMNS)})")
        for n, row in enumerate(reader, start=2):
            row = {k: (v or "").strip() for k, v in row.items() if k}
            where = f"{path}, line {n}"
            name = row["sample"]
            if not NAME.match(name):
                raise SamplesError(f"{where}: bad sample name {name!r}")
            sex = row.get("sex") or None
            if sex not in (None, "F", "M"):
                raise SamplesError(f"{where}: sex must be F, M or empty, not {sex!r}")
            run = {}
            for r in ("r1", "r2"):
                value = row[r]
                if not value:
                    raise SamplesError(f"{where}: {r} is empty")
                run[r] = value if is_url(value) else os.path.normpath(
                    os.path.join(base, value))
                md5 = row.get(f"{r}_md5") or None
                if md5 is not None and not MD5.match(md5):
                    raise SamplesError(f"{where}: {r}_md5 is not an md5 sum")
                run[f"{r}_md5"] = md5
                size = row.get(f"{r}_bytes") or None
                try:
                    run[f"{r}_bytes"] = int(size) if size is not None else None
                except ValueError:
                    raise SamplesError(f"{where}: {r}_bytes is not a number") from None
            entry = samples.setdefault(name, {"sex": sex, "runs": []})
            if entry["sex"] != sex:
                raise SamplesError(f"{where}: sample {name} has different sexes "
                                   f"on different lines")
            entry["runs"].append(run)
    if not samples:
        raise SamplesError(f"{path}: no samples")
    return samples


def total_bytes(sample):
    """Total size of a sample's FASTQ files: given, or of the local files."""
    total = 0
    for run in sample["runs"]:
        for r in ("r1", "r2"):
            size = run[f"{r}_bytes"]
            if size is None:
                if is_url(run[r]):
                    raise SamplesError(f"{run[r]}: give {r}_bytes for a URL "
                                       f"(ENA's fastq_bytes), to choose the "
                                       f"number of mapping shards")
                size = os.path.getsize(run[r])
            total += size
    return total


# -- converters --------------------------------------------------------------

def _https(path):
    if is_url(path):
        return re.sub(r"^ftp://", "https://", path)
    return "https://" + path


def _write(rows, out):
    rows = sorted(rows, key=lambda r: r["sample"])
    out.write("\t".join(COLUMNS) + "\n")
    for r in rows:
        out.write("\t".join(str(r.get(c, "")) for c in COLUMNS) + "\n")


def from_panel(path, column=None, value=None):
    """Supplementary table 2 of the panel: one line per FASTQ file."""
    runs = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            if column and row[column] != value:
                continue
            key = (row["PDGP_ID"], row["RUN_ACCESSION"])
            run = runs.setdefault(key, {"sample": row["PDGP_ID"],
                                        "sex": row["GENETIC_SEX"].strip()})
            r = {"R1": "r1", "R2": "r2"}[row["R1_OR_R2"]]
            run[r] = _https(row["FASTQ_FTP"])
            run[f"{r}_md5"] = row["FASTQ_MD5"]
            run[f"{r}_bytes"] = row["FASTQ_BYTES"]
    rows = list(runs.values())
    for r in rows:
        if r["sex"] not in ("F", "M"):
            r["sex"] = ""
        if "r1" not in r or "r2" not in r:
            raise SamplesError(f"{path}: run of {r['sample']} lacks R1 or R2")
    return rows


def from_ena(path):
    """An ENA file report: one line per run, paired files separated by ';'."""
    rows = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            files = row["fastq_ftp"].split(";")
            md5s = row["fastq_md5"].split(";")
            sizes = row["fastq_bytes"].split(";")
            # paired runs: _1 and _2 (and sometimes an unpaired file first)
            paired = [i for i, p in enumerate(files)
                      if re.search(r"_[12]\.f(ast)?q\.gz$", p)]
            if len(paired) != 2:
                raise SamplesError(f"{path}: run {row.get('run_accession', '?')} "
                                   f"is not paired-end: {row['fastq_ftp']}")
            i, j = paired
            rows.append({"sample": row["sample_alias"], "sex": "",
                         "r1": _https(files[i]), "r2": _https(files[j]),
                         "r1_md5": md5s[i], "r2_md5": md5s[j],
                         "r1_bytes": sizes[i], "r2_bytes": sizes[j]})
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Make a sample table (see the module docstring).")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("from-panel", help="from the panel's supplementary table 2")
    p.add_argument("table")
    p.add_argument("--column", help="select lines by this column (e.g. BAM_FOLDER)")
    p.add_argument("--value", help="... having this value")
    p = sub.add_parser("from-ena", help="from an ENA file report")
    p.add_argument("table")
    p = sub.add_parser("check", help="read a sample table and report problems")
    p.add_argument("table")
    args = parser.parse_args(argv)
    if args.command == "from-panel":
        if bool(args.column) != bool(args.value):
            parser.error("--column and --value go together")
        _write(from_panel(args.table, args.column, args.value), sys.stdout)
    elif args.command == "from-ena":
        _write(from_ena(args.table), sys.stdout)
    else:
        samples = read(args.table)
        print(f"{len(samples)} samples, "
              f"{sum(len(s['runs']) for s in samples.values())} runs")


if __name__ == "__main__":
    main()
