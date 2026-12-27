"""
Simulate the example data: a small reference and paired-end reads for two
females and two males (seeded; standard library only).

    python data/example/make_example.py data/example

The reference has two autosomes (chr1, chr2), three short scaffolds, an X
whose first 8 kb are pseudoautosomal (PAR), a Y without the PAR (as in most
assemblies), a mitochondrial genome and a 600 bp contig that the module
drops (min_contig_length: 1000). Each sample has two haplotypes with shared
SNPs (one site per 500 bp, alternative allele frequency 0.5): females carry
two X's; males an X and a Y, whose PAR is the X's, so their reads from it
map to chrX. The mitochondria are haploid. Reads: 2 x 100 bp, fragments of
300 +- 30 bp, 4x per haplotype, 0.2% errors. M2 is sequenced in two runs. The
second is used as a BAM: run make_bam.sh after this, which makes it.
"""

import gzip
import random
import sys
from pathlib import Path

CONTIGS = [("chr1", 60_000), ("chr2", 30_000), ("scaffold_1", 3_000),
           ("scaffold_2", 3_000), ("scaffold_3", 3_000), ("chrX", 40_000),
           ("chrY", 10_000), ("chrM", 4_000), ("tiny_1", 600)]
PAR = 8_000
SAMPLES = {"F1": "F", "F2": "F", "M1": "M", "M2": "M"}
RUNS = {"M2": 2}
AS_BAM = "M2_run2"
READ, FRAGMENT, SD, DEPTH, ERROR = 100, 300, 30, 4, 0.002
COMPLEMENT = str.maketrans("ACGT", "TGCA")


def main(out):
    out = Path(out)
    rng = random.Random(20261220)
    ref = {name: "".join(rng.choice("ACGT") for _ in range(n)) for name, n in CONTIGS}
    with gzip.GzipFile(out / "reference.fa.gz", "wb", mtime=0) as f:
        for name, seq in ref.items():
            f.write(f">{name} simulated\n".encode())
            for i in range(0, len(seq), 60):
                f.write((seq[i:i + 60] + "\n").encode())

    # shared SNPs: position -> alternative base
    snps = {name: {p: rng.choice([b for b in "ACGT" if b != seq[p]])
                   for p in range(250, len(seq), 500)} for name, seq in ref.items()}

    def haplotype(name):
        seq = list(ref[name])
        for p, alt in snps[name].items():
            if rng.random() < 0.5:
                seq[p] = alt
        return "".join(seq)

    lines = ["sample\tsex\tr1\tr2\tbam"]
    for sample, sex in SAMPLES.items():
        pieces = []  # haploid sequences to sample reads from
        for _ in range(2):
            pieces += [haplotype(n) for n, _ in CONTIGS
                       if n not in ("chrX", "chrY", "chrM")]
        pieces.append(haplotype("chrX"))
        if sex == "F":
            pieces.append(haplotype("chrX"))
        else:
            pieces.append(haplotype("chrX")[:PAR])
            pieces.append(haplotype("chrY"))
        pieces += [haplotype("chrM")] * 2  # haploid, at the autosomes' depth
        pairs = []
        for seq in pieces:
            for _ in range(DEPTH * len(seq) // (2 * READ)):
                size = min(len(seq), max(2 * READ, int(rng.gauss(FRAGMENT, SD))))
                start = rng.randrange(len(seq) - size + 1)
                frag = seq[start:start + size]
                if rng.random() < 0.5:
                    frag = frag.translate(COMPLEMENT)[::-1]
                pairs.append((frag[:READ], frag[-READ:].translate(COMPLEMENT)[::-1]))
        rng.shuffle(pairs)

        def noisy(read):
            return "".join(rng.choice([b for b in "ACGT" if b != c])
                           if rng.random() < ERROR else c for c in read)

        n_runs = RUNS.get(sample, 1)
        for run in range(1, n_runs + 1):
            tag = f"{sample}_run{run}" if n_runs > 1 else sample
            part = pairs[run - 1::n_runs]
            files = [f"{tag}_R1.fastq.gz", f"{tag}_R2.fastq.gz"]
            for k, name in enumerate(files):
                with gzip.GzipFile(out / name, "wb", mtime=0) as f:
                    for i, pair in enumerate(part):
                        f.write(f"@{tag}:{i}\n{noisy(pair[k])}\n+\n{'I' * READ}\n".encode())
            lines.append(f"{sample}\t{sex}\t\t\t{tag}.bam" if tag == AS_BAM
                         else f"{sample}\t{sex}\t{files[0]}\t{files[1]}\t")
    (out / "samples.tsv").write_text("\n".join(lines) + "\n")

    regions = [("chr1", "chr1", 0, 60_000, 0, 2, 2), ("chr2", "chr2", 0, 30_000, 0, 2, 2)]
    regions += [(f"scaffold_{i}", f"scaffold_{i}", 0, 3_000, 0, 2, 2) for i in (1, 2, 3)]
    regions += [("chrX_PAR", "chrX", 0, PAR, 1, 2, 2), ("chrX", "chrX", PAR, 40_000, 1, 2, 1),
                ("chrY", "chrY", 0, 10_000, 1, 0, 1), ("chrM", "chrM", 0, 4_000, 1, 1, 1)]
    with open(out / "regions.tsv", "w") as f:
        f.write("region\tchrom\tstart\tend\tbatch\tfemale_ploidy\tmale_ploidy\n")
        for r in regions:
            f.write("\t".join(map(str, r)) + "\n")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent)
