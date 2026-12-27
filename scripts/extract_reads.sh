#!/usr/bin/env bash
# The reads of a BAM of paired reads as two gzipped FASTQs, mates in the same
# order in both.
#
# usage: extract_reads.sh BAM R1.fastq.gz R2.fastq.gz TMPDIR THREADS
#
# Every read is taken once, as it was sequenced: from its primary alignment
# (which must not be hard-clipped), duplicates, unmapped reads and reads that
# failed vendor checks included, with the original qualities (OQ) where the
# BAM has them. Reads without their mate in the BAM are left out and counted.
# If that is more than a tenth of them, or the BAM is truncated or has reads
# of several samples, it fails. The FASTQs appear only when complete.
# TMPDIR needs about as much space as the BAM.
set -euo pipefail
bam=$1 r1=$2 r2=$3 tmp=$4 threads=$5

samtools quickcheck -v "$bam" || { echo "$bam is truncated or not a BAM" >&2; exit 1; }
samples=$(samtools view -H "$bam" | sed -n 's/^@RG.*\tSM:\([^\t]*\).*/\1/p' | sort -u | wc -l)
if [ "$samples" -gt 1 ]; then
  echo "$bam has reads of $samples samples: split it by sample first" >&2
  exit 1
fi

part1=${r1%.fastq.gz}.part.fastq.gz part2=${r2%.fastq.gz}.part.fastq.gz
if ! samtools collate -@ "$threads" -u -O "$bam" "$tmp/collate" |
     samtools fastq -@ "$threads" -n -O -1 "$part1" -2 "$part2" \
       -s "$tmp/single.fastq" -0 "$tmp/other.fastq" - 2> "$tmp/fastq.log"; then
  cat "$tmp/fastq.log" >&2
  exit 1
fi
total=$(sed -n 's/.*processed \([0-9]*\) reads.*/\1/p' "$tmp/fastq.log")
alone=$(( $(cat "$tmp/single.fastq" "$tmp/other.fastq" | wc -l) / 4 ))
echo "$bam: $total reads, of which $alone left out because their mate is missing" >&2
if [ "$total" -eq 0 ] || [ $((alone * 10)) -gt "$total" ]; then
  echo "too few read pairs: this needs a complete BAM of paired reads" >&2
  exit 1
fi
rm "$tmp/single.fastq" "$tmp/other.fastq"
mv "$part1" "$r1"
mv "$part2" "$r2"
