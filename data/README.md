# Example data

`example/`: a small simulated data set for the example analysis in
`analyses.yml` and the smoke run, made by `example/make_example.py`
(seeded, standard library only; the command is in its docstring):

- `reference.fa.gz`: chr1 (60 kb), chr2 (30 kb), three 3 kb scaffolds, chrX
  (40 kb, the first 8 kb pseudoautosomal), chrY (10 kb, without the PAR),
  chrM (4 kb) and a 600 bp contig the module drops.
- reads (2 x 100 bp, 8x) of two females (F1, F2) and two males (M1, M2;
  M2 in two runs, the second as a BAM, made by `example/make_bam.sh`), with
  shared SNPs; `samples.tsv` lists them.
- `regions.tsv`: the regions table: autosomes and scaffolds in batch 0
  (2/2), the PAR (2/2), the rest of chrX (2/1), chrY (0/1) and chrM (1/1)
  in batch 1.

Small example data belongs here, so that CI can run the whole workflow. Real
data does not: refer to it by path or URL in analyses.yml and the sample
table, with md5 sums (see the docs page on reproducibility).
