"""
recalling: read mapping, sex-aware variant calling and joint genotyping with
GATK as a gwf module

This file is the module's entry point. It defines `SCHEMA`, the
configuration the module accepts, and `build()`, which adds the module's
targets to a gwf Workflow. The standalone `workflow.py` and parent projects
both call `build()` through `_gwfmodule.workflow_from_yaml`, with the
module's section of an analyses.yml as `config`.

The pipeline is the one the primate diversity panel was called with
(Pankratov, Pedersen et al., "A Curated Genome-Scale Nucleotide Diversity
Panel of Non-Human Primates"; code by Juraj Bergman, Vasili Pankratov and
Bjarke M. Pedersen, CC BY 4.0), with the same tool versions, rearranged so
that gwf knows every target and output when the workflow is defined:

- per reference: `reference` gets the FASTA (path or URL), optionally masks
  it, drops contigs shorter than `min_contig_length` and indexes it (bwa,
  samtools, GATK dictionary); `regions` drafts a regions table from it.
- per analysis (a cohort of samples on one reference) and sample: `download`
  gets the FASTQs given as URLs, `max_downloads` samples at a time (all there
  is with `download_only`); `extract`
  makes FASTQs from reads given as BAMs, `max_bam_samples` samples at a
  time from there to the finished `bam`; `reads`
  concatenates runs, makes an unmapped BAM
  and splits it into shards; `map` marks adapters and maps each shard
  (bwa mem, MergeBamAlignment); `bam` merges the shards, removes duplicates
  and sorts; `coverage` gives the depth per region. `sex` suggests each
  sample's genetic sex and X contigs from the depths.
- calling, once the analysis has a `regions` table and every sample a sex:
  `call` runs HaplotypeCaller per sample, batch and ploidy (BP_RESOLUTION
  gVCFs); `genotype` imports each chunk of each genotyping class (batch,
  female ploidy, male ploidy) into GenomicsDB and genotypes it with
  GenotypeGVCFs (all sites); `concat` sorts the chunks into one VCF per
  class.

Rules for this file (see the template's README for why):

- Import only the standard library, PyYAML and gwf here. This file runs in
  the parent project's Python; the analysis software belongs in the `tool`
  environment in pixi.toml and runs in the targets' specs via `m.run`.
- Do no work at import time, and keep no global state.
- Name targets with `m.target_name(step, analysis)` and write outputs only
  under `m.path(...)`.
- Give every AnonymousTarget `working_dir=m.workdir`. gwf's default, ".",
  is the folder gwf was started from, not the workflow's folder.
- Start every spec with `m.stamp(...)` of the scripts and configuration files
  it reads, so targets rerun when they change.
"""

import hashlib
import importlib.util
import math
import os
import re
import shlex
import sys
import warnings
from collections import defaultdict
from pathlib import Path

from gwf import AnonymousTarget

COMPONENT_DIR = Path(__file__).parent.resolve()


def _load(path, prefix):
    """A file of this module under a name unique to this copy of the module."""
    name = prefix + hashlib.sha256(str(path).encode()).hexdigest()[:12]
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


gm = _load(COMPONENT_DIR / "_gwfmodule.py", "_gwfmodule_")
#: scripts/regions.py and scripts/samples.py, which both build() and the
#: targets use (standard library only).
regions_table = _load(COMPONENT_DIR / "scripts" / "regions.py", "_recalling_regions_")
sample_table = _load(COMPONENT_DIR / "scripts" / "samples.py", "_recalling_samples_")

DEFAULT_PREFIX = "recalling"
DEFAULT_OUTPUT_DIR = "steps/recalling"

STEPS = ("reference", "regions", "download", "extract", "reads", "map", "bam",
         "coverage", "sex", "call", "genotype", "concat")

#: Default gwf options per step (from the panel's workflow; `map` and `call`
#: ran on one core there).
DEFAULT_RESOURCES = {
    "reference": dict(cores=1, memory="16g", walltime="1-00:00:00"),
    "regions": dict(cores=1, memory="1g", walltime="00:10:00"),
    "download": dict(cores=1, memory="2g", walltime="2-00:00:00"),
    "extract": dict(cores=4, memory="8g", walltime="1-00:00:00"),
    "reads": dict(cores=1, memory="8g", walltime="2-00:00:00"),
    "map": dict(cores=1, memory="16g", walltime="1-00:00:00"),
    "bam": dict(cores=1, memory="16g", walltime="2-12:00:00"),
    "coverage": dict(cores=1, memory="4g", walltime="04:00:00"),
    "sex": dict(cores=1, memory="4g", walltime="01:00:00"),
    "call": dict(cores=1, memory="8g", walltime="2-00:00:00"),
    "genotype": dict(cores=1, memory="32g", walltime="1-06:00:00"),
    "concat": dict(cores=1, memory="8g", walltime="1-00:00:00"),
}

#: GenotypeGVCFs options of the panel.
GENOTYPE_OPTIONS = ("--include-non-variant-sites --max-genotype-count 3000 "
                    "--genomicsdb-max-alternate-alleles 3001 --max-alternate-alleles 6")

_RESOURCES = {
    "type": "object", "additionalProperties": False,
    "properties": {step: gm.RESOURCES_SCHEMA for step in (*STEPS, "notebooks")},
}

_NAME = r"^[A-Za-z0-9_.-]+$"

#: Settings given for the module as a whole and overridable per analysis.
_SETTINGS = {
    "gigabytes_per_shard": {
        "type": "number", "minimum": 0, "default": 4,
        "description": "gigabytes of gzipped FASTQ per mapping shard: a "
                       "sample's reads are mapped in ceil(size / this) jobs "
                       "(4 GB is about the panel's 48 million reads)",
    },
    "chunk_size": {
        "type": "integer", "minimum": 1, "default": 2_000_000,
        "description": "genotyping: regions longer than this are genotyped "
                       "in pieces of this many bases, one job each",
    },
    "segments_per_group": {
        "type": "integer", "minimum": 1, "default": 1000,
        "description": "genotyping: shorter regions are genotyped together, "
                       "up to this many in a job",
    },
    "genomicsdb_batch_size": {
        "type": "integer", "minimum": 1, "default": 50,
        "description": "GenomicsDBImport --batch-size (samples read at once)",
    },
    "sex_min_length": {
        "type": "integer", "minimum": 1, "default": 1_000_000,
        "description": "the sex check uses autosomal regions (and finds X "
                       "candidates) of at least this many bases",
    },
    "keep_intermediate": {
        "type": "boolean", "default": False,
        "description": "keep downloaded FASTQs, mapping shards and genotyping "
                       "chunks; when false, `reads`, `bam` and `concat` "
                       "empty them once used "
                       "(keeping their timestamps, so gwf still sees them as "
                       "made); delete them to have them made again",
    },
    "scratch": {
        "type": "string", "default": "/scratch/$SLURM_JOB_ID",
        "description": "folder for temporary files in Slurm jobs (bash "
                       "variables allowed); outside Slurm, or if it does not "
                       "exist, a folder under the output folder is used",
    },
    "haplotypecaller_args": {
        "type": "string", "default": "",
        "description": "further options for gatk HaplotypeCaller, as given",
    },
    "genotypegvcfs_args": {
        "type": "string", "default": "",
        "description": "further options for gatk GenotypeGVCFs, as given",
    },
}

_REFERENCE = {
    "type": "object", "additionalProperties": False,
    "required": ["fasta"],
    "properties": {
        "fasta": {"type": "string",
                  "description": "the reference FASTA (may be gzipped): a path, "
                                 "or an https/http/ftp URL to download"},
        "md5": {"type": ["string", "null"], "pattern": r"^[0-9a-f]{32}$",
                "default": None, "description": "md5 of the FASTA file"},
        "sha256": {"type": ["string", "null"], "pattern": r"^[0-9a-f]{64}$",
                   "default": None, "description": "sha256 of the FASTA file"},
        "mask": {"type": ["string", "null"], "default": None,
                 "description": "BED file of regions to mask with N (bedtools "
                                "maskfasta) before anything else"},
        "min_contig_length": {"type": "integer", "minimum": 0, "default": 1000,
                              "description": "contigs shorter than this are "
                                             "dropped (reformat.sh minlength)"},
        "special_contigs": {
            "type": "object", "default": {},
            "additionalProperties": {"type": "string", "enum": ["chrX", "chrY", "chrM"]},
            "description": "known sex-chromosome and mitochondrial contigs, "
                           "{contig: chrX | chrY | chrM}, given their ploidies "
                           "(2/1, 0/1, 1/1) in the draft regions table",
        },
        "batch_length": {"type": "integer", "minimum": 1, "default": 30_000_000,
                         "description": "draft regions table: contigs are put "
                                        "in batches of about this many bases"},
    },
}

#: The module's configuration. Every key has a description; defaults are
#: filled in.
SCHEMA = {
    "type": "object",
    "required": ["references", "analyses"],
    "additionalProperties": False,
    "properties": {
        "references": {
            "type": "object", "additionalProperties": _REFERENCE,
            "description": "reference genomes by name (letters, digits, _ . -)",
        },
        **_SETTINGS,
        "max_downloads": {
            "type": "integer", "minimum": 1, "default": 16,
            "description": "samples downloaded at the same time, over all "
                           "analyses (about: a rerun while downloads are "
                           "still going can add to them)",
        },
        "max_bam_samples": {
            "type": "integer", "minimum": 1, "default": 16,
            "description": "samples with reads given as BAMs that are worked "
                           "on at the same time, from `extract` to the "
                           "finished `bam`, over all analyses: limits the disk "
                           "space of their FASTQs and mapping shards (about, "
                           "like max_downloads)",
        },
        "resources": {**_RESOURCES,
                      "description": "gwf options per step for all analyses"},
        "notebooks": gm.NOTEBOOKS_SCHEMA,
        "analyses": {
            "type": "array", "minItems": 1,
            "items": {
                "type": "object",
                "required": ["name", "samples"],
                "additionalProperties": False,
                "properties": {
                    "name": {
                        "type": "string", "pattern": _NAME,
                        "description": "the cohort: label used in target names "
                                       "and output folders; its samples are "
                                       "genotyped jointly",
                    },
                    "reference": {"type": ["string", "null"], "default": None,
                                  "description": "name of the reference in "
                                                 "`references` to map to: "
                                                 "required, except with "
                                                 "`download_only`"},
                    "samples": {"type": "string",
                                "description": "the sample table (TSV; see "
                                               "scripts/samples.py)"},
                    "regions": {
                        "type": ["string", "null"], "default": None,
                        "description": "the regions table (TSV; see "
                                       "scripts/regions.py): ploidy and batch "
                                       "of every region. Until it is given (and "
                                       "every sample has a sex), the analysis "
                                       "stops after mapping, coverage and the "
                                       "sex check, using the draft table",
                    },
                    "download_only": {
                        "type": "boolean", "default": False,
                        "description": "only download the FASTQs given as URLs: "
                                       "no mapping, and the files are kept, for "
                                       "the sample tables of other analyses or "
                                       "for this one without this setting",
                    },
                    **{k: {kk: vv for kk, vv in v.items() if kk != "default"}
                       for k, v in _SETTINGS.items()},
                    "resources": {**_RESOURCES,
                                  "description": "gwf options per step for this analysis"},
                },
            },
        },
    },
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _megabytes(memory):
    """gwf's memory option ('16g', '500m', '4GB'; no unit: MB) in MB."""
    match = re.fullmatch(r"(\d+)([kmgtKMGT]?)[bB]?", str(memory))
    if not match:
        return 4096
    number, unit = int(match.group(1)), match.group(2).lower()
    return number * {"k": 1 / 1024, "": 1, "m": 1, "g": 1024, "t": 1024 ** 2}[unit]


def _seconds(walltime):
    """gwf's walltime option ([D-]HH:MM:SS, or Slurm's MM and MM:SS) in seconds."""
    days, _, clock = str(walltime).rpartition("-")
    try:
        parts = [int(p) for p in clock.split(":")]
        if days:  # D-HH[:MM[:SS]]
            hours, minutes, seconds = (parts + [0, 0])[:3]
        elif len(parts) == 3:
            hours, minutes, seconds = parts
        else:  # MM[:SS]
            hours, (minutes, seconds) = 0, (parts + [0])[:2]
        return ((int(days or 0) * 24 + hours) * 60 + minutes) * 60 + seconds
    except ValueError:
        raise gm.ConfigError(f"walltime {walltime!r}: expected [D-]HH:MM:SS") from None


def _heap(options, fraction=0.8, minimum=512):
    """-Xmx for a JVM that may use `fraction` of the target's memory."""
    mb = int(_megabytes(options.get("memory", "4g")) * fraction)
    return f"-Xmx{max(mb, minimum)}m"


def _scratch(settings, fallback):
    """Shell lines that make $tmp, a temporary folder removed on exit."""
    return f"""base={fallback}
if [ -n "${{SLURM_JOB_ID:-}}" ] && [ -d "{settings['scratch']}" ]; then base="{settings['scratch']}"; fi
mkdir -p "$base"
tmp=$(mktemp -d "$base/recalling.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
export tmp"""


def _empty_keeping_time(paths):
    """Shell lines that empty files but keep their modification times."""
    return "\n".join(f'touch -r {p} "$tmp/stamp" && : > {p} && touch -r "$tmp/stamp" {p}'
                     for p in paths)


def _check_not_emptied(paths, remake):
    lines = [f"for f in {' '.join(paths)}; do",
             '  if [ ! -s "$f" ]; then',
             f'    echo "$f was emptied after use (keep_intermediate: false). '
             f'Delete {remake} and run gwf again to make it anew." >&2',
             "    exit 1", "  fi", "done"]
    return "\n".join(lines)


def _check_downloaded(paths):
    lines = [f"for f in {' '.join(paths)}; do",
             '  if [ ! -e "$f" ]; then',
             '    echo "$f is not downloaded: see the log of the download target, '
             'and run gwf again to continue it." >&2',
             "    exit 1", "  fi", "done"]
    return "\n".join([*lines, _check_not_emptied(paths, os.path.dirname(paths[0]))])


def _check_sum(path, md5=None, sha256=None):
    lines = []
    if md5:
        lines.append(f'echo "{md5}  "{path} | md5sum -c -')
    if sha256:
        lines.append(f'echo "{sha256}  "{path} | sha256sum -c -')
    return "\n".join(lines)


def _q(path):
    return shlex.quote(path)


# ---------------------------------------------------------------------------
# Target templates
# ---------------------------------------------------------------------------

def reference(m, ref, directory, settings, options):
    """The reference FASTA, masked, without short contigs, and indexed."""
    source = ref["fasta"]
    url = sample_table.is_url(source)
    final = f"{directory}/reference"
    work = f"{directory}/build"
    lines = []
    if url:
        name = "source" + (".gz" if source.endswith(".gz") else ".fa")
        lines.append(f"{m.run} curl -fsSL --retry 10 --retry-delay 30 "
                     f"-o {work}/{name} {_q(source)}")
        src = f"{work}/{name}"
    else:
        src = _q(source)
    lines.append(_check_sum(src, ref["md5"], ref["sha256"]))
    if source.endswith(".gz"):
        lines.append(f"gzip -dc {src} > {work}/raw.fa")
        src = f"{work}/raw.fa"
    if ref["mask"]:
        lines.append(f"{m.run} bedtools maskfasta -fi {src} -bed {_q(ref['mask'])} "
                     f"-fo {work}/masked.fa")
        src = f"{work}/masked.fa"
    body = "\n".join(line for line in lines if line)
    suffixes = [".fa", ".fa.fai", ".dict"] + [f".fa.{s}" for s in
                                             ("amb", "ann", "bwt", "pac", "sa")]
    moves = "\n".join(f"mv {work}/reference{s} {final}{s}" for s in suffixes)
    spec = f"""
{m.stamp()}
set -euo pipefail
rm -rf {work} && mkdir -p {work}
{body}
{m.run} reformat.sh {_heap(options)} in={src} out={work}/reference.fa \\
    minlength={ref['min_contig_length']} overwrite=true
rm -f {work}/raw.fa {work}/masked.fa {work}/source.*
{m.run} bwa index -a bwtsw {work}/reference.fa
{m.run} samtools faidx {work}/reference.fa
{m.run} gatk --java-options "{_heap(options)}" CreateSequenceDictionary \\
    -R {work}/reference.fa -O {work}/reference.dict
{moves}
rm -rf {work}
"""
    inputs = {}
    if not url:
        inputs["fasta"] = source
    if ref["mask"]:
        inputs["mask"] = ref["mask"]
    keys = ["fasta", "fai", "dict", "amb", "ann", "bwt", "pac", "sa"]
    return AnonymousTarget(
        inputs=inputs, outputs={k: final + s for k, s in zip(keys, suffixes)},
        options=options, spec=spec, working_dir=m.workdir)


def regions_draft(m, fai, ref, output, options):
    """A first regions table from the reference's index."""
    script = m.script("regions.py")
    special = " ".join(f"--special {_q(f'{c}={k}')}"
                       for c, k in sorted(ref["special_contigs"].items()))
    spec = f"""
{m.stamp(script)}
set -euo pipefail
mkdir -p $(dirname {output})
{m.run} python {script} draft {fai} {output}.tmp --batch-length {ref['batch_length']} {special}
mv {output}.tmp {output}
"""
    return AnonymousTarget(inputs={"fai": fai}, outputs={"regions": output},
                           options=options, spec=spec, working_dir=m.workdir)


def download(m, files, after, options):
    """
    A sample's FASTQs from their URLs: `files` is [(url, path, bytes, md5)].

    `after` is a file of the download that has to end before this one starts
    (see `queue_downloads`). So that a failed download does not stop those
    behind it, the job succeeds either way: gwf sees from the missing files
    that it has to run again, and it then continues where it stopped.
    """
    script = m.script("download.py")
    seconds = _seconds(options["walltime"])
    seconds = max(seconds - 600, seconds // 2)  # end before Slurm ends the job
    table = " \\\n    ".join(f"{_q(url)} {path} {size} {md5 or '-'}"
                             for url, path, size, md5 in files)
    spec = f"""
{m.stamp(script)}
set -euo pipefail
mkdir -p {os.path.dirname(files[0][1])}
{m.run} python {script} --seconds {seconds} \\
    {table} \\
    || echo "Incomplete: run gwf again to continue this download." >&2
"""
    return AnonymousTarget(inputs={"after": after} if after else {},
                           outputs={"fastqs": [path for _, path, _, _ in files]},
                           options=options, spec=spec, working_dir=m.workdir)


def queue_downloads(m, downloads, limit):
    """
    For each download (a list of files) a file to wait for, or None, such that
    about `limit` run at once: each waits for the one `limit` places before it.

    Only downloads with files missing now are queued. A finished one must not
    depend on another, or it would be done again when that one is.
    """
    after = [None] * len(downloads)
    waiting = [i for i, files in enumerate(downloads)
               if not all((m.root / path).exists() for _, path, _, _ in files)]
    for first, second in zip(waiting, waiting[limit:], strict=False):
        after[second] = downloads[first][0][1]
    return after


def extract(m, files, after, directory, settings, options):
    """
    The reads of a sample's BAMs as paired FASTQs (scripts/extract_reads.sh):
    `files` is [(bam, md5, r1, r2)]. `after` is the finished BAM of the sample
    that has to be done before this one starts (see `queue_extractions`).
    """
    script = m.script("extract_reads.sh")
    threads = max(int(options.get("cores") or 1) - 1, 0)
    lines = []
    for path, md5, r1, r2 in files:
        if md5:
            lines.append(_check_sum(_q(path), md5))
        lines.append(f"{m.run} bash {script} {_q(path)} {r1} {r2} $tmp {threads}")
    body = "\n".join(lines)
    spec = f"""
{m.stamp(script)}
set -euo pipefail
{_scratch(settings, f"{directory}/tmp")}
mkdir -p {os.path.dirname(files[0][2])}
{body}
"""
    inputs = {"bams": [path for path, _, _, _ in files]}
    if after:
        inputs["after"] = after
    return AnonymousTarget(inputs=inputs,
                           outputs={"fastqs": [p for _, _, *pair in files for p in pair]},
                           options=options, spec=spec, working_dir=m.workdir)


def queue_extractions(m, samples, limit):
    """
    For each sample with reads in BAMs, given as (its extracted FASTQs, its
    finished BAM), a file to wait for, or None, such that about `limit` are
    worked on at once: each waits for the finished BAM of the one `limit`
    places before it, when its FASTQs and shards have been emptied.

    Finished samples are not queued. Those extracted but not finished come
    first: they take up space, so others wait for them, but they wait for
    nothing themselves, or their reads would be extracted again.
    """
    def exists(path):
        return (m.root / path).exists()

    after = [None] * len(samples)
    unfinished = [i for i, (_, finished) in enumerate(samples) if not exists(finished)]
    extracted = [i for i in unfinished if all(map(exists, samples[i][0]))]
    queue = extracted + [i for i in unfinished if i not in extracted]
    for first, second in zip(queue, queue[limit:], strict=False):
        if second not in extracted:
            after[second] = samples[first][1]
    return after


def reads(m, name, sample, fetched, extracted, n_shards, directory, settings, options):
    """
    The sample's FASTQs (md5-checked if given), runs concatenated, as an
    unmapped BAM (picard FastqToSam) split into `n_shards` shards. `fetched`
    has the paths of downloaded FASTQs by URL, `extracted` those made from
    BAMs; both are emptied once used.
    """
    work = f"{directory}/work"
    shards = [f"{directory}/shards/unmapped_{k:04d}.bam" for k in range(1, n_shards + 1)]
    lines, inputs, files = [], {}, {"r1": [], "r2": []}
    if fetched:
        lines.append(_check_downloaded(list(fetched.values())))
    if extracted:
        lines.append(_check_not_emptied(extracted, os.path.dirname(extracted[0])))
    for i, run in enumerate(sample["runs"], start=1):
        for r in ("r1", "r2"):
            path, md5 = run[r], run[f"{r}_md5"]
            local = _q(fetched.get(path, path))
            inputs[f"run{i}_{r}"] = fetched.get(path, path)
            if md5 and path not in fetched:  # `download` checks its own
                lines.append(_check_sum(local, md5))
            files[r].append(local)
    for r in ("r1", "r2"):
        if len(files[r]) > 1:
            lines.append(f"cat {' '.join(files[r])} > {work}/{r.upper()}.fastq.gz")
            files[r] = [f"{work}/{r.upper()}.fastq.gz"]
    gets = "\n".join(lines)
    if n_shards == 1:
        split = f"mv {work}/unmapped.bam {work}/split/shard_0001.bam"
    else:
        split = (f"{m.run} picard {_heap(options)} SplitSamByNumberOfReads "
                 f"-I {work}/unmapped.bam -O {work}/split "
                 f"--SPLIT_TO_N_FILES {n_shards} --TMP_DIR $tmp")
    moves = "\n".join(f"mv {work}/split/shard_{k:04d}.bam {s}"
                      for k, s in enumerate(shards, start=1))
    empty = ("" if settings["keep_intermediate"]
             else _empty_keeping_time([*fetched.values(), *extracted]))
    spec = f"""
{m.stamp()}
set -euo pipefail
{_scratch(settings, f"{directory}/tmp")}
mkdir -p {work} {directory}/shards
{gets}
rm -rf {work}/split {work}/unmapped.bam && mkdir -p {work}/split
{m.run} picard {_heap(options)} FastqToSam --FASTQ {files['r1'][0]} --FASTQ2 {files['r2'][0]} \\
    --OUTPUT {work}/unmapped.bam --SAMPLE_NAME {name} --QUALITY_FORMAT Standard \\
    --READ_GROUP_NAME A --LIBRARY_NAME lib1 --PLATFORM ILLUMINA --PLATFORM_UNIT unit1 \\
    --TMP_DIR $tmp
{split}
n=$(ls {work}/split | grep -c '^shard_.*\\.bam$' || true)
[ "$n" -eq {n_shards} ] || {{ echo "expected {n_shards} shards, got $n" >&2; exit 1; }}
{moves}
rm -rf {work}
{empty}
"""
    return AnonymousTarget(inputs=inputs, outputs={"shards": shards},
                           options=options, spec=spec, working_dir=m.workdir)


def map_shard(m, unmapped, ref, output, settings, options):
    """Mark adapters, map with bwa mem, merge with the unmapped reads' data."""
    cores = options.get("cores", 1)
    # SamToFastq writes the reads to fd 3 (the pipe) and its own stdout to
    # stderr: Java may print to stdout (log4j does when the host name does
    # not resolve), which must not end up among the reads
    pipeline = (
        f"{{ picard {_heap(options, 0.15)} SamToFastq -I $tmp/markadapt.bam "
        f"--FASTQ /dev/fd/3 --INTERLEAVE true --TMP_DIR $tmp 3>&1 1>&2; }} "
        f"| bwa mem -M -t {cores} -p {ref['fasta']} /dev/stdin "
        f"| picard {_heap(options, 0.3)} MergeBamAlignment --ALIGNED_BAM /dev/stdin "
        f"--UNMAPPED_BAM $tmp/markadapt.bam --OUTPUT {output}.tmp.bam "
        f"-R {ref['fasta']} --CREATE_INDEX false --INCLUDE_SECONDARY_ALIGNMENTS false "
        f"--TMP_DIR $tmp")
    spec = f"""
{m.stamp()}
set -euo pipefail
{_scratch(settings, f"{os.path.dirname(output)}/tmp")}
{_check_not_emptied([unmapped], os.path.dirname(unmapped) + "/unmapped_*.bam")}
{m.run} picard {_heap(options, 0.5)} MarkIlluminaAdapters -I {unmapped} \\
    -O $tmp/markadapt.bam -M $tmp/markadapt.txt --TMP_DIR $tmp
{m.run} bash -euo pipefail -c {_q(pipeline)}
mv {output}.tmp.bam {output}
"""
    return AnonymousTarget(
        inputs={"unmapped": unmapped, **{k: ref[k] for k in
                                         ("fasta", "fai", "dict", "bwt", "sa", "pac",
                                          "amb", "ann")}},
        outputs={"bam": output}, options=options, spec=spec, working_dir=m.workdir)


def bam(m, unmapped, mapped, prefix, settings, options):
    """Merge the shards, remove duplicates, sort by coordinate, index."""
    directory = os.path.dirname(prefix)
    work = f"{prefix}.work"
    empty = "" if settings["keep_intermediate"] else _empty_keeping_time(unmapped + mapped)
    inputs = " ".join(f"-I {p}" for p in mapped)
    spec = f"""
{m.stamp()}
set -euo pipefail
{_scratch(settings, f"{directory}/tmp")}
{_check_not_emptied(mapped, directory + "/shards")}
rm -rf {work} && mkdir -p {work}
{m.run} picard {_heap(options)} MergeSamFiles {inputs} -O {work}/merged.bam \\
    --SORT_ORDER queryname --TMP_DIR $tmp
{m.run} picard {_heap(options)} MarkDuplicates -I {work}/merged.bam -O {work}/dedup.bam \\
    -M {work}/markdup.txt --REMOVE_DUPLICATES true --TMP_DIR $tmp
rm {work}/merged.bam
{m.run} picard {_heap(options)} SortSam -I {work}/dedup.bam -O {work}/sorted.bam \\
    -SO coordinate --CREATE_INDEX true --TMP_DIR $tmp
mv {work}/markdup.txt {prefix}.markdup.txt
mv {work}/sorted.bai {prefix}.bai
mv {work}/sorted.bam {prefix}.bam
rm -rf {work}
{empty}
"""
    return AnonymousTarget(
        inputs={"mapped": mapped},
        outputs={"bam": f"{prefix}.bam", "bai": f"{prefix}.bai",
                 "metrics": f"{prefix}.markdup.txt"},
        options=options, spec=spec, working_dir=m.workdir)


def coverage(m, regions, bams, output, options):
    """Mean depth per region of the regions table."""
    script = m.script("coverage.py")
    stamp = [script, m.script("regions.py")]
    spec = f"""
{m.stamp(*stamp)}
set -euo pipefail
mkdir -p $(dirname {output})
{m.run} python {script} {regions} {bams['bam']} {output}.tmp
mv {output}.tmp {output}
"""
    return AnonymousTarget(inputs={"regions": regions, "bam": bams["bam"], "bai": bams["bai"]},
                           outputs={"coverage": output},
                           options=options, spec=spec, working_dir=m.workdir)


def sex(m, regions, samples, coverages, min_length, directory, options):
    """Suggested sexes and X contigs from the depths (scripts/sex_check.py)."""
    script = m.script("sex_check.py")
    stamp = [script, m.script("regions.py"), m.script("samples.py"), samples]
    covs = " ".join(f"--coverage {n}={p}" for n, p in coverages.items())
    out_samples, out_regions = f"{directory}/samples.tsv", f"{directory}/regions.suggested.tsv"
    spec = f"""
{m.stamp(*stamp)}
set -euo pipefail
mkdir -p {directory}
{m.run} python {script} --regions {regions} --samples {_q(samples)} \\
    --min-length {min_length} --out-samples {out_samples} --out-regions {out_regions} \\
    {covs}
"""
    return AnonymousTarget(
        inputs={"regions": regions, "samples": samples, "coverage": list(coverages.values())},
        outputs={"samples": out_samples, "regions": out_regions},
        options=options, spec=spec, working_dir=m.workdir)


def call(m, bams, ref, regions, sample_sex, batch, ploidy, output, settings, options):
    """HaplotypeCaller (BP_RESOLUTION gVCF) on one batch's regions of one ploidy."""
    script = m.script("regions.py")
    extra = f" {settings['haplotypecaller_args']}" if settings["haplotypecaller_args"] else ""
    spec = f"""
{m.stamp(script, regions)}
set -euo pipefail
{_scratch(settings, f"{os.path.dirname(output)}/tmp")}
mkdir -p $(dirname {output})
{m.run} python {script} calling {_q(regions)} {sample_sex} {_q(batch)} {ploidy} > $tmp/calls.intervals
{m.run} gatk --java-options "{_heap(options)} -Djava.io.tmpdir=$tmp" HaplotypeCaller \\
    -R {ref['fasta']} -I {bams['bam']} -L $tmp/calls.intervals -ploidy {ploidy} \\
    --native-pair-hmm-threads {options.get('cores', 1)} -ERC BP_RESOLUTION{extra} \\
    -O {output}.tmp.g.vcf.gz
mv {output}.tmp.g.vcf.gz.tbi {output}.tbi
mv {output}.tmp.g.vcf.gz {output}
"""
    return AnonymousTarget(
        inputs={"bam": bams["bam"], "bai": bams["bai"], "regions": regions,
                **{k: ref[k] for k in ("fasta", "fai", "dict")}},
        outputs={"gvcf": output, "tbi": f"{output}.tbi"},
        options=options, spec=spec, working_dir=m.workdir)


def genotype(m, gvcfs, ref, regions, klass, index, output, settings, options):
    """GenomicsDBImport and GenotypeGVCFs on one chunk of a genotyping class."""
    batch, fploidy, mploidy = klass
    script = m.script("regions.py")
    sample_map = "".join(f"{s}\\t{g['gvcf']}\\n" for s, g in gvcfs.items())
    extra = f" {settings['genotypegvcfs_args']}" if settings["genotypegvcfs_args"] else ""
    spec = f"""
{m.stamp(script, regions)}
set -euo pipefail
{_scratch(settings, f"{os.path.dirname(output)}/tmp")}
mkdir -p $(dirname {output})
{m.run} python {script} chunk {_q(regions)} {_q(batch)} {fploidy} {mploidy} {index} \\
    --chunk-size {settings['chunk_size']} \\
    --segments-per-group {settings['segments_per_group']} > $tmp/chunk.intervals
printf '{sample_map}' > $tmp/cohort.sample_map
{m.run} gatk --java-options "{_heap(options)} -Djava.io.tmpdir=$tmp" GenomicsDBImport \\
    --sample-name-map $tmp/cohort.sample_map --genomicsdb-workspace-path $tmp/db \\
    --tmp-dir $tmp --genomicsdb-shared-posixfs-optimizations true \\
    --genomicsdb-vcf-buffer-size 4194304 --reader-threads {options.get('cores', 1)} \\
    --batch-size {settings['genomicsdb_batch_size']} -L $tmp/chunk.intervals
{m.run} gatk --java-options "{_heap(options)} -Djava.io.tmpdir=$tmp" GenotypeGVCFs \\
    -R {ref['fasta']} --variant gendb://$tmp/db -L $tmp/chunk.intervals \\
    {GENOTYPE_OPTIONS}{extra} -O {output}.tmp.vcf.gz
rm -f {output}.tmp.vcf.gz.tbi
mv {output}.tmp.vcf.gz {output}
"""
    inputs = {"regions": regions, **{k: ref[k] for k in ("fasta", "fai", "dict")}}
    for s, g in gvcfs.items():
        inputs[f"{s}_gvcf"] = g["gvcf"]
        inputs[f"{s}_tbi"] = g["tbi"]
    return AnonymousTarget(inputs=inputs, outputs={"vcf": output},
                           options=options, spec=spec, working_dir=m.workdir)


def concat(m, chunks, output, settings, options):
    """Sort a class's chunks into one VCF (picard SortVcf) and index it."""
    empty = "" if settings["keep_intermediate"] else _empty_keeping_time(chunks)
    inputs = " ".join(f"-I {c}" for c in chunks)
    spec = f"""
{m.stamp()}
set -euo pipefail
{_scratch(settings, f"{os.path.dirname(output)}/tmp")}
{_check_not_emptied(chunks, os.path.dirname(chunks[0]))}
{m.run} picard {_heap(options)} SortVcf {inputs} -O {output}.tmp.vcf.gz \\
    --CREATE_INDEX false --TMP_DIR $tmp
{m.run} gatk --java-options "{_heap(options)}" IndexFeatureFile -I {output}.tmp.vcf.gz
mv {output}.tmp.vcf.gz.tbi {output}.tbi
mv {output}.tmp.vcf.gz {output}
{empty}
"""
    return AnonymousTarget(inputs={"chunks": chunks},
                           outputs={"vcf": output, "tbi": f"{output}.tbi"},
                           options=options, spec=spec, working_dir=m.workdir)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _root_path(m, path, base=None):
    """A path from a configuration file, as it appears in specs and inputs."""
    if sample_table.is_url(path):
        return path
    p = Path(path)
    if not p.is_absolute():
        p = Path(base or m.root) / p
    p = Path(os.path.normpath(p))
    try:
        return p.relative_to(m.root).as_posix()
    except ValueError:
        return p.as_posix()


def build(gwf, config, *, prefix=DEFAULT_PREFIX, output_dir=DEFAULT_OUTPUT_DIR,
          run_prefix=None):
    """
    Add this module's targets to `gwf` and return them as
    {step: [target, ...]}, for parents to depend on by name.

    Under {output_dir}, per reference R in references/R/: `reference`
    (`fasta`, `fai`, `dict` and bwa's `amb`, `ann`, `bwt`, `pac`, `sa`:
    reference.fa, ...) and `regions` (`regions`: regions.draft.tsv). Per
    analysis A, in A/: per sample S in samples/S/: `download` for URLs (`fastqs`:
    fastq/runN_R1.fastq.gz, ...), `reads` (`shards`:
    shards/unmapped_NNNN.bam), `map` per shard (`bam`:
    shards/mapped_NNNN.bam), `bam` (`bam`, `bai`, `metrics`: S.bam, S.bai,
    S.markdup.txt), `coverage` (`coverage`: S.coverage.tsv); `sex`
    (`samples`, `regions`: sex/samples.tsv, sex/regions.suggested.tsv); and
    once the analysis has a regions table and every sample a sex: `call`
    per sample, batch B and ploidy P (`gvcf`, `tbi`:
    calls/S/batch_B_ploidy_P.g.vcf.gz), `genotype` per class and chunk
    (`vcf`: genotypes/chunks/...), `concat` per class (`vcf`, `tbi`:
    genotypes/batch_B_fploidy_F_mploidy_M.vcf.gz, all sites).

    Target names: <prefix>_reference_R, <prefix>_regions_R,
    <prefix>_<step>_A_S[_NNNN], <prefix>_sex_A, <prefix>_call_A_S_B_pP,
    <prefix>_genotype_A_B_fF_mM_NNNNN, <prefix>_concat_A_B_fF_mM.

    `notebooks` (`notebook`) runs the module's standard notebooks for each
    analysis: {output_dir}/notebooks/{analysis}/nb01_summary.ipynb, ...

    `config` is the module's section of analyses.yml (see SCHEMA). Target
    names start with `prefix`. `run_prefix` replaces the command prefix that
    runs the tools in this module's pixi `tool` environment.
    """
    m = gm.Module(COMPONENT_DIR, gwf, config, SCHEMA, prefix=prefix,
                  output_dir=output_dir, run_prefix=run_prefix)
    targets = defaultdict(list)

    def add(step, name_parts, target):
        t = gwf.target_from_template(m.target_name(step, *name_parts), target)
        targets[step].append(t)
        return t

    def resources(step, analysis):
        return m.resources(step, analysis, **DEFAULT_RESOURCES[step])

    module_settings = {k: m.config[k] for k in _SETTINGS}
    references = {}
    for rname, ref in m.config["references"].items():
        if not re.match(_NAME, rname):
            raise gm.ConfigError(f"{prefix}: reference name {rname!r}: use letters, "
                                 f"digits, _ . - only")
        ref = dict(ref, fasta=_root_path(m, ref["fasta"]))
        if ref["mask"]:
            ref["mask"] = _root_path(m, ref["mask"])
        d = m.path("references", rname)
        indexed = add("reference", [rname],
                      reference(m, ref, d, module_settings, resources("reference", None)))
        draft = add("regions", [rname],
                    regions_draft(m, indexed.outputs["fai"], ref,
                                  f"{d}/regions.draft.tsv", resources("regions", None)))
        references[rname] = (indexed.outputs, draft.outputs["regions"])

    cohorts, downloads, extractions = {}, {}, {}
    for analysis in m.config["analyses"]:
        name = analysis["name"]
        samples_path = _root_path(m, analysis["samples"])
        only_download = analysis["download_only"]
        if not only_download and analysis["reference"] not in references:
            raise gm.ConfigError(f"{prefix}: analysis {name}: no reference "
                                 f"{analysis['reference']!r} in references")
        regions = (_root_path(m, analysis["regions"])
                   if analysis["regions"] and not only_download else None)
        try:
            samples = m.table(samples_path, read=sample_table.read, analysis=name)
            rows = (m.table(regions, read=regions_table.read, analysis=name)
                    if regions else None)
        except (sample_table.SamplesError, regions_table.RegionsError, OSError) as e:
            raise gm.ConfigError(f"{prefix}: analysis {name}: {e}") from None
        if samples is None or (regions and rows is None):
            continue  # a table that the workflow has yet to make
        cohorts[name] = samples_path, samples, regions, rows
        for sname, sample in samples.items():
            try:  # sample_table.read gives local files as absolute paths
                sample["bytes"] = sample_table.total_bytes(sample)
            except (sample_table.SamplesError, OSError) as e:
                raise gm.ConfigError(f"{prefix}: analysis {name}, sample {sname}: {e}") from None
            from_bams = []
            for i, run in enumerate(sample["runs"], start=1):
                if run["bam"]:
                    run["r1"], run["r2"] = (m.path(name, "samples", sname, "fastq",
                                                   f"run{i}_{r}.fastq.gz")
                                            for r in ("R1", "R2"))
                    from_bams.append((_root_path(m, run["bam"]), run["bam_md5"],
                                      run["r1"], run["r2"]))
            if from_bams and not only_download:
                extractions[name, sname] = from_bams
            files = [(run[r], m.path(name, "samples", sname, "fastq",
                                     f"run{i}_{r.upper()}.fastq.gz"),
                      run[f"{r}_bytes"], run[f"{r}_md5"])
                     for i, run in enumerate(sample["runs"], start=1)
                     for r in ("r1", "r2") if run[r] and sample_table.is_url(run[r])]
            if files:
                downloads[name, sname] = files
    waits = dict(zip(downloads, queue_downloads(m, list(downloads.values()),
                                                m.config["max_downloads"]), strict=True))
    waits_bam = dict(zip(extractions, queue_extractions(
        m, [([p for _, _, *pair in files for p in pair],
             m.path(name, "samples", sname, f"{sname}.bam"))
            for (name, sname), files in extractions.items()],
        m.config["max_bam_samples"]), strict=True))

    for analysis in m.config["analyses"]:
        name = analysis["name"]
        if name not in cohorts:
            continue
        samples_path, samples, regions, rows = cohorts[name]
        settings = {k: analysis.get(k, module_settings[k]) for k in _SETTINGS}
        for (cohort, sname), files in downloads.items():
            if cohort == name:
                add("download", [name, sname],
                    download(m, files, waits[name, sname], resources("download", analysis)))
        if analysis["download_only"]:
            continue
        ref, draft = references[analysis["reference"]]
        if rows is not None:
            bad = [b for b in regions_table.batches(rows) if not re.match(_NAME, b)]
            if bad:
                raise gm.ConfigError(f"{prefix}: analysis {name}: batch names must "
                                     f"use letters, digits, _ . - only: {bad}")

        bams, coverages = {}, {}
        for sname, sample in samples.items():
            d = m.path(name, "samples", sname)
            for run in sample["runs"]:
                if not run["bam"]:
                    run["r1"], run["r2"] = (_root_path(m, run[r]) for r in ("r1", "r2"))
            gb = settings["gigabytes_per_shard"]
            n_shards = max(1, math.ceil(sample["bytes"] / (gb * 1e9))) if gb else 1
            fetched = {url: path for url, path, _, _ in downloads.get((name, sname), [])}
            extracted = []
            if (name, sname) in extractions:
                extracted = add("extract", [name, sname],
                                extract(m, extractions[name, sname],
                                        waits_bam[name, sname], d, settings,
                                        resources("extract", analysis))).outputs["fastqs"]
            got = add("reads", [name, sname],
                      reads(m, sname, sample, fetched, extracted, n_shards, d, settings,
                            resources("reads", analysis)))
            unmapped = got.outputs["shards"]
            mapped = []
            for k, shard in enumerate(unmapped, start=1):
                t = add("map", [name, sname, f"{k:04d}"],
                        map_shard(m, shard, ref, f"{d}/shards/mapped_{k:04d}.bam",
                                  settings, resources("map", analysis)))
                mapped.append(t.outputs["bam"])
            merged = add("bam", [name, sname],
                         bam(m, unmapped, mapped, f"{d}/{sname}", settings,
                             resources("bam", analysis)))
            bams[sname] = merged.outputs
            cov = add("coverage", [name, sname],
                      coverage(m, regions or draft, merged.outputs,
                               f"{d}/{sname}.coverage.tsv", resources("coverage", analysis)))
            coverages[sname] = cov.outputs["coverage"]

        checked = add("sex", [name], sex(m, regions or draft, samples_path, coverages,
                                         settings["sex_min_length"], m.path(name, "sex"),
                                         resources("sex", analysis)))

        def notebooks(genotypes, analysis=analysis, regions=regions or draft,
                      samples_path=samples_path, coverages=coverages, checked=checked):
            targets["notebooks"] += m.notebooks(analysis, {
                "nb01_summary.ipynb": {
                    "samples": samples_path, "regions": regions, "coverage": coverages,
                    "sex_check": checked.outputs["samples"], "genotypes": genotypes},
            }, memory="4g", walltime="00:30:00")

        unsexed = [s for s, v in samples.items() if not v["sex"]]
        if rows is None or unsexed:
            why = []
            if rows is None:
                why.append("no `regions` table")
            if unsexed:
                why.append(f"no sex for {len(unsexed)} sample(s) ({', '.join(unsexed[:5])}"
                           f"{', ...' if len(unsexed) > 5 else ''})")
            warnings.warn(f"{prefix}: analysis {name} stops before calling: "
                          f"{'; '.join(why)}. See {m.path(name, 'sex')}/ once "
                          f"coverage has run.", stacklevel=2)
            notebooks({})
            continue

        gvcfs = {}
        for sname, sample in samples.items():
            for (batch, ploidy) in regions_table.calling_sets(rows, sample["sex"]):
                t = add("call", [name, sname, batch, f"p{ploidy}"],
                        call(m, bams[sname], ref, regions, sample["sex"], batch, ploidy,
                             m.path(name, "calls", sname,
                                    f"batch_{batch}_ploidy_{ploidy}.g.vcf.gz"),
                             settings, resources("call", analysis)))
                gvcfs[(sname, batch, ploidy)] = t.outputs

        sexes = {s: v["sex"] for s, v in samples.items()}
        classes = regions_table.genotyping_classes(rows, sexes.values())
        genotypes = {}
        for klass, class_rows in classes.items():
            batch, f, mm = klass
            label = f"batch_{batch}_fploidy_{f}_mploidy_{mm}"
            members = {}
            for s, sx in sexes.items():
                p = f if sx == "F" else mm
                if p:
                    members[s] = gvcfs[(s, batch, p)]
            pieces = regions_table.chunks(class_rows, settings["chunk_size"],
                                          settings["segments_per_group"])
            chunk_files = []
            for k in range(len(pieces)):
                t = add("genotype", [name, batch, f"f{f}", f"m{mm}", f"{k:05d}"],
                        genotype(m, members, ref, regions, klass, k,
                                 m.path(name, "genotypes", "chunks",
                                        f"{label}_chunk_{k:05d}.vcf.gz"),
                                 settings, resources("genotype", analysis)))
                chunk_files.append(t.outputs["vcf"])
            genotypes[label] = add(
                "concat", [name, batch, f"f{f}", f"m{mm}"],
                concat(m, chunk_files, m.path(name, "genotypes", f"{label}.vcf.gz"),
                       settings, resources("concat", analysis))).outputs["vcf"]
        notebooks(genotypes)

    return dict(targets)
