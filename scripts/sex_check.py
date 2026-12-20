"""
Genetic sex from coverage, and candidate X contigs.

    sex_check.py --regions REGIONS --samples SAMPLES.tsv \
        --coverage NAME=FILE [--coverage ...] [--min-length 1000000] \
        --out-samples samples.tsv --out-regions regions.suggested.tsv

Each sample's depth per region (from coverage.py) is divided by its median
depth over the autosomal regions (ploidy 2/2) of at least --min-length
bases. Then:

- per sample: `x_ratio` and `y_ratio`, the length-weighted mean relative
  depth of the regions the table gives as non-PAR X (ploidy 2/1) and Y
  (0/1), and the suggested sex: M if x_ratio < 0.75, F otherwise (empty
  when the table has no X). `reported_sex` is the sample table's `sex`.
- candidate X contigs, as the panel's find_chrX.py found them: autosomal
  regions of at least --min-length bases whose relative depth is below 0.75
  in more than half the males and at least 0.75 in more than half the
  females, by reported sex (so only when the table gives sexes for both).
  `regions.suggested.tsv` is the regions table with these set to 2/1.

Check both files before copying the suggestions into the sample table and
the analysis's `regions`: PAR boundaries, Y and mitochondria in particular
need a person's judgement.
"""

import argparse
import csv
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import regions as regions_table  # noqa: E402
import samples as sample_table  # noqa: E402

THRESHOLD = 0.75


def read_coverage(path):
    with open(path, newline="") as f:
        return {(r["chrom"], int(r["start"]), int(r["end"])): float(r["mean_depth"])
                for r in csv.DictReader(f, delimiter="\t")}


def key(r):
    return (r["chrom"], r["start"], r["end"])


def weighted_mean(rel, rows):
    total = sum(r["end"] - r["start"] for r in rows)
    if not total:
        return None
    return sum(rel[key(r)] * (r["end"] - r["start"]) for r in rows) / total


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--regions", required=True)
    p.add_argument("--samples", required=True)
    p.add_argument("--coverage", action="append", required=True, metavar="NAME=FILE")
    p.add_argument("--min-length", type=float, default=1e6)
    p.add_argument("--out-samples", required=True)
    p.add_argument("--out-regions", required=True)
    args = p.parse_args(argv)

    rows = regions_table.read(args.regions)
    reported = {name: s["sex"] for name, s in sample_table.read(args.samples).items()}
    autosomes = [r for r in rows if r["female_ploidy"] == 2 and r["male_ploidy"] == 2]
    long_autosomes = [r for r in autosomes if r["end"] - r["start"] >= args.min_length]
    if not long_autosomes:
        long_autosomes = sorted(autosomes, key=lambda r: r["start"] - r["end"])[:1]
    x_rows = [r for r in rows if (r["female_ploidy"], r["male_ploidy"]) == (2, 1)]
    y_rows = [r for r in rows if (r["female_ploidy"], r["male_ploidy"]) == (0, 1)]

    relative = {}
    with open(args.out_samples + ".tmp", "w") as out:
        out.write("sample\treported_sex\tsuggested_sex\tautosomal_depth\t"
                  "x_ratio\ty_ratio\tagrees\n")
        for item in args.coverage:
            name, _, path = item.partition("=")
            depth = read_coverage(path)
            auto = statistics.median(depth[key(r)] for r in long_autosomes)
            rel = {k: (v / auto if auto else 0.0) for k, v in depth.items()}
            relative[name] = rel
            x = weighted_mean(rel, x_rows)
            y = weighted_mean(rel, y_rows)
            suggested = "" if x is None else ("M" if x < THRESHOLD else "F")
            rep = reported.get(name) or ""
            agrees = "" if not (rep and suggested) else ("yes" if rep == suggested else "NO")
            fmt = lambda v: "" if v is None else f"{v:.3f}"  # noqa: E731
            out.write(f"{name}\t{rep}\t{suggested}\t{auto:.2f}\t{fmt(x)}\t{fmt(y)}\t"
                      f"{agrees}\n")
    os.replace(args.out_samples + ".tmp", args.out_samples)

    males = [n for n in relative if reported.get(n) == "M"]
    females = [n for n in relative if reported.get(n) == "F"]
    suggested_rows = []
    found = 0
    for r in rows:
        r = dict(r)
        if (males and females and (r["female_ploidy"], r["male_ploidy"]) == (2, 2)
                and r["end"] - r["start"] >= args.min_length):
            low_m = sum(relative[n][key(r)] < THRESHOLD for n in males)
            high_f = sum(relative[n][key(r)] >= THRESHOLD for n in females)
            if low_m > len(males) / 2 and high_f > len(females) / 2:
                r["male_ploidy"] = 1
                found += 1
        suggested_rows.append(r)
    with open(args.out_regions + ".tmp", "w") as f:
        regions_table.write(suggested_rows, f)
    os.replace(args.out_regions + ".tmp", args.out_regions)
    why = "" if males and females else " (needs reported sexes of both kinds)"
    print(f"{len(relative)} samples; {found} candidate X region(s){why}")


if __name__ == "__main__":
    main()
