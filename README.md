# recalling

Read mapping, sex-aware variant calling and joint genotyping with GATK as a gwf module

From reads (local FASTQs, BAMs, URLs, or SRA/ENA accessions and sample names) to a cohort's genotypes at all
sites: bwa mem mapping, duplicate removal, HaplotypeCaller with the ploidy of
each region set by the sample's genetic sex (X, Y, PAR, mitochondria), and
GenomicsDB joint genotyping. It is the pipeline the primate diversity panel
was called with, with the same tool versions, rearranged so that gwf sees
every target and output; see [How a run goes](docs/index.qmd) and
[NOTICE](NOTICE) for the credit.

A [gwf](https://gwf.app/) analysis module made from the
[munch-group-tool](https://github.com/munch-group/munch-group-tool) template.
It runs on its own and as a git submodule of a larger gwf project, and its
results are reproducible from a commit: the environments are locked, specs
are stamped so targets rerun when scripts or environments change, and every
run records its provenance.

📖 Documentation: [munch-group.github.io/recalling](https://munch-group.github.io/recalling/)

## Run it on its own

```bash
pixi install --frozen
pixi run install-envs                  # the tool environment jobs run in
pixi run gwf config set backend slurm  # on a Slurm cluster
pixi run gwf run
```

Edit `analyses.yml` to choose the analyses. Outputs land in
`steps/recalling/`. `pixi run smoke` runs the whole workflow with the
local backend.

## Use it in a project

```bash
git submodule add https://github.com/munch-group/recalling.git modules/recalling
```

and list it in the project's `analyses.yml`:

```yaml
modules:
  recalling:
    path: modules/recalling
    references:
      papAnu4: {fasta: data/papAnu4.fa.gz}
    analyses:
      - name: baboons
        reference: papAnu4
        samples: config/baboons.samples.tsv
        regions: config/papAnu4.regions.tsv   # once checked
```

A project can make the sample table in a step of its own, from its own
spreadsheet or table: see [docs/project-samples.qmd](docs/project-samples.qmd).

See [docs/submodule.qmd](docs/submodule.qmd) for the parent project's files
and for references between modules.

## Develop

`recalling_workflow.py` (schema and targets), `scripts/`, `analyses.yml`,
`pixi.toml` and `test/` are yours; `workflow.py`, `_gwfmodule.py` and
`tools/` belong to the template. See [docs/developing.qmd](docs/developing.qmd).

```bash
pixi run test
pixi run smoke
pixi run lint            # and `pixi run format`
pixi run docs            # render the documentation site into docs/_build
pixi run commit          # commit staged changes with a message written by Claude
pixi run release-check   # the checks before a release
pixi run release minor   # checks, then commits the new version; push main and CI releases it
```

To release a version, run `pixi run release minor` (or `major`, `patch`, an
exact version) on `main` with everything committed. It runs the release
check and commits the new version in `pixi.toml` as "Release vX.Y.Z". Push
`main` (`git push`, or `walls push main` outside the box if walls boxes are
used in this folder) and that is all: once the tests
pass, the Tests workflow creates the tag and the GitHub release. The script
also prints how to move a parent project to the new version.
