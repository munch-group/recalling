#!/usr/bin/env bash
# Turn the reads of M2's second run into a BAM like those of sequencing
# centres (bwa mem -M, coordinate-sorted, duplicates marked but kept), and
# remove their FASTQs. Every 50th pair is there twice, as a duplicate would
# be. Run after make_example.py, in the module's folder:
#
#     pixi run -e tool bash data/example/make_bam.sh data/example
set -euo pipefail
cd "$1"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
zcat reference.fa.gz > "$tmp/ref.fa"
bwa index "$tmp/ref.fa" 2> /dev/null
for r in 1 2; do
  zcat "M2_run2_R$r.fastq.gz" | awk '{ rec = rec $0 "\n" } NR % 4 == 0 {
      printf "%s", rec
      if (NR % 200 == 0) { sub(/^@/, "@dup_", rec); printf "%s", rec }
      rec = "" }' > "$tmp/R$r.fastq"
done
bwa mem -M -R '@RG\tID:M2_run2\tSM:M2\tLB:M2\tPL:ILLUMINA' \
    "$tmp/ref.fa" "$tmp/R1.fastq" "$tmp/R2.fastq" 2> /dev/null |
  samtools fixmate -m - - | samtools sort -T "$tmp/s" - |
  samtools markdup --no-PG - "$tmp/M2_run2.bam"
samtools view -H "$tmp/M2_run2.bam" | grep -v '^@PG' > "$tmp/header.sam"  # no paths
samtools reheader -P "$tmp/header.sam" "$tmp/M2_run2.bam" > M2_run2.bam
samtools flagstat M2_run2.bam
rm M2_run2_R1.fastq.gz M2_run2_R2.fastq.gz
