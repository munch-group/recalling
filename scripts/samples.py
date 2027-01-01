"""
The sample table: which reads belong to which sample, and each sample's sex.

A tab-separated file with a header line, one line per sequencing run (a
pair of FASTQ files, or a BAM file to take the reads from):

    sample  sex  r1  r2  r1_md5  r2_md5  r1_bytes  r2_bytes  bam  bam_md5  bam_bytes

Only `sample`, and `r1` and `r2` or `bam`, are needed.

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
- `bam`: a BAM file of paired reads, instead of `r1` and `r2` (empty then): a
  path. The `extract` target makes FASTQ files from it. `bam_md5` (optional)
  is its md5, and `bam_bytes` (optional) its size, used like `r1_bytes`. With
  it, the workflow can be defined where the BAM is not, as in CI.

recalling_workflow.py imports this file when the workflow is defined.
Standard library only. As a program it makes a sample table from other
tables (the lines are sorted by sample):

    samples.py from-panel supplementary_table_2.txt [--column BAM_FOLDER --value X] > samples.tsv
    samples.py from-ena filereport.tsv > samples.tsv
    samples.py from-accessions ids.txt > samples.tsv

`from-panel` reads the primate diversity panel's supplementary table 2 (one
line per FASTQ file; sex from GENETIC_SEX); `from-ena` reads an ENA file
report with the fields sample_alias, fastq_ftp, fastq_md5 and fastq_bytes,
e.g. saved from
https://www.ebi.ac.uk/ena/portal/api/filereport?accession=PRJEB59576&result=read_run&fields=sample_alias,fastq_ftp,fastq_md5,fastq_bytes
`from-accessions` looks samples up at ENA (needs the network), which has the
public runs of SRA too. ids.txt (`-`: stdin) has one line per sample: a
sample name as submitted (PD_0199) or an accession of a sample (SAMEA...,
SAMN..., ERS..., SRS...), run, experiment or study; and optionally, after
tabs, the name to use and the sex. All turn the FTP paths into https URLs.
"""

import argparse
import csv
import os
import re
import sys

COLUMNS = ["sample", "sex", "r1", "r2", "r1_md5", "r2_md5", "r1_bytes", "r2_bytes"]
#: Columns for reads in BAM files, which the converters below do not write.
BAM_COLUMNS = ["bam", "bam_md5", "bam_bytes"]
URL = re.compile(r"^(https?|ftp)://")
NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
MD5 = re.compile(r"^[0-9a-f]{32}$")


class SamplesError(ValueError):
    pass


def is_url(value):
    return bool(URL.match(value))


def _bytes(row, column, where):
    """The file size in a column of a line of the table, None if not given."""
    size = row.get(column) or None
    try:
        return int(size) if size is not None else None
    except ValueError:
        raise SamplesError(f"{where}: {column} is not a number") from None


def read(path):
    """
    {sample: {"sex": 'F'|'M'|None, "runs": [run, ...]}} in the table's order;
    each run a dict with r1, r2, bam (local paths made relative to the table's
    folder are returned as absolute paths), md5s and bytes (None if not
    given). A run has either r1 and r2 or bam.
    """
    base = os.path.dirname(os.path.abspath(path))
    samples = {}
    with open(path, newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        fields = reader.fieldnames or []
        reads = ["bam"] if "bam" in fields else ["r1", "r2"]
        missing = [c for c in ["sample", *reads] if c not in fields]
        if missing:
            raise SamplesError(f"{path}: missing column(s) {', '.join(missing)}")
        allowed = COLUMNS + BAM_COLUMNS
        unknown = [c for c in fields if c not in allowed]
        if unknown:
            raise SamplesError(f"{path}: unknown column(s) {', '.join(unknown)} "
                               f"(allowed: {' '.join(allowed)})")
        for n, row in enumerate(reader, start=2):
            row = {k: (v or "").strip() for k, v in row.items() if k}
            where = f"{path}, line {n}"
            name = row["sample"]
            if not NAME.match(name):
                raise SamplesError(f"{where}: bad sample name {name!r}")
            sex = row.get("sex") or None
            if sex not in (None, "F", "M"):
                raise SamplesError(f"{where}: sex must be F, M or empty, not {sex!r}")
            run = {"r1": None, "r2": None, "bam": row.get("bam") or None}
            if run["bam"]:
                if row.get("r1") or row.get("r2"):
                    raise SamplesError(f"{where}: give r1 and r2, or bam, not both")
                if is_url(run["bam"]) or not run["bam"].endswith(".bam"):
                    raise SamplesError(f"{where}: bam must be the path of a .bam file, "
                                       f"not {run['bam']!r}")
                run["bam"] = os.path.normpath(os.path.join(base, run["bam"]))
            run["bam_md5"] = row.get("bam_md5") or None
            if run["bam_md5"] is not None and not MD5.match(run["bam_md5"]):
                raise SamplesError(f"{where}: bam_md5 is not an md5 sum")
            run["bam_bytes"] = _bytes(row, "bam_bytes", where)
            for r in ("r1", "r2"):
                if run["bam"]:
                    run[f"{r}_md5"] = run[f"{r}_bytes"] = None
                    continue
                value = row.get(r)
                if not value:
                    raise SamplesError(f"{where}: {r} is empty")
                run[r] = value if is_url(value) else os.path.normpath(
                    os.path.join(base, value))
                md5 = row.get(f"{r}_md5") or None
                if md5 is not None and not MD5.match(md5):
                    raise SamplesError(f"{where}: {r}_md5 is not an md5 sum")
                run[f"{r}_md5"] = md5
                run[f"{r}_bytes"] = _bytes(row, f"{r}_bytes", where)
            entry = samples.setdefault(name, {"sex": sex, "runs": []})
            if entry["sex"] != sex:
                raise SamplesError(f"{where}: sample {name} has different sexes "
                                   f"on different lines")
            entry["runs"].append(run)
    if not samples:
        raise SamplesError(f"{path}: no samples")
    return samples


def total_bytes(sample):
    """
    Total size of a sample's read files: given, or of the local files. A BAM
    file counts as is: it is about as large as its reads as gzipped FASTQ.
    """
    total = 0
    for run in sample["runs"]:
        if run["bam"]:
            size = run["bam_bytes"]
            total += os.path.getsize(run["bam"]) if size is None else size
            continue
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


def _ena_run(row):
    """The sample table's r1, r2, md5s and sizes of a line of an ENA report."""
    files = (row["fastq_ftp"] or "").split(";")
    md5s = (row["fastq_md5"] or "").split(";")
    sizes = (row["fastq_bytes"] or "").split(";")
    # paired runs: _1 and _2 (and sometimes an unpaired file first)
    paired = [i for i, p in enumerate(files) if re.search(r"_[12]\.f(ast)?q\.gz$", p)]
    if files == [""]:
        raise SamplesError("has no FASTQ files at ENA")
    if len(paired) != 2:
        raise SamplesError("is not paired-end")
    i, j = paired
    return {"r1": _https(files[i]), "r2": _https(files[j]),
            "r1_md5": md5s[i], "r2_md5": md5s[j],
            "r1_bytes": sizes[i], "r2_bytes": sizes[j]}


def from_ena(path):
    """An ENA file report: one line per run, paired files separated by ';'."""
    rows = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            try:
                run = _ena_run(row)
            except SamplesError as e:
                raise SamplesError(
                    f"{path}: run {row.get('run_accession', '?')} {e}") from None
            rows.append({"sample": row["sample_alias"], "sex": "", **run})
    return rows


ENA_SEARCH = "https://www.ebi.ac.uk/ena/portal/api/search"
ENA_FIELDS = ["run_accession", "experiment_accession", "sample_accession",
              "secondary_sample_accession", "study_accession",
              "secondary_study_accession", "sample_alias", "library_strategy",
              "instrument_platform", "fastq_ftp", "fastq_md5", "fastq_bytes"]
# which field of ENA an accession is looked up in; anything else is a name
ACCESSIONS = [
    (re.compile(r"^SAM(EA|N|D)\d+$"), "sample_accession"),
    (re.compile(r"^[ESD]RS\d+$"), "secondary_sample_accession"),
    (re.compile(r"^[ESD]RR\d+$"), "run_accession"),
    (re.compile(r"^[ESD]RX\d+$"), "experiment_accession"),
    (re.compile(r"^PRJ[A-Z]{2}\d+$"), "study_accession"),
    (re.compile(r"^[ESD]RP\d+$"), "secondary_study_accession"),
]


def _field(identifier):
    for pattern, field in ACCESSIONS:
        if pattern.match(identifier):
            return field
    return "sample_alias"


def _ena_search(query, tries=5):
    """The runs matching a query of ENA's portal, as dicts of ENA_FIELDS."""
    # only needed here, not when the workflow is defined
    import time
    import urllib.error
    import urllib.parse
    import urllib.request
    data = urllib.parse.urlencode({
        "result": "read_run", "query": query, "fields": ",".join(ENA_FIELDS),
        "format": "tsv", "limit": 0}).encode()
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(ENA_SEARCH, data=data, timeout=120) as r:
                text = r.read().decode()
            return list(csv.DictReader(text.splitlines(), delimiter="\t"))
        except (OSError, ValueError) as e:
            status = getattr(e, "code", None)
            hopeless = status is not None and status < 500 and status != 429
            if hopeless or attempt == tries:
                raise SamplesError(f"ENA's search failed: {e}") from None
            print(f"ENA: {e}; trying again", file=sys.stderr)
            time.sleep(2 ** attempt)


def read_identifiers(lines):
    """[(identifier, name or None, sex or '')] from lines `id [name [sex]]`."""
    result = []
    for n, line in enumerate(lines, start=1):
        if not line.strip() or line.startswith("#"):
            continue
        cells = [c.strip() for c in line.rstrip("\r\n").split("\t")]
        identifier, name, sex = (cells + ["", ""])[:3]
        if not identifier or len(cells) > 3 or '"' in identifier:
            raise SamplesError(f"line {n}: expected an accession or sample name, and "
                               f"optionally a name and a sex, separated by tabs")
        if name and not NAME.match(name):
            raise SamplesError(f"line {n}: bad sample name {name!r}")
        if sex not in ("", "F", "M"):
            raise SamplesError(f"line {n}: sex must be F, M or empty, not {sex!r}")
        result.append((identifier, name or None, sex))
    if not result:
        raise SamplesError("no accessions or sample names given")
    return result


def from_accessions(identifiers, strategies=("WGS",), study=None, skip_missing=False,
                    search=_ena_search, batch=50):
    """
    The runs of samples given by accession or name (see read_identifiers),
    looked up at ENA, which mirrors the public runs of SRA. Leaves out runs
    that cannot be used and says so on stderr; a sample left with none, not
    found or ambiguous is an error (or left out, with `skip_missing`).
    """
    by_field = {}
    for identifier, _, _ in identifiers:
        by_field.setdefault(_field(identifier), {})[identifier] = []
    for field, found in by_field.items():
        wanted = list(found)
        for k in range(0, len(wanted), batch):
            query = " OR ".join(f'{field}="{i}"' for i in wanted[k:k + batch])
            for row in search(query):
                if row[field] in found:
                    found[row[field]].append(row)

    problems, left_out, rows, owner = [], [], {}, {}
    for identifier, name, sex in identifiers:
        field = _field(identifier)
        runs = by_field[field][identifier]
        if study:
            runs = [r for r in runs if study in (r["study_accession"],
                                                 r["secondary_study_accession"])]
        if not runs:
            problems.append(f"{identifier}: not found at ENA"
                            + (f" in {study}" if study else ""))
            continue
        accessions = sorted({r["sample_accession"] for r in runs})
        if len(accessions) > 1 and (field == "sample_alias" or name):
            studies = sorted({r["study_accession"] for r in runs})
            problems.append(f"{identifier}: {len(accessions)} samples "
                            f"({', '.join(accessions[:5])}; {', '.join(studies[:5])}): "
                            + ("give accessions, or --study" if field == "sample_alias"
                               else "they cannot all be named " + name))
            continue
        used, reasons = 0, {}
        for r in runs:
            run = r["run_accession"]
            try:
                if strategies and r["library_strategy"] not in strategies:
                    raise SamplesError(f"is {r['library_strategy'] or 'of unknown strategy'}, "
                                       f"not {' or '.join(strategies)} (see --strategy)")
                if r["instrument_platform"] != "ILLUMINA":
                    raise SamplesError(f"is {r['instrument_platform']}, not ILLUMINA")
                files = _ena_run(r)
            except SamplesError as e:
                reasons.setdefault(str(e), []).append(run)
                continue
            sample = name or re.sub(r"[^A-Za-z0-9_.-]+", "_",
                                    r["sample_alias"] or r["sample_accession"])
            # one name for several samples only if the list says so
            first = owner.setdefault(sample, (r["sample_accession"], bool(name)))
            if first[0] != r["sample_accession"] and not (name and first[1]):
                raise SamplesError(f"{first[0]} and {r['sample_accession']} are both "
                                   f"named {sample}: give them names in the list")
            row = {"sample": sample, "sex": sex, **files}
            if rows.setdefault(run, row) != row:
                raise SamplesError(f"run {run} is in the list twice, with different "
                                   f"names or sexes")
            used += 1
        (left_out if used else problems).extend(
            f"{identifier}: {bad[0]} {reason}"
            + (f" (and {len(bad) - 1} more runs)" if len(bad) > 1 else "")
            for reason, bad in reasons.items())
    for text in left_out:
        print(f"left out: {text}", file=sys.stderr)
    if problems and not skip_missing:
        raise SamplesError("no usable runs for some samples (--skip-missing leaves them "
                           "out):\n  " + "\n  ".join(problems))
    for text in problems:
        print(f"skipped: {text}", file=sys.stderr)
    if not rows:
        raise SamplesError("no usable runs")
    sexes = {}
    for row in rows.values():
        if sexes.setdefault(row["sample"], row["sex"]) != row["sex"]:
            raise SamplesError(f"{row['sample']} is given different sexes")
    size = sum(int(r["r1_bytes"]) + int(r["r2_bytes"]) for r in rows.values())
    print(f"{len(sexes)} samples, {len(rows)} runs, {size / 1e9:.1f} GB", file=sys.stderr)
    return [rows[run] for run in sorted(rows)]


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
    p = sub.add_parser("from-accessions",
                       help="from sample names or SRA/ENA accessions (asks ENA)")
    p.add_argument("list", help="file (-: stdin) with an accession or sample name per "
                                "line, and optionally the name to use and the sex (tabs)")
    p.add_argument("--strategy", action="append",
                   help="library strategy to use (default WGS; repeatable; 'any': all)")
    p.add_argument("--study", help="only runs of this study (e.g. PRJEB59576)")
    p.add_argument("--skip-missing", action="store_true",
                   help="leave out samples without usable runs instead of failing")
    p = sub.add_parser("check", help="read a sample table and report problems")
    p.add_argument("table")
    args = parser.parse_args(argv)
    if args.command == "from-panel":
        if bool(args.column) != bool(args.value):
            parser.error("--column and --value go together")
        _write(from_panel(args.table, args.column, args.value), sys.stdout)
    elif args.command == "from-ena":
        _write(from_ena(args.table), sys.stdout)
    elif args.command == "from-accessions":
        strategies = args.strategy or ["WGS"]
        try:
            if args.list == "-":
                identifiers = read_identifiers(sys.stdin)
            else:
                with open(args.list) as f:
                    identifiers = read_identifiers(f)
            rows = from_accessions(identifiers,
                                   () if "any" in strategies else strategies,
                                   args.study, args.skip_missing)
        except SamplesError as e:
            sys.exit(f"error: {e}")
        _write(rows, sys.stdout)
    else:
        samples = read(args.table)
        print(f"{len(samples)} samples, "
              f"{sum(len(s['runs']) for s in samples.values())} runs")


if __name__ == "__main__":
    main()
