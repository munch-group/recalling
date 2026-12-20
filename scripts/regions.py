"""
The regions table: which parts of a reference are called with which ploidy,
in which batch.

A tab-separated file with a header line and the columns

    region  chrom  start  end  batch  female_ploidy  male_ploidy

one line per region: `start` is 0-based and `end` exclusive (BED-style), a
region is a whole contig or part of one (e.g. a pseudoautosomal region), a
batch groups regions that are called together, and the ploidies say how many
copies females and males carry (autosomes 2/2, non-PAR X 2/1, Y 0/1,
mitochondria 1/1). This is the format of the primate diversity panel.

recalling_workflow.py imports this file when the workflow is defined, and
the targets run it, so that both derive the same calling sets and
genotyping chunks from the same table. Standard library only.

Usage (as the targets run it):

    regions.py draft FAI OUTPUT [--batch-length N] [--special CONTIG=chrX ...]
    regions.py calling REGIONS SEX BATCH PLOIDY            > .intervals
    regions.py chunk REGIONS BATCH FPLOIDY MPLOIDY INDEX \
        --chunk-size N --segments-per-group N              > .intervals
    regions.py bed REGIONS                                 > .bed
"""

import argparse
import csv
import sys

COLUMNS = ["region", "chrom", "start", "end", "batch", "female_ploidy", "male_ploidy"]

#: Ploidies (female, male) of the special contigs in a draft table.
SPECIAL_PLOIDY = {"chrX": (2, 1), "chrY": (0, 1), "chrM": (1, 1)}


class RegionsError(ValueError):
    pass


def read(path):
    """The rows of a regions table, as dicts with int coordinates and ploidies."""
    with open(path, newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise RegionsError(f"{path}: missing column(s) {', '.join(missing)} "
                               f"(expected: {' '.join(COLUMNS)})")
        rows = []
        for n, row in enumerate(reader, start=2):
            try:
                r = {"region": row["region"], "chrom": row["chrom"],
                     "start": int(row["start"]), "end": int(row["end"]),
                     "batch": row["batch"],
                     "female_ploidy": int(row["female_ploidy"]),
                     "male_ploidy": int(row["male_ploidy"])}
            except (TypeError, ValueError) as e:
                raise RegionsError(f"{path}, line {n}: {e}") from None
            if not 0 <= r["start"] < r["end"]:
                raise RegionsError(f"{path}, line {n}: start must be >= 0 and "
                                   f"less than end")
            if not (0 <= r["female_ploidy"] <= 2 and 0 <= r["male_ploidy"] <= 2):
                raise RegionsError(f"{path}, line {n}: ploidies must be 0, 1 or 2")
            rows.append(r)
    if not rows:
        raise RegionsError(f"{path}: no regions")
    return rows


def write(rows, f):
    f.write("\t".join(COLUMNS) + "\n")
    for r in rows:
        f.write("\t".join(str(r[c]) for c in COLUMNS) + "\n")


def draft(fai_lines, batch_length=30_000_000, special=None):
    """
    A first regions table from a FASTA index: one region per contig, in the
    index's order, batches of about `batch_length` bases (as the panel's
    make_regions_file.py made them), ploidy 2/2 except for the contigs in
    `special` ({contig: 'chrX' | 'chrY' | 'chrM'}).
    """
    special = special or {}
    rows, batch, length = [], 0, 0
    for line in fai_lines:
        if not line.strip():
            continue
        name, size = line.split("\t")[:2]
        if length > batch_length:
            batch, length = batch + 1, 0
        f, m = SPECIAL_PLOIDY[special[name]] if name in special else (2, 2)
        rows.append({"region": name, "chrom": name, "start": 0, "end": int(size),
                     "batch": str(batch), "female_ploidy": f, "male_ploidy": m})
        length += int(size)
    return rows


def batches(rows):
    """Batch names in order of first appearance."""
    return list(dict.fromkeys(r["batch"] for r in rows))


def _ploidy(row, sex):
    return row["female_ploidy"] if sex == "F" else row["male_ploidy"]


def calling_sets(rows, sex):
    """
    {(batch, ploidy): [row, ...]}: the HaplotypeCaller runs for one sample of
    sex 'F' or 'M', one per batch and ploidy (regions of ploidy 0 are not
    called).
    """
    sets = {}
    for r in rows:
        p = _ploidy(r, sex)
        if p:
            sets.setdefault((r["batch"], p), []).append(r)
    return sets


def genotyping_classes(rows, sexes):
    """
    {(batch, female_ploidy, male_ploidy): [row, ...]}: the joint genotyping
    classes of a cohort whose samples have `sexes` ('F'/'M'). A class with
    no sample of non-zero ploidy (e.g. chrY without males) is left out.
    """
    present = set(sexes)
    classes = {}
    for r in rows:
        f, m = r["female_ploidy"], r["male_ploidy"]
        if ("F" in present and f) or ("M" in present and m):
            classes.setdefault((r["batch"], f, m), []).append(r)
    return classes


def chunks(rows, chunk_size, segments_per_group):
    """
    The genotyping chunks of a class, each a list of 1-based inclusive
    (chrom, start, end) intervals: a region longer than `chunk_size` is cut
    into pieces of `chunk_size` bases, one chunk each; shorter regions are
    grouped, up to `segments_per_group` in a chunk (as in the panel's
    make_geno_metadata.py and workflow.py).
    """
    long_chunks, short = [], []
    for r in sorted(rows, key=lambda r: (r["chrom"], r["start"])):
        start, end = r["start"] + 1, r["end"]
        if end - start + 1 > chunk_size:
            for s in range(start, end + 1, chunk_size):
                long_chunks.append([(r["chrom"], s, min(s + chunk_size - 1, end))])
        else:
            short.append((r["chrom"], start, end))
    groups = [short[i:i + segments_per_group]
              for i in range(0, len(short), segments_per_group)]
    return long_chunks + groups


def intervals_text(intervals):
    return "".join(f"{c}:{s}-{e}\n" for c, s, e in intervals)


def _class_rows(rows, batch, f, m):
    return [r for r in rows if r["batch"] == batch
            and r["female_ploidy"] == f and r["male_ploidy"] == m]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("draft", help="a first regions table from a .fai")
    p.add_argument("fai")
    p.add_argument("output")
    p.add_argument("--batch-length", type=int, default=30_000_000)
    p.add_argument("--special", action="append", default=[],
                   metavar="CONTIG=chrX|chrY|chrM")
    p = sub.add_parser("calling", help="intervals of one HaplotypeCaller run")
    p.add_argument("regions")
    p.add_argument("sex", choices=["F", "M"])
    p.add_argument("batch")
    p.add_argument("ploidy", type=int)
    p = sub.add_parser("chunk", help="intervals of one genotyping chunk")
    p.add_argument("regions")
    p.add_argument("batch")
    p.add_argument("female_ploidy", type=int)
    p.add_argument("male_ploidy", type=int)
    p.add_argument("index", type=int, help="0-based")
    p.add_argument("--chunk-size", type=int, required=True)
    p.add_argument("--segments-per-group", type=int, required=True)
    p = sub.add_parser("bed", help="the regions as BED (chrom start end region)")
    p.add_argument("regions")
    args = parser.parse_args(argv)

    if args.command == "draft":
        special = {}
        for item in args.special:
            contig, _, kind = item.partition("=")
            if kind not in SPECIAL_PLOIDY:
                parser.error(f"--special {item}: expected CONTIG=chrX, chrY or chrM")
            special[contig] = kind
        with open(args.fai) as f:
            rows = draft(f, args.batch_length, special)
        unknown = set(special) - {r["chrom"] for r in rows}
        if unknown:
            sys.exit(f"special contigs not in {args.fai}: {', '.join(sorted(unknown))}")
        with open(args.output, "w") as f:
            write(rows, f)
        return
    rows = read(args.regions)
    if args.command == "calling":
        sets = calling_sets(rows, args.sex)
        key = (args.batch, args.ploidy)
        if key not in sets:
            sys.exit(f"no regions of batch {args.batch} with ploidy {args.ploidy} "
                     f"for sex {args.sex}")
        sys.stdout.write(intervals_text((r["chrom"], r["start"] + 1, r["end"])
                                        for r in sets[key]))
    elif args.command == "chunk":
        found = chunks(_class_rows(rows, args.batch, args.female_ploidy,
                                   args.male_ploidy),
                       args.chunk_size, args.segments_per_group)
        if not 0 <= args.index < len(found):
            sys.exit(f"chunk {args.index} does not exist ({len(found)} chunks)")
        sys.stdout.write(intervals_text(found[args.index]))
    elif args.command == "bed":
        for r in rows:
            sys.stdout.write(f"{r['chrom']}\t{r['start']}\t{r['end']}\t{r['region']}\n")


if __name__ == "__main__":
    main()
