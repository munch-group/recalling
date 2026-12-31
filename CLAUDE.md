# recalling

A gwf analysis module made from the munch-group-tool Copier template
(`.copier-answers.yml` records the version). It runs standalone (`gwf run` in
this folder, configured by `analyses.yml`) and as a git submodule of a parent
gwf project that lists it in its own `analyses.yml`.

## Files

- `recalling_workflow.py`: `SCHEMA` (the module's configuration) and
  `build(gwf, config, *, prefix, output_dir, run_prefix)`, which adds the
  targets and returns them as `{step: [targets]}`. The module's own code.
- `scripts/`: the programs targets run, in the pixi `tool` environment.
- `notebooks/`: the standard notebooks, run for every analysis in name order
  (`nb01_*.ipynb`, `nb02_*.ipynb`, ...; others are not run). `build()` says
  what each reads (`m.notebooks`). `nb01_summary` is in every module and
  gives `samples`, `populations`, `sexes`, `chromosomes`, `regions` and
  `parameters` the same names everywhere; keep it in step with SCHEMA.
  Kasper writes the rest and decides which other notebooks there are. They have
  their own environment, `notebooks/pixi.toml` and `pixi.lock`. See
  docs/developing.qmd.
- `workflow.py`, `_gwfmodule.py`, `tools/`, `.github/workflows/`:
  owned by the template. Do not edit them here; changes belong in
  munch-group-tool and arrive with `copier update`.
- `module.yml`: what the module does (summary, tasks, inputs, outputs, main
  settings, status), read to build the module catalogue. Keep it current
  when SCHEMA or the outputs change.
- `docs/`: Quarto site. Keep `configuration.qmd` and `outputs.qmd` in step
  with `SCHEMA` and the targets. A book with the same parts in every module;
  `pixi run docs` draws the front page's graph from the example (tools/gwf2dot.py).

## This module

The primate diversity panel's mapping/calling/genotyping pipeline
(https://github.com/Bjarke-M/Primate-Recalling,
scripts/main_workflow, CC BY 4.0; NOTICE lists
the credit and every deliberate difference: keep it current). Made on
2026-12-20. Never `git push` branches or tags, and never create releases:
Kasper does that. Give the commands instead.

- Tool versions are the panel's on purpose (pixi.toml): do not upgrade
  them. gatk4 4.4.0.0 and bwa 0.7.17 exist for linux-64 only, hence the
  single platform.
- The original's sentinel `done/` files and `os.path.isfile` fan-out are
  gone: every target is known when the workflow is defined. The shard
  count comes from FASTQ sizes (`gigabytes_per_shard`, `SPLIT_TO_N_FILES`);
  batches, calling sets and genotyping chunks from the committed regions
  table; sexes from the sample table. `scripts/regions.py` computes calling
  sets and chunks both in build() and in the jobs: change it in one place.
  `scripts/regions.py` and `scripts/samples.py` are imported when the
  workflow is defined, so they must stay standard-library only.
- An analysis without `regions`, or with a sample lacking `sex`, stops
  after `sex` (warning at definition time). That is the two-stage design:
  map, check `sex/`, commit regions and sexes, then call.
- `download` jobs are capped by dependencies (`queue_downloads`): each waits
  for the one `max_downloads` before it. Only samples with files missing are
  chained, at definition time, or a rerun of one would repeat all behind it;
  and the job exits 0 when incomplete, or Slurm's afterok would block them.
  It uses only the URL given (https): whole files from ENA's http server had
  wrong md5s. An analysis with `download_only` has only these jobs.
- Reads given as BAMs: `extract` (scripts/extract_reads.sh) makes the FASTQs
  that `reads` would otherwise get from the user or `download`. One script,
  so one start of the pixi environment per BAM (it can take half a minute).
  Samples with BAMs are capped like downloads (`queue_extractions`), but until
  their `bam` is done, because the shards take as much space as the FASTQs.
  Here a failed sample does hold up those behind it.
- gwf reruns a target whose output is missing, so intermediates cannot be
  deleted. `reads`, `bam` and `concat` instead empty the FASTQs/shards/chunks keeping their
  mtimes (`keep_intermediate: false`), and targets reading them refuse
  empty files with a message to delete them.
- Specs run under /bin/sh with `set -u`: never expand a variable that may be
  unset (e.g. `$SLURM_JOB_ID`) outside `${VAR:-}` or a guarded branch.
- The smoke run (53 targets on data/example, made by make_example.py and make_bam.sh) takes
  a few minutes.

## Rules (they keep results reproducible)

- `*_workflow.py` imports only the standard library, PyYAML and gwf: it runs
  in the parent project's Python. Analysis software goes in
  `[feature.tool.dependencies]` in pixi.toml and runs via `m.run` in specs.
- No work at import time, no global state, no mutable default arguments.
- Targets: `m.target_name(step, analysis)`, outputs only under `m.path(...)`,
  `working_dir=m.workdir` on every AnonymousTarget, and every spec starts
  with `m.stamp(<scripts and config files it reads>)`. Write to a temporary
  file and `mv` it into place last.
- No absolute paths in specs (gwf hashes spec text; moving the project must
  not rerun anything). Use `m.script()`, `m.file()`, `m.path()`.
- `build()` reads no input files, except those that decide which targets
  there are (the sample and regions tables): these with `m.table(path,
  read=..., analysis=name)`, and skip the analysis when it returns None (the
  workflow has yet to make the file).
- Every configuration key is in `SCHEMA` with a description.
- External data: https, a versioned source, a sha256 check in the target.
- After changing pixi.toml: `pixi install --all`, commit pixi.lock. After
  changing notebooks/pixi.toml: `pixi install --manifest-path
  notebooks/pixi.toml`, commit notebooks/pixi.lock.

## Checks

    pixi run test            # unit tests
    pixi run smoke           # whole example workflow, local backend
    pixi run release-check   # both, in a fresh clone; before tagging

CI runs the unit tests and the smoke run. Releases are tags (vX.Y.Z). Kasper runs `pixi run release
<major|minor|patch>`: tools/release.sh runs release-check and commits the
new version in pixi.toml ("Release vX.Y.Z"; never edit that line by hand).
When main is pushed, the Tests workflow's release job
(tools/publish-release.sh) tags and releases it once the tests pass.

A module whose example is too slow for a smoke run gives the smoke task a
smaller configuration: `tools/smoke-run.sh <timeout> <config>`, which sets
`GWF_ANALYSES` (read by workflow.py; paths stay relative to the module).

Defining the workflow fails on uncommitted changes unless `GWF_ALLOW_DIRTY=1`
is set (the pixi tasks set it).

GWF reference: https://gwf.app/. In gwf 2.1, the local backend ignores
executors (hence `m.run`), `AnonymousTarget`'s default `working_dir` is "."
(the folder gwf was started from), spec hashes are off unless
`use_spec_hashes` is set (the template's `.gwfconf.json` sets it), and the
local backend's settings are `backend.local.port` / `backend.local.host`.
