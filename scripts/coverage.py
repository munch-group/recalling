"""
Mean read depth per region of a regions table, for one BAM.

    coverage.py REGIONS BAM OUTPUT

Writes a TSV with the columns region, chrom, start, end, length, depth_sum
and mean_depth (depth_sum / length; samtools bedcov counts the bases of
reads that pass its default filters). The panel computed depth per region
with samtools depth for the same purpose: the sex check and coverage QC.
"""

import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import regions as regions_table  # noqa: E402


def main(regions_path, bam, output):
    rows = regions_table.read(regions_path)
    with tempfile.NamedTemporaryFile("w", suffix=".bed", delete=False) as bed:
        for r in rows:
            bed.write(f"{r['chrom']}\t{r['start']}\t{r['end']}\t{r['region']}\n")
    try:
        out = subprocess.run(["samtools", "bedcov", bed.name, bam], check=True,
                             stdout=subprocess.PIPE, universal_newlines=True).stdout
    finally:
        os.unlink(bed.name)
    with open(output, "w") as f:
        f.write("region\tchrom\tstart\tend\tlength\tdepth_sum\tmean_depth\n")
        for line in out.splitlines():
            chrom, start, end, region, depth = line.split("\t")[:5]
            length = int(end) - int(start)
            f.write(f"{region}\t{chrom}\t{start}\t{end}\t{length}\t{depth}\t"
                    f"{int(depth) / length:.4f}\n")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
