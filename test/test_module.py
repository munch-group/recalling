"""
Tests for the module's configuration and targets, and for _gwfmodule.

They build the workflow in a temporary folder (nothing runs). Run them with
`pixi run test`. Keep the tests of _gwfmodule as they are (they belong to the
template) and change the rest to fit your analysis.
"""

import contextlib
import gzip
import hashlib
import http.server
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path

import pytest
import yaml
from gwf import Workflow

ROOT = Path(__file__).parent.parent.resolve()


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ENTRY = _load(ROOT / "recalling_workflow.py", "_test_entry")
gm = ENTRY.gm


@pytest.fixture(autouse=True)
def allow_dirty(monkeypatch):
    # Tests run on working trees with uncommitted changes.
    monkeypatch.setenv(gm.ALLOW_DIRTY_VAR, "1")


REGIONS = ENTRY.regions_table
SAMPLES = ENTRY.sample_table
DOWNLOAD = _load(ROOT / "scripts/download.py", "_test_download")


def example_section():
    config = yaml.safe_load((ROOT / "analyses.yml").read_text())
    section = dict(config["modules"]["recalling"])
    for key in ("path", "output_dir", "run_prefix"):
        section.pop(key, None)
    # paths in a temporary working dir: point them back at the repository
    for ref in section["references"].values():
        ref["fasta"] = str(ROOT / ref["fasta"])
    for analysis in section["analyses"]:
        for key in ("samples", "regions"):
            if analysis.get(key):
                analysis[key] = str(ROOT / analysis[key])
    return section


def build(tmp_path, section=None, **kwargs):
    gwf = Workflow(working_dir=str(tmp_path))
    with _nowarn():
        targets = ENTRY.build(gwf, section or example_section(),
                              prefix="mod", output_dir="steps/mod", **kwargs)
    return gwf, targets


@contextlib.contextmanager
def _nowarn():
    # e.g. "tool environment not installed" in a fresh checkout
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        yield


def write_table(path, rows, columns=("sample", "sex", "r1", "r2")):
    path.write_text("\t".join(columns) + "\n"
                    + "".join("\t".join(r) + "\n" for r in rows))
    return str(path)


# -- this module ---------------------------------------------------------

def test_example_config_is_valid():
    gm.validate(example_section(), ENTRY.SCHEMA)


def test_example_targets(tmp_path):
    gwf, targets = build(tmp_path)
    counts = {step: len(ts) for step, ts in targets.items()}
    # 4 samples in 2 shards; 3 calls per sample (batch 0 diploid, batch 1
    # diploid and haploid); classes: batch 0 2/2 in 7 chunks (chr1 3, chr2 2,
    # 3 scaffolds in groups of 2), PAR 1, X 2, Y 1, M 1
    assert counts == {"reference": 1, "regions": 1, "extract": 1, "reads": 4, "map": 8, "bam": 4,
                      "coverage": 4, "sex": 1, "call": 12, "genotype": 12,
                      "concat": 5, "notebooks": 1}


def test_targets_are_prefixed_and_write_under_output_dir(tmp_path):
    gwf, targets = build(tmp_path)
    for name, target in gwf.targets.items():
        assert name.startswith("mod_")
        for path in target.flattened_outputs():
            assert (tmp_path / path).resolve().is_relative_to((tmp_path / "steps/mod").resolve())


def test_specs_run_in_tool_env_and_are_stamped(tmp_path):
    gwf, targets = build(tmp_path)
    for target in gwf.targets.values():
        if target in targets["notebooks"]:
            continue  # they have an environment of their own
        assert "pixi.lock sha256" in target.spec
        assert "run --frozen" in target.spec and "-e tool" in target.spec
    assert "regions.py sha256" in targets["call"][0].spec
    assert "regions.tsv sha256" in targets["call"][0].spec
    assert "sex_check.py sha256" in targets["sex"][0].spec


def test_specs_do_not_depend_on_location(tmp_path):
    # Specs must not contain the absolute path of the project, or gwf would
    # rerun everything when the project is moved or cloned elsewhere.
    gwf, targets = build(tmp_path, run_prefix=None)
    for target in gwf.targets.values():
        assert str(tmp_path) not in target.spec


def test_runs_are_concatenated_and_reads_are_inputs(tmp_path):
    gwf, targets = build(tmp_path)
    m2 = gwf.targets["mod_reads_example_M2"]
    assert "cat " in m2.spec and len(m2.inputs) == 4
    assert "cat " not in gwf.targets["mod_reads_example_F1"].spec


def test_genotyping_uses_each_samples_ploidy(tmp_path):
    gwf, targets = build(tmp_path)
    x = gwf.targets["mod_genotype_example_1_f2_m1_00000"]
    assert "F1\\tsteps/mod/example/calls/F1/batch_1_ploidy_2.g.vcf.gz" in x.spec
    assert "M1\\tsteps/mod/example/calls/M1/batch_1_ploidy_1.g.vcf.gz" in x.spec
    y = gwf.targets["mod_genotype_example_1_f0_m1_00000"]
    assert "M2\\t" in y.spec and "F1\\t" not in y.spec


def test_intermediates_are_emptied_unless_kept(tmp_path):
    gwf, targets = build(tmp_path)
    assert ": > steps/mod/example/samples/F1/shards/mapped_0001.bam" in targets["bam"][0].spec
    assert ": > " in targets["concat"][0].spec
    section = example_section()
    section["keep_intermediate"] = True
    gwf, targets = build(tmp_path, section)
    assert ": > " not in targets["bam"][0].spec
    assert ": > " not in targets["concat"][0].spec


def test_without_regions_the_analysis_stops_after_the_sex_check(tmp_path):
    section = example_section()
    section["analyses"][0]["regions"] = None
    gwf, targets = build(tmp_path, section)
    assert "call" not in targets and "sex" in targets
    assert targets["coverage"][0].inputs["regions"] == "steps/mod/references/sim/regions.draft.tsv"
    with pytest.warns(UserWarning, match="no `regions` table"):
        ENTRY.build(Workflow(working_dir=str(tmp_path)), section, prefix="mod",
                    output_dir="steps/mod")


def test_without_sexes_the_analysis_stops_after_the_sex_check(tmp_path):
    section = example_section()
    table = (ROOT / "data/example/samples.tsv").read_text().replace("\tM\t", "\t\t")
    (tmp_path / "samples.tsv").write_text(table)
    for f in [*(ROOT / "data/example").glob("*.fastq.gz"),
              *(ROOT / "data/example").glob("*.bam")]:
        (tmp_path / f.name).symlink_to(f)
    section["analyses"][0]["samples"] = str(tmp_path / "samples.tsv")
    gwf, targets = build(tmp_path, section)
    assert "call" not in targets and len(targets["bam"]) == 4


def test_a_sample_table_made_by_another_target_is_waited_for(tmp_path):
    section = example_section()
    section["analyses"].append(dict(section["analyses"][0], name="later",
                                    samples="steps/tables/s.tsv"))

    def define(output):
        gwf = Workflow(working_dir=str(tmp_path))
        gwf.target("tables", inputs=[], outputs=[output])
        return ENTRY.build(gwf, section, prefix="mod", output_dir="steps/mod")

    with pytest.raises(gm.ConfigError, match="s.tsv"):  # nothing makes it
        define("steps/tables/other.tsv")
    with pytest.warns(UserWarning, match="later waits.*tables makes"):
        targets = define("steps/tables/s.tsv")
    assert len(targets["bam"]) == 4  # those of the other analysis
    (tmp_path / "steps/tables").mkdir(parents=True)
    url = "https://example.org/{}.fastq.gz"
    write_table(tmp_path / "steps/tables/s.tsv",
                [["A", "F", url.format(1), url.format(2), "", "", "10", "10"]],
                SAMPLES.COLUMNS)
    with _nowarn():
        targets = define("steps/tables/s.tsv")
    assert len(targets["bam"]) == 5
    assert "steps/tables/s.tsv" in map(str, targets["sex"][1].inputs.values())


def test_a_regions_table_made_by_another_target_is_waited_for(tmp_path):
    section = example_section()
    section["analyses"][0]["regions"] = "steps/tables/regions.tsv"
    gwf = Workflow(working_dir=str(tmp_path))
    gwf.target("tables", inputs=[], outputs=["steps/tables/regions.tsv"])
    with pytest.warns(UserWarning, match="example waits.*regions.tsv does not exist yet"):
        targets = ENTRY.build(gwf, section, prefix="mod", output_dir="steps/mod")
    assert set(targets) == {"reference", "regions"}


def test_the_documented_project_step_works(tmp_path):
    """The files in docs/project-samples.qmd, in a project of their own."""
    page = (ROOT / "docs/project-samples.qmd").read_text()
    files = dict(re.findall(r"^```\{\.\w+ filename=\"([^\"]+\.\w+)\"\}\n(.*?)^```$",
                            page, re.M | re.S))
    for name in ("scripts/sample_list.py", "project_workflow.py", "analyses.yml"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(files[name])
    (tmp_path / "_gwfmodule.py").write_text((ROOT / "_gwfmodule.py").read_text())
    (tmp_path / "modules").mkdir()
    (tmp_path / "modules/recalling").symlink_to(ROOT)
    (tmp_path / "data").mkdir()
    (tmp_path / "data/samples.tsv").write_text(
        "id\tsex\taccession\nA\tF\tSAMEA1\nB\t\t\nC\t\tSAMEA3\n")
    listed = subprocess.run([sys.executable, "scripts/sample_list.py", "data/samples.tsv"],
                            cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert listed == "SAMEA1\tA\tF\nSAMEA3\tC\t\n"

    with pytest.warns(UserWarning, match="steps/project/samples.tsv.*project_samples makes"):
        _, targets = gm.workflow_from_yaml(tmp_path / "analyses.yml")
    assert "bam" not in targets["recalling"]
    url = "https://example.org/{}.fastq.gz"
    write_table(tmp_path / "steps/project/samples.tsv",
                [["A", "F", url.format(1), url.format(2), "", "", "10", "10"]],
                SAMPLES.COLUMNS)
    with _nowarn():
        _, targets = gm.workflow_from_yaml(tmp_path / "analyses.yml")
    assert len(targets["recalling"]["bam"]) == 1


def test_urls_are_downloaded_and_need_sizes(tmp_path):
    url = "https://ftp.sra.ebi.ac.uk/vol1/fastq/ERR109/031/ERR10941631/ERR10941631_{}.fastq.gz"
    md5 = "b095ebf1af89b33eda147cecd7d7486e"
    table = write_table(tmp_path / "s.tsv",
                        [["A", "F", url.format(1), url.format(2), md5, md5, "9e9", "9e9"]],
                        SAMPLES.COLUMNS)
    section = example_section()
    section["analyses"] = [{"name": "x", "reference": "sim", "samples": table}]
    with pytest.raises(gm.ConfigError, match="not a number"):
        build(tmp_path, section)
    write_table(tmp_path / "s.tsv",
                [["A", "F", url.format(1), url.format(2), md5, md5, "4000000000",
                  "4000000000"]], SAMPLES.COLUMNS)
    gwf, targets = build(tmp_path, section)
    reads = targets["reads"][0]
    download = targets["download"][0]
    assert download.inputs == {} and md5 in download.spec and url.format(1) in download.spec
    assert list(reads.inputs.values()) == download.outputs["fastqs"]
    assert "steps/mod/x/samples/A/fastq/run1_R1.fastq.gz" in download.outputs["fastqs"]
    assert "emptied after use" in reads.spec and url.format(1) not in reads.spec
    assert len(targets["map"]) == 2  # 8 GB at 4 GB per shard
    write_table(tmp_path / "s.tsv", [["A", "F", url.format(1), url.format(2)]])
    with pytest.raises(gm.ConfigError, match="r1_bytes"):
        build(tmp_path, section)


def url_section(tmp_path, n, **settings):
    rows = [[f"S{i}", "F", f"https://x.org/{i}_1.fastq.gz", f"https://x.org/{i}_2.fastq.gz",
             "", "", "10", "10"] for i in range(n)]
    table = write_table(tmp_path / "s.tsv", rows, SAMPLES.COLUMNS)
    return {**example_section(), **settings,
            "analyses": [{"name": "x", "reference": "sim", "samples": table}]}


def test_downloads_are_capped(tmp_path):
    section = url_section(tmp_path, 6, max_downloads=2)

    def waits():
        _, targets = build(tmp_path, section)
        return {t.name[-2:]: t.inputs.get("after", "")[len("steps/mod/x/samples/"):][:2]
                for t in targets["download"]}
    assert waits() == {"S0": "", "S1": "", "S2": "S0", "S3": "S1", "S4": "S2", "S5": "S3"}
    # finished ones wait for nothing, and nothing waits for them: a rerun of
    # one download must not make gwf repeat others
    for s in ("S0", "S3"):
        d = tmp_path / "steps/mod/x/samples" / s / "fastq"
        d.mkdir(parents=True)
        for r in ("R1", "R2"):
            (d / f"run1_{r}.fastq.gz").touch()
    assert waits() == {"S0": "", "S3": "", "S1": "", "S2": "", "S4": "S1", "S5": "S2"}
    section["max_downloads"] = 100
    assert set(waits().values()) == {""}


def test_download_only(tmp_path):
    section = url_section(tmp_path, 3, max_downloads=2)
    del section["analyses"][0]["reference"]
    with pytest.raises(gm.ConfigError, match="no reference None"):
        build(tmp_path, section)
    section["analyses"][0].update(download_only=True, regions="not/made.tsv")
    with _nowarn():
        _, targets = build(tmp_path, section)
    assert len(targets["download"]) == 3
    assert set(targets) == {"reference", "regions", "download"}  # of the reference
    # another analysis can use the files: gwf knows where they come from, and
    # they are not emptied, not being that analysis's own
    fastqs = targets["download"][0].outputs["fastqs"]
    for f in fastqs:
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_bytes(b"x")
    table = write_table(tmp_path / "t.tsv", [["S0", "F", *fastqs]])
    section["analyses"].append({"name": "y", "reference": "sim", "samples": table})
    _, targets = build(tmp_path, section)
    reads, = targets["reads"]
    assert list(reads.inputs.values()) == fastqs and ": > " not in reads.spec
    assert len(targets["download"]) == 3 and "after" not in targets["download"][0].inputs


def test_local_reads_have_no_download_step(tmp_path):
    _, targets = build(tmp_path)
    assert "download" not in targets
    assert all("fastq/" not in t.spec for t in targets["reads"]
               if t.name != "mod_reads_example_M2")  # has a BAM


@pytest.mark.parametrize("walltime, seconds", [
    ("2-00:00:00", 172800), ("01:30:00", 5400), ("1-12", 129600), ("90", 5400), ("10:30", 630)])
def test_walltime_in_seconds(walltime, seconds):
    assert ENTRY._seconds(walltime) == seconds


@pytest.fixture
def flaky(monkeypatch):
    """
    A server that cuts every answer off after `limit` bytes, and answers the
    first `busy` requests with 503, or the first ones with `answers`: a status,
    or a text sent as if it were the file.
    """
    class Handler(http.server.BaseHTTPRequestHandler):
        files, limit, starts, ranges, busy = {}, 400, [], True, 0
        answers = []

        def do_GET(self):
            data = self.files.get(self.path)
            if self.busy:
                type(self).busy -= 1
                self.send_error(503)
                return
            answer = self.answers.pop(0) if self.answers else None
            if isinstance(answer, int):
                self.send_error(answer)
                return
            if answer:
                self.send_response(200)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)
                return
            if data is None:
                self.send_error(404)
                return
            start = 0
            if self.ranges and self.headers.get("Range"):
                start = int(self.headers["Range"].split("=")[1].split("-")[0])
            self.starts.append(start)
            self.send_response(206 if start else 200)
            if start:
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            self.wfile.write(data[start:start + self.limit])

        def log_message(self, *args):
            pass

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(DOWNLOAD, "ATTEMPTS", 2)
    monkeypatch.setattr(DOWNLOAD, "WAIT", 0)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Handler.url = f"http://127.0.0.1:{server.server_port}"
    yield Handler
    server.shutdown()
    server.server_close()


def fetch(server, path, data, md5=None, seconds=60):
    return DOWNLOAD.fetch(server.url + "/f", str(path), len(data),
                          md5 or hashlib.md5(data).hexdigest(),
                          time.time() + seconds, wait=0)


def test_downloads_resume(tmp_path, flaky):
    data = flaky.files["/f"] = bytes(range(250)) * 4
    out = tmp_path / "f"
    assert fetch(flaky, out, data) and out.read_bytes() == data
    assert flaky.starts == [0, 400, 800]
    assert fetch(flaky, out, data) and len(flaky.starts) == 3  # not again
    # from what an earlier job left, also when that was emptied after use
    out.write_bytes(b"")
    (tmp_path / "f.part").write_bytes(data[:900])
    assert fetch(flaky, out, data) and out.read_bytes() == data
    assert flaky.starts[3:] == [900]


def test_bad_downloads_are_not_kept(tmp_path, flaky):
    data = flaky.files["/f"] = b"x" * 300
    out = tmp_path / "f"
    assert not fetch(flaky, out, data, md5="0" * 32) and not list(tmp_path.iterdir())
    assert flaky.starts == [0, 0, 0]  # three times wrong is enough
    assert not fetch(flaky, out, data + b"y") and not out.exists()  # wrong size
    # a partial file of something else is thrown away
    (tmp_path / "f.part").write_bytes(b"z" * 100)
    assert fetch(flaky, out, data) and out.read_bytes() == data
    # out of time: what there is stays for the next job
    out.unlink()
    (tmp_path / "f.part").write_bytes(b"x" * 100)
    assert not fetch(flaky, out, data, seconds=0)
    assert (tmp_path / "f.part").stat().st_size == 100
    # a missing file does not stop the others
    with pytest.raises(SystemExit) as e:
        files = [f"{flaky.url}/none", str(tmp_path / "n"), "5", "-",
                 f"{flaky.url}/f", str(out), "300", "-"]
        DOWNLOAD.main(["--seconds", "60", *files])
    assert e.value.code == 1 and out.read_bytes() == data


def test_server_without_ranges(tmp_path, flaky):
    data = flaky.files["/f"] = b"x" * 300
    flaky.ranges = False
    (tmp_path / "f.part").write_bytes(b"x" * 100)
    assert fetch(flaky, tmp_path / "f", data) and (tmp_path / "f").read_bytes() == data


def test_downloads_wait_for_a_busy_server(tmp_path, flaky, monkeypatch, capsys):
    data = flaky.files["/f"] = b"x" * 300
    out, part = tmp_path / "f", tmp_path / "f.part"
    part.write_bytes(b"x" * 100)
    flaky.busy = 5  # more than ATTEMPTS
    assert fetch(flaky, out, data) and flaky.starts == [100]
    # not for ever; what there is stays for the next job
    out.unlink()
    part.write_bytes(b"x" * 100)
    monkeypatch.setattr(DOWNLOAD, "PATIENCE", 0)
    flaky.busy = 5
    assert not fetch(flaky, out, data)
    assert flaky.busy == 4 and part.stat().st_size == 100
    assert "HTTP status 503" in capsys.readouterr().out


def test_missing_files_are_given_up_soon(tmp_path, flaky, capsys):
    assert not fetch(flaky, tmp_path / "f", b"x")
    assert "nothing in 2 attempts (HTTP status 404" in capsys.readouterr().out


def test_a_refusal_among_busy_answers_is_not_final(tmp_path, flaky, capsys):
    data = flaky.files["/f"] = b"x" * 300
    out, part = tmp_path / "f", tmp_path / "f.part"
    part.write_bytes(b"x" * 100)
    flaky.answers[:] = [503, 503, 503, 403, 503, 403, 503]
    assert fetch(flaky, out, data) and flaky.starts == [100]
    out.unlink()
    flaky.answers[:] = [503, 403, 403, 403]  # two in a row (ATTEMPTS) are
    assert not fetch(flaky, out, data)
    assert flaky.answers == [403] and "HTTP status 403" in capsys.readouterr().out


def test_what_there_is_survives_a_busy_server(tmp_path, flaky, capsys):
    data = flaky.files["/f"] = b"x" * 300
    (tmp_path / "f.part").write_bytes(b"x" * 100)
    # a page sent as a success: curl cannot continue the file with it
    flaky.answers[:] = [503, 503, b"busy", 503, b"busy"]
    assert fetch(flaky, tmp_path / "f", data) and flaky.starts == [100]
    assert "starting over" not in capsys.readouterr().out


def test_messages_are_not_taken_for_the_file(tmp_path, flaky, monkeypatch, capsys):
    monkeypatch.setattr(DOWNLOAD, "SHORT", 50)
    data = flaky.files["/f"] = b"x" * 300
    flaky.answers[:] = [b"try later"] * 5  # more than WRONG and ATTEMPTS
    assert fetch(flaky, tmp_path / "f", data) and (tmp_path / "f").read_bytes() == data
    assert capsys.readouterr().out.count("got a message, not the file: b'try later'") == 5
    # not for ever
    (tmp_path / "f").unlink()
    monkeypatch.setattr(DOWNLOAD, "PATIENCE", 0)
    flaky.answers[:] = [b"try later"] * 5
    assert not fetch(flaky, tmp_path / "f", data) and not list(tmp_path.iterdir())
    assert len(flaky.answers) == 4


def test_reference_url_is_downloaded_and_checked(tmp_path):
    section = example_section()
    section["references"]["sim"]["fasta"] = "https://example.org/genome.fa.gz"
    section["references"]["sim"]["sha256"] = "0" * 64
    gwf, targets = build(tmp_path, section)
    ref = targets["reference"][0]
    assert ref.inputs == {} and "curl" in ref.spec and "sha256sum -c" in ref.spec


def test_bad_configurations_are_reported(tmp_path):
    section = example_section()
    section["analyses"][0]["reference"] = "nope"
    with pytest.raises(gm.ConfigError, match="no reference 'nope'"):
        build(tmp_path, section)
    section = example_section()
    section["analyses"][0]["chunksize"] = 5
    with pytest.raises(gm.ConfigError, match="unknown key 'chunksize'"):
        build(tmp_path, section)
    section = example_section()
    section["analyses"].append(dict(section["analyses"][0]))
    with pytest.raises(gm.ConfigError, match="unique"):
        build(tmp_path, section)


def test_records_are_written(tmp_path):
    build(tmp_path)
    out = tmp_path / "steps/mod"
    assert (out / "config.yml").exists()
    assert (out / "provenance.json").exists()
    history = (out / "provenance-history.jsonl").read_text().splitlines()
    build(tmp_path)  # unchanged: no new history line
    assert (out / "provenance-history.jsonl").read_text().splitlines() == history


# -- scripts/regions.py and scripts/samples.py ----------------------------

def rows(*spec):
    return [{"region": c, "chrom": c, "start": s, "end": e, "batch": b,
             "female_ploidy": f, "male_ploidy": m} for c, s, e, b, f, m in spec]


def test_chunks_cut_long_regions_and_group_short_ones():
    found = REGIONS.chunks(rows(("a", 0, 25, "0", 2, 2), ("b", 0, 5, "0", 2, 2),
                                ("c", 0, 5, "0", 2, 2), ("d", 0, 10, "0", 2, 2)),
                           chunk_size=10, segments_per_group=2)
    assert found == [[("a", 1, 10)], [("a", 11, 20)], [("a", 21, 25)],
                     [("b", 1, 5), ("c", 1, 5)], [("d", 1, 10)]]


def test_calling_sets_and_classes_follow_sex():
    table = rows(("A", 0, 9, "0", 2, 2), ("X", 0, 9, "1", 2, 1), ("Y", 0, 9, "1", 0, 1))
    assert set(REGIONS.calling_sets(table, "F")) == {("0", 2), ("1", 2)}
    assert set(REGIONS.calling_sets(table, "M")) == {("0", 2), ("1", 1)}
    assert ("1", 0, 1) not in REGIONS.genotyping_classes(table, ["F", "F"])
    assert ("1", 0, 1) in REGIONS.genotyping_classes(table, ["F", "M"])


def test_draft_batches_and_special_contigs():
    fai = ["c1\t20\t0\t60\t61\n", "c2\t20\t0\t60\t61\n", "x\t5\t0\t60\t61\n"]
    found = REGIONS.draft(fai, batch_length=30, special={"x": "chrX"})
    assert [(r["chrom"], r["batch"], r["female_ploidy"], r["male_ploidy"]) for r in found] == \
        [("c1", "0", 2, 2), ("c2", "0", 2, 2), ("x", "1", 2, 1)]


def test_regions_script_matches_build(tmp_path):
    # the intervals a genotype target writes are the chunk build() counted
    out = REGIONS.chunks([r for r in REGIONS.read(ROOT / "data/example/regions.tsv")
                          if r["batch"] == "0"], 20000, 2)
    assert len(out) == 7
    with contextlib.redirect_stdout(open(tmp_path / "out", "w")):
        REGIONS.main(["chunk", str(ROOT / "data/example/regions.tsv"), "0", "2", "2", "6",
                      "--chunk-size", "20000", "--segments-per-group", "2"])
    assert (tmp_path / "out").read_text() == "scaffold_3:1-3000\n"


def test_regions_table_errors(tmp_path):
    p = tmp_path / "r.tsv"
    p.write_text("region\tchrom\tstart\tend\tbatch\tfemale_ploidy\n")
    with pytest.raises(REGIONS.RegionsError, match="male_ploidy"):
        REGIONS.read(p)
    p.write_text("\t".join(REGIONS.COLUMNS) + "\na\ta\t5\t5\t0\t2\t2\n")
    with pytest.raises(REGIONS.RegionsError, match="less than end"):
        REGIONS.read(p)


def test_reads_are_extracted_from_bams(tmp_path):
    _, targets = build(tmp_path)
    extract, = targets["extract"]
    assert extract.name == "mod_extract_example_M2"
    assert [Path(p).name for p in extract.inputs["bams"]] == ["M2_run2.bam"]
    fastqs = [f"steps/mod/example/samples/M2/fastq/run2_{r}.fastq.gz" for r in ("R1", "R2")]
    assert extract.outputs["fastqs"] == fastqs
    reads = next(t for t in targets["reads"] if t.name == "mod_reads_example_M2")
    assert [reads.inputs["run2_r1"], reads.inputs["run2_r2"]] == fastqs
    assert reads.inputs["run1_r1"].endswith("data/example/M2_run1_R1.fastq.gz")
    for f in fastqs:  # emptied after use; the user's own files never are
        assert f": > {f} " in reads.spec
    assert reads.spec.count(": > ") == 2
    section = example_section()
    section["analyses"][0]["keep_intermediate"] = True
    _, targets = build(tmp_path, section)
    assert all(": > " not in t.spec for t in targets["reads"])


def test_samples_given_as_bams_are_capped(tmp_path):
    (tmp_path / "a.bam").write_bytes(b"x")
    table = write_table(tmp_path / "s.tsv", [[f"S{i}", "F", "a.bam"] for i in range(6)],
                        ["sample", "sex", "bam"])
    section = example_section()
    section["analyses"] = [{"name": "x", "reference": "sim", "samples": table}]
    section["max_bam_samples"] = 2

    def waits():
        _, targets = build(tmp_path, section)
        finished = {t.outputs["bam"]: t.name[-2:] for t in targets["bam"]}
        return {t.name[-2:]: finished[t.inputs["after"]] if "after" in t.inputs else ""
                for t in targets["extract"]}

    def make(sample, *files):
        for f in files:
            path = tmp_path / "steps/mod/x/samples" / sample / f
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    fastqs = ["fastq/run1_R1.fastq.gz", "fastq/run1_R2.fastq.gz"]
    assert waits() == {"S0": "", "S1": "", "S2": "S0", "S3": "S1", "S4": "S2", "S5": "S3"}
    # extracted but not finished: holds its place, waits for nothing
    make("S3", *fastqs)
    assert waits() == {"S3": "", "S0": "", "S1": "S3", "S2": "S0", "S4": "S1", "S5": "S2"}
    # finished: waits for nothing, and nothing waits for it
    make("S3", "S3.bam")
    make("S0", *fastqs, "S0.bam")
    assert waits() == {"S0": "", "S3": "", "S1": "", "S2": "", "S4": "S1", "S5": "S2"}
    # more extracted than the limit: none is extracted again
    for s in ("S1", "S2", "S4"):
        make(s, *fastqs)
    assert waits() == {"S0": "", "S3": "", "S1": "", "S2": "", "S4": "", "S5": "S2"}
    section["max_bam_samples"] = 100
    assert set(waits().values()) == {""}


def test_bam_lines_of_the_sample_table(tmp_path):
    (tmp_path / "a.bam").write_bytes(b"x" * 1000)
    columns = ["sample", "sex", "bam", "bam_md5"]
    md5 = "b095ebf1af89b33eda147cecd7d7486e"
    t = write_table(tmp_path / "s.tsv", [["A", "F", "a.bam", md5]], columns)
    sample = SAMPLES.read(t)["A"]
    assert sample["runs"][0]["bam"] == str(tmp_path / "a.bam")
    assert SAMPLES.total_bytes(sample) == 1000
    section = example_section()
    section["analyses"] = [{"name": "x", "reference": "sim", "samples": t}]
    assert md5 in build(tmp_path, section)[1]["extract"][0].spec
    for bad in ("https://example.org/a.bam", "a.cram"):
        write_table(tmp_path / "s.tsv", [["A", "F", bad, ""]], columns)
        with pytest.raises(SAMPLES.SamplesError, match="path of a .bam file"):
            SAMPLES.read(t)
    columns = ["sample", "sex", "r1", "r2", "bam"]
    write_table(tmp_path / "s.tsv", [["A", "F", "1.fq", "2.fq", "a.bam"]], columns)
    with pytest.raises(SAMPLES.SamplesError, match="not both"):
        SAMPLES.read(t)
    write_table(tmp_path / "s.tsv", [["A", "F", "", "", ""]], columns)
    with pytest.raises(SAMPLES.SamplesError, match="r1 is empty"):
        SAMPLES.read(t)


def test_bam_bytes_stand_in_for_a_bam_that_is_elsewhere(tmp_path):
    def table(size, columns=("sample", "sex", "bam", "bam_bytes")):
        return write_table(tmp_path / "s.tsv", [["A", "F", "a.bam", size]], list(columns))

    def targets():
        section = example_section()
        section["analyses"] = [{"name": "x", "reference": "sim", "samples": str(tmp_path / "s.tsv"),
                                "gigabytes_per_shard": 1}]
        return build(tmp_path, section)[1]

    table("2500000000")  # as in CI: there is no a.bam
    given = targets()
    assert len(given["map"]) == 3
    table("")
    with pytest.raises(gm.ConfigError, match="sample A: .*No such file"):
        targets()
    table("big")
    with pytest.raises(SAMPLES.SamplesError, match="bam_bytes is not a number"):
        SAMPLES.read(tmp_path / "s.tsv")
    with open(tmp_path / "a.bam", "wb") as f:
        f.truncate(2_500_000_000)  # a sparse file
    table("")
    looked_up = targets()
    # only the sex step has the table's checksum in its spec
    assert ({t.name: t.spec for step in given for t in given[step] if step != "sex"}
            == {t.name: t.spec for step in looked_up for t in looked_up[step] if step != "sex"})


TOOLS = ROOT / ".pixi/envs/tool/bin"


@pytest.mark.skipif(not (TOOLS / "samtools").exists(),
                    reason="the tool environment is not installed")
def test_extracted_reads_are_the_sequenced_reads(tmp_path):
    def run(name, records, groups=("M",)):
        header = ["@HD\tVN:1.6", "@SQ\tSN:c\tLN:1000"]
        header += [f"@RG\tID:{g}\tSM:{g}" for g in groups]
        (tmp_path / "x.sam").write_text("\n".join(header + records) + "\n")
        env = dict(os.environ, PATH=f"{TOOLS}:{os.environ['PATH']}")
        subprocess.run(["samtools", "view", "-b", "-o", "x.bam", "x.sam"], cwd=tmp_path,
                       env=env, check=True)
        (tmp_path / name).mkdir()
        done = subprocess.run(
            ["bash", ROOT / "scripts/extract_reads.sh", "x.bam", f"{name}/1.fastq.gz",
             f"{name}/2.fastq.gz", ".", "0"], cwd=tmp_path, env=env,
            capture_output=True, text=True)
        found = [(tmp_path / name / f"{k}.fastq.gz") for k in (1, 2)]
        return done, [gzip.open(f, "rt").read().splitlines() if f.exists() else None
                      for f in found]

    def record(name, flag, cigar, seq, qual, *tags):
        place = ["*", "0", "0", "*", "*", "0"] if flag & 4 else ["c", "9", "60", cigar, "=", "9"]
        return "\t".join([name, str(flag), *place, "0", seq, qual, *tags])

    records = [
        record("a", 99, "4M", "AACG", "IIII", "OQ:Z:ABCD"),  # original qualities
        record("a", 147, "4M", "AACG", "IIII", "OQ:Z:ABCD"),  # reverse strand
        record("a", 99 + 256, "2H2M", "CG", "II"),  # secondary, clipped
        record("a", 147 + 2048, "2M2H", "AA", "II"),  # supplementary
        *(record(f"d{i}", flag + 1024 + 512, "4M", "ACCC", "IIII")  # duplicate, QC fail
          for i in range(9) for flag in (99, 147)),
        record("u", 77, "*", "TTTT", "ABCD"), record("u", 141, "*", "GGGG", "ABCD"),
        record("alone", 99, "4M", "ACGT", "IIII")]
    done, (r1, r2) = run("good", records)
    assert done.returncode == 0 and "23 reads, of which 1 left out" in done.stderr
    assert r1[::4] == r2[::4] and len(r1) == len(r2) == 4 * 11
    at = r1.index("@a")
    assert (r1[at + 1], r1[at + 3], r2[at + 1], r2[at + 3]) == ("AACG", "ABCD", "CGTT", "DCBA")
    assert "@u" in r1

    done, found = run("mixed", records, groups=("M", "N"))
    assert done.returncode == 1 and "2 samples" in done.stderr and found == [None, None]
    done, found = run("single", [record(f"s{i}", 0, "4M", "ACGT", "IIII") for i in range(5)])
    assert done.returncode == 1 and "paired reads" in done.stderr and found == [None, None]


def test_sample_table_errors(tmp_path):
    t = write_table(tmp_path / "s.tsv", [["A", "F", "a1", "a2"], ["A", "M", "b1", "b2"]])
    with pytest.raises(SAMPLES.SamplesError, match="different sexes"):
        SAMPLES.read(t)
    t = write_table(tmp_path / "s.tsv", [["A", "X", "a1", "a2"]])
    with pytest.raises(SAMPLES.SamplesError, match="sex must be"):
        SAMPLES.read(t)
    t = write_table(tmp_path / "s.tsv", [["A", "F", "a1", "a2"]], ("sample", "sex", "r1", "r2"))
    assert SAMPLES.read(t)["A"]["runs"][0]["r1"] == str(tmp_path / "a1")


def test_converters(tmp_path):
    panel = tmp_path / "t2.txt"
    cols = ["PDGP_ID", "BAM_FOLDER", "GENETIC_SEX", "RUN_ACCESSION", "R1_OR_R2",
            "FASTQ_FTP", "FASTQ_BYTES", "FASTQ_MD5"]
    lines = [cols, ["PD_1", "G", "M", "ERR1", "R1", "ftp.sra.ebi.ac.uk/x_1.fastq.gz", "10", "a" * 32],
             ["PD_1", "G", "M", "ERR1", "R2", "ftp.sra.ebi.ac.uk/x_2.fastq.gz", "11", "b" * 32],
             ["PD_2", "H", "F", "ERR2", "R1", "ftp.sra.ebi.ac.uk/y_1.fastq.gz", "1", "c" * 32]]
    panel.write_text("".join("\t".join(line) + "\n" for line in lines))
    found = SAMPLES.from_panel(panel, "BAM_FOLDER", "G")
    assert found == [{"sample": "PD_1", "sex": "M",
                      "r1": "https://ftp.sra.ebi.ac.uk/x_1.fastq.gz", "r1_md5": "a" * 32,
                      "r1_bytes": "10", "r2": "https://ftp.sra.ebi.ac.uk/x_2.fastq.gz",
                      "r2_md5": "b" * 32, "r2_bytes": "11"}]
    ena = tmp_path / "ena.tsv"
    ena.write_text("run_accession\tsample_alias\tfastq_ftp\tfastq_md5\tfastq_bytes\n"
                   "ERR3\tS\tftp.x/E_1.fastq.gz;ftp.x/E_2.fastq.gz\t" + "d" * 32 + ";"
                   + "e" * 32 + "\t5;6\n")
    assert SAMPLES.from_ena(ena)[0]["r2"] == "https://ftp.x/E_2.fastq.gz"


def ena_run(run, sample, alias, study="PRJEB1", files=2, **other):
    row = dict.fromkeys(SAMPLES.ENA_FIELDS, "")
    names = [f"ftp.x/{run}_{i}.fastq.gz" for i in (1, 2)][:files]
    row.update(run_accession=run, sample_accession=sample, sample_alias=alias,
               study_accession=study, library_strategy="WGS", instrument_platform="ILLUMINA",
               fastq_ftp=";".join(names), fastq_md5=";".join(["a" * 32] * files),
               fastq_bytes=";".join(["5"] * files), **other)
    return row


def fake_ena(*runs):
    """ENA's search on these runs: field="value" [OR field="value" ...]."""
    def search(query):
        wanted = [q.split("=", 1) for q in query.split(" OR ")]
        return [r for r in runs if any(r[f] == v.strip('"') for f, v in wanted)]
    return search


def lookup(text, *runs, **options):
    return SAMPLES.from_accessions(SAMPLES.read_identifiers(text.splitlines()),
                                   search=fake_ena(*runs), **options)


def test_samples_are_found_by_name_and_accession(tmp_path):
    runs = [ena_run("ERR2", "SAMEA1", "PD_1"), ena_run("ERR1", "SAMEA1", "PD_1"),
            ena_run("SRR3", "SAMN2", "my baboon", secondary_sample_accession="SRS2"),
            ena_run("ERR4", "SAMEA3", "PD_3")]
    rows = lookup("# list\nPD_1\t\tF\nSRS2\nSAMEA3\tthird\tM\n", *runs)
    assert [(r["sample"], r["sex"], r["r1"]) for r in rows] == [
        ("PD_1", "F", "https://ftp.x/ERR1_1.fastq.gz"),
        ("PD_1", "F", "https://ftp.x/ERR2_1.fastq.gz"),
        ("third", "M", "https://ftp.x/ERR4_1.fastq.gz"),
        ("my_baboon", "", "https://ftp.x/SRR3_1.fastq.gz")]
    # what it writes is a sample table
    with open(tmp_path / "s.tsv", "w") as f:
        SAMPLES._write(rows, f)
    assert len(SAMPLES.read(tmp_path / "s.tsv")["PD_1"]["runs"]) == 2
    # a study gives all its samples; more accessions than fit in one query
    assert len(lookup("PRJEB1", *runs)) == 4
    assert len(lookup("PD_1\nPD_3", *runs, batch=1)) == 3


def test_unusable_runs_are_left_out_or_reported(capsys):
    good = ena_run("ERR1", "SAMEA1", "A")
    rna = {**ena_run("ERR2", "SAMEA1", "A"), "library_strategy": "RNA-Seq"}
    single = ena_run("ERR3", "SAMEA2", "B", files=1)
    bam_only = ena_run("ERR4", "SAMEA3", "C", files=0)
    assert len(lookup("A", good, rna)) == 1
    assert "ERR2 is RNA-Seq" in capsys.readouterr().err
    assert len(lookup("A", good, rna, strategies=())) == 2
    with pytest.raises(SAMPLES.SamplesError) as e:
        lookup("A\nB\nC\nD", good, single, bam_only)
    for text in ("ERR3 is not paired-end", "ERR4 has no FASTQ", "D: not found"):
        assert text in str(e.value)
    assert len(lookup("A\nB\nD", good, single, skip_missing=True)) == 1


def test_ambiguous_names_are_refused():
    runs = [ena_run("ERR1", "SAMEA1", "A"), ena_run("ERR2", "SAMEA2", "A", study="PRJEB2")]
    with pytest.raises(SAMPLES.SamplesError, match="give accessions, or --study"):
        lookup("A", *runs)
    assert len(lookup("A", *runs, study="PRJEB2")) == 1
    with pytest.raises(SAMPLES.SamplesError, match="both named A"):
        lookup("SAMEA1\nSAMEA2", *runs)
    # one individual submitted as two samples: named so on purpose
    assert {r["sample"] for r in lookup("SAMEA1\tX\nSAMEA2\tX", *runs)} == {"X"}
    with pytest.raises(SAMPLES.SamplesError, match="different sexes"):
        lookup("SAMEA1\tX\tF\nSAMEA2\tX\tM", *runs)
    for bad in ("A\tbad name", "A\t\tfemale", "\n"):
        with pytest.raises(SAMPLES.SamplesError):
            SAMPLES.read_identifiers([bad])


# -- _gwfmodule (template) -----------------------------------------------

def test_validate_fills_defaults_and_reports_all_errors():
    schema = {"type": "object", "required": ["a"],
              "properties": {"a": {"type": "integer", "minimum": 1},
                             "b": {"type": "string", "default": "x"}},
              "additionalProperties": False}
    assert gm.validate({"a": 2}, schema) == {"a": 2, "b": "x"}
    with pytest.raises(gm.ConfigError) as e:
        gm.validate({"a": 0, "c": 1}, schema)
    assert "less than 1" in str(e.value) and "unknown key 'c'" in str(e.value)
    with pytest.raises(gm.ConfigError, match="expected integer"):
        gm.validate({"a": True}, schema)


def test_write_if_changed(tmp_path):
    p = tmp_path / "f.txt"
    assert gm.write_if_changed(p, "a")
    assert not gm.write_if_changed(p, "a")
    assert gm.write_if_changed(p, "b")


def test_stamp_changes_with_content(tmp_path):
    gwf = Workflow(working_dir=str(tmp_path))
    with _nowarn():
        m = gm.Module(ROOT, gwf, {}, {"type": "object"}, prefix="x", output_dir="out")
    f = tmp_path / "script.py"
    f.write_text("print(1)")
    before = m.stamp(f)
    f.write_text("print(2)")
    assert m.stamp(f) != before


def test_dirty_repository_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv(gm.ALLOW_DIRTY_VAR)
    state = {"dirty": True, "changes": [" M file.py"]}
    with pytest.raises(gm.DirtyRepositoryError):
        gm._check_clean("Module x", state)
    gm._check_clean("Module x", {"dirty": False, "changes": []})


def test_target_name_is_valid():
    assert gm.target_name("my-mod", "gc", "a b") == "my_mod_gc_a_b"
    assert gm.target_name("1x") == "_1x"


def one_module(tmp_path, **analysis):
    section = example_section()
    section["analyses"] = [dict(section["analyses"][0], **analysis)]
    return {"path": str(ROOT), **section}


def test_workflow_from_yaml_with_references(tmp_path):
    second = one_module(tmp_path, name="b")
    second["references"] = {"sim": {"fasta": "@first:reference/sim:fasta"}}
    (tmp_path / "analyses.yml").write_text(yaml.safe_dump({
        "modules": {"first": one_module(tmp_path, name="a"),
                    "second": {**second, "output_dir": "steps/second"}}}))
    with _nowarn():
        gwf, targets = gm.workflow_from_yaml(tmp_path / "analyses.yml")
    fasta = targets["first"]["reference"][0].outputs["fasta"]
    assert targets["second"]["reference"][0].inputs["fasta"] == fasta
    assert "first_concat_a_1_f0_m1" in gwf.targets and "second_sex_b" in gwf.targets


def test_bad_reference_is_reported():
    with pytest.raises(gm.ConfigError, match="no module"):
        gm.resolve_refs("@nope:gc", {})
    assert gm.resolve_refs("@@literal", {}) == "@literal"


def test_workflow_from_yaml_with_root(tmp_path):
    # e.g. a smoke-run configuration in a subfolder (GWF_ANALYSES), whose
    # paths are relative to the workflow folder
    (tmp_path / "smoke").mkdir()
    (tmp_path / "smoke/analyses.yml").write_text(yaml.safe_dump({
        "modules": {"m": {**one_module(tmp_path), "output_dir": "steps/m"}}}))
    with _nowarn():
        gwf, targets = gm.workflow_from_yaml(tmp_path / "smoke/analyses.yml",
                                             root=tmp_path)
    assert gwf.working_dir == str(tmp_path)
    assert (tmp_path / "steps/m/provenance.json").exists()


# A module whose targets follow from a table, and a project step that makes
# the table: what Module.table is for.
TABLE_MODULE = """
import importlib.util
from pathlib import Path

from gwf import AnonymousTarget

HERE = Path(__file__).parent.resolve()
spec = importlib.util.spec_from_file_location("_gm_of_" + HERE.name, {helpers!r})
gm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gm)


def build(gwf, config, *, prefix, output_dir, run_prefix=None):
    m = gm.Module(HERE, gwf, config, {{"type": "object"}}, prefix=prefix,
                  output_dir=output_dir, run_prefix="")

    def target(step, name, inputs, output):
        return gwf.target_from_template(m.target_name(step, name), AnonymousTarget(
            inputs=inputs, outputs={{"out": m.path(output)}}, options={{}}, spec="",
            working_dir=m.workdir))

    if "record" in m.config:
        return {{"table": [target("table", "all", [m.config["record"]], "table.txt")]}}
    targets = {{}}
    for a in m.config["analyses"]:
        rows = m.table(a["table"], read=lambda p: Path(p).read_text().split(),
                       analysis=a["name"])
        for row in rows or []:
            targets.setdefault("row", []).append(
                target("row", f"{{a['name']}}_{{row}}", [a["table"]], f"{{a['name']}}/{{row}}"))
    return targets
"""


@pytest.fixture
def tables(tmp_path):
    """Defines a workflow of such modules; returns ({module: targets}, warnings)."""
    for name in ("maker", "user"):
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{name}_workflow.py").write_text(
            TABLE_MODULE.format(helpers=str(ROOT / "_gwfmodule.py")))
    (tmp_path / "record.txt").write_text("")

    def define(**modules):
        config = {"modules": {"maker": {"path": "maker", "record": "record.txt"}, **modules}}
        (tmp_path / "analyses.yml").write_text(yaml.safe_dump(config, sort_keys=False))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            _, targets = gm.workflow_from_yaml(tmp_path / "analyses.yml")
        return targets, [str(w.message) for w in caught if "waits" in str(w.message)]

    return define


def _write(path, text, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (mtime, mtime))


MADE = "steps/maker/table.txt"
USER = {"path": "user", "analyses": [{"name": "a", "table": MADE}]}


def test_table_is_waited_for_until_it_is_made(tables, tmp_path):
    targets, waits = tables(user=USER)
    assert targets["user"] == {} and "table" in targets["maker"]
    assert len(waits) == 1
    assert "user: analysis a waits" in waits[0]
    assert f"{MADE} does not exist yet: maker_table_all makes it" in waits[0]

    _write(tmp_path / "record.txt", "", 1000)
    _write(tmp_path / MADE, "x y", 1000)
    targets, waits = tables(user=USER)
    assert [t.name for t in targets["user"]["row"]] == ["user_row_a_x", "user_row_a_y"]
    assert not waits


def test_outdated_table_is_waited_for(tables, tmp_path):
    _write(tmp_path / MADE, "x", 1000)
    _write(tmp_path / "record.txt", "", 1001)
    targets, waits = tables(user=USER)
    assert targets["user"] == {} and "out of date" in waits[0]


def test_table_made_from_an_outdated_table_is_waited_for(tables, tmp_path):
    second = {"path": "maker", "record": MADE}
    user = {"path": "user", "analyses": [{"name": "a", "table": "steps/second/table.txt"}]}
    _write(tmp_path / MADE, "x", 1000)
    _write(tmp_path / "steps/second/table.txt", "x", 1002)
    _write(tmp_path / "record.txt", "", 1001)
    assert tables(second=second, user=user)[0]["user"] == {}
    _write(tmp_path / "record.txt", "", 999)
    assert "row" in tables(second=second, user=user)[0]["user"]


def test_table_that_nothing_makes_is_read_or_an_error(tables, tmp_path):
    user = {"path": "user", "analyses": [{"name": "a", "table": "mine.txt"}]}
    # a ValueError: the module raises the ConfigError of its own copy
    with pytest.raises(ValueError, match="user: analysis a: mine.txt does not exist"):
        tables(user=user)
    _write(tmp_path / "mine.txt", "x", 1000)
    targets, waits = tables(user=user)
    assert len(targets["user"]["row"]) == 1 and not waits


def test_references_to_waiting_targets_wait(tables, tmp_path):
    _write(tmp_path / "mine.txt", "x", 1000)
    user = {"path": "user", "analyses": [{"name": "a", "table": MADE},
                                         {"name": "b", "table": "mine.txt"}]}
    _write(tmp_path / "steps/user/b/x", "z", 1000)
    later = {"path": "user", "analyses": [
        {"name": "of_a", "table": "@user:row/a_x:out"},
        {"name": "of_b", "table": "@user:row/b_x:out"}]}
    every = {"path": "maker", "record": "@user:row:out"}  # of a and b: incomplete
    last = {"path": "user", "analyses": [{"name": "c", "table": "@later:row/of_a_z:out"}]}
    targets, waits = tables(user=user, later=later, every=every, last=last)
    assert [t.name for t in targets["later"]["row"]] == ["later_row_of_b_z"]
    assert targets["every"] == {} and targets["last"] == {}
    assert len(waits) == 4 and all("maker_table_all makes it" in w for w in waits)


def test_wrong_reference_is_an_error_when_nothing_waits(tables, tmp_path):
    _write(tmp_path / "mine.txt", "x", 1000)
    user = {"path": "user", "analyses": [{"name": "b", "table": "mine.txt"}]}
    later = {"path": "user", "analyses": [{"name": "c", "table": "@user:row/nope:out"}]}
    with pytest.raises(gm.ConfigError, match="no target user_row_nope"):
        tables(user=user, later=later)


def summary_params(tmp_path, analysis="example"):
    return json.loads((tmp_path / f"steps/mod/notebooks/{analysis}/nb01_summary.json").read_text())


def test_summary_notebook(tmp_path):
    gwf, targets = build(tmp_path)
    assert [t.name for t in targets["notebooks"]] == ["mod_notebooks_example_nb01_summary"]
    inputs = summary_params(tmp_path)["inputs"]
    assert inputs["samples"].endswith("samples.tsv") and inputs["regions"].endswith("regions.tsv")
    assert set(inputs["coverage"]) == {"F1", "F2", "M1", "M2"}
    assert sorted(inputs["genotypes"].values()) == sorted(
        t.outputs["vcf"] for t in targets["concat"])
    assert not build(tmp_path, {**example_section(), "notebooks": False})[1]["notebooks"]


def test_summary_notebook_before_calling(tmp_path):
    section = example_section()
    del section["analyses"][0]["regions"]
    gwf, targets = build(tmp_path, section)
    assert len(targets["notebooks"]) == 1
    inputs = summary_params(tmp_path)["inputs"]
    assert inputs["regions"] == targets["regions"][0].outputs["regions"]
    assert inputs["genotypes"] == {}


# -- notebooks -----------------------------------------------------------

def _notebook(path, *sources, outputs=(), text="Title"):
    path.parent.mkdir(parents=True, exist_ok=True)
    cells = [{"cell_type": "markdown", "id": "t", "metadata": {}, "source": [text]}]
    cells += [{"cell_type": "code", "id": f"c{i}", "metadata": {}, "source": [s],
               "execution_count": None, "outputs": list(outputs)}
              for i, s in enumerate(sources)]
    path.write_text(json.dumps({"cells": cells, "metadata": {}, "nbformat": 4,
                                "nbformat_minor": 5}))


STREAM = {"output_type": "stream", "name": "stdout", "text": ["1"]}


def test_every_standard_notebook_must_be_named(tmp_path):
    module = tmp_path / "module"
    (module / "tools").mkdir(parents=True)
    (module / "tools/run_notebook.py").write_text("")
    for name in ("nb02_b", "nb01_a", "scratch"):
        _notebook(module / f"notebooks/{name}.ipynb", "1")
    gwf = Workflow(working_dir=str(tmp_path))
    with _nowarn():
        m = gm.Module(module, gwf, {"rate": 1}, {"type": "object"}, prefix="x",
                      output_dir="steps/x")
        with pytest.raises(gm.ConfigError, match="nb02_b"):
            m.notebooks({"name": "a"}, {"nb01_a.ipynb": {}})
        first, second = m.notebooks({"name": "a"}, {
            "nb02_b.ipynb": {}, "nb01_a.ipynb": {"t": ["one", "two"], "none": None}})
    assert first.name == "x_notebooks_a_nb01_a"
    assert first.inputs["files"] == ["one", "two"] and first.inputs["earlier"] == []
    assert second.inputs["earlier"] == [first.outputs["notebook"]]
    params = json.loads((tmp_path / "steps/x/notebooks/a/nb01_a.json").read_text())
    assert params["config"] == {"rate": 1, "name": "a"}


def test_notebook_names(tmp_path):
    for name in ("nb10_c", "nb02_b", "example"):
        _notebook(tmp_path / f"{name}.ipynb")
    assert gm.find_notebooks(tmp_path) == ["nb02_b.ipynb", "nb10_c.ipynb"]
    _notebook(tmp_path / "nb3_x.ipynb")
    with pytest.raises(gm.ConfigError, match="nb3_x"):
        gm.find_notebooks(tmp_path)


def test_notebook_hash_is_of_the_code(tmp_path):
    runner = _load(ROOT / "tools/run_notebook.py", "_test_runner")
    a, b = tmp_path / "a.ipynb", tmp_path / "b.ipynb"
    _notebook(a, "x = 'æ'")
    _notebook(b, "x = 'æ'", outputs=[STREAM], text="Other text")
    assert gm.notebook_hash(a) == gm.notebook_hash(b) == runner.code_hash(runner.read(a))
    _notebook(b, "x = 2")
    assert gm.notebook_hash(a) != gm.notebook_hash(b)


def _git(folder, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-C", str(folder), *args], check=True, capture_output=True)


def test_new_outputs_of_a_notebook_are_not_changes(tmp_path):
    nb = tmp_path / "notebooks/nb01_a.ipynb"
    _notebook(nb, "print(1)")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "x")
    _notebook(nb, "print(1)", outputs=[STREAM])
    assert not gm.git_state(tmp_path)["dirty"]
    _git(tmp_path, "add", "-A")
    assert not gm.git_state(tmp_path)["dirty"]
    _notebook(nb, "print(1)", outputs=[STREAM], text="Other text")
    assert gm.git_state(tmp_path)["dirty"]
    _notebook(nb, "print(2)")
    assert gm.git_state(tmp_path)["dirty"]


@pytest.fixture
def project(tmp_path):
    """Defines a project that uses this module and has its own notebooks."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/run_notebook.py").write_text("")

    def define(entries, names=("nb01_a", "nb02_b"), **section):
        for name in names:
            _notebook(tmp_path / f"notebooks/{name}.ipynb", "1")
        config = {"modules": {"mod": {"path": str(ROOT), **example_section(), **section}}}
        if entries is not None:
            config["notebooks"] = entries
        (tmp_path / "analyses.yml").write_text(yaml.safe_dump(config))
        with _nowarn():
            return gm.workflow_from_yaml(tmp_path / "analyses.yml")[0].targets

    return define


def test_project_notebooks_run_in_place_in_order(project, tmp_path):
    entries = {"nb02_b.ipynb": {"inputs": {"s": "@mod:notebooks:notebook"}},
               "nb01_a.ipynb": {"inputs": {}}}
    targets = project(entries)
    first, second = targets["notebooks_nb01_a"], targets["notebooks_nb02_b"]
    assert second.inputs["earlier"] == [first.outputs["done"]]
    standard = gm.find_notebooks(ROOT / "notebooks")
    assert len(second.inputs["files"]) == len(example_section()["analyses"]) * len(standard)
    assert "--in-place" in first.spec and str(tmp_path) not in first.spec
    # the notebook changes when it runs, so gwf must not follow the file
    assert not any(p.endswith("nb01_a.ipynb") for p in
                   first.flattened_inputs() + first.flattened_outputs())
    _notebook(tmp_path / "notebooks/nb01_a.ipynb", "1", outputs=[STREAM])
    assert project(entries, names=())["notebooks_nb01_a"].spec == first.spec
    _notebook(tmp_path / "notebooks/nb01_a.ipynb", "2")
    assert project(entries, names=())["notebooks_nb01_a"].spec != first.spec


def test_a_shared_sample_table_goes_to_all_notebooks(tmp_path):
    def define(**config):
        (tmp_path / "analyses.yml").write_text(yaml.safe_dump(
            {"modules": {"mod": {"path": str(ROOT), **example_section()}}, **config}))
        with _nowarn():
            return gm.workflow_from_yaml(tmp_path / "analyses.yml")[0].targets

    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/run_notebook.py").write_text("")
    _notebook(tmp_path / "notebooks/nb01_a.ipynb", "1")
    entries = {"notebooks": {"nb01_a.ipynb": {}}}
    without = define(**entries)
    targets = define(**entries, sample_table={"path": "samples.tsv", "columns": {"sample": "ID"}})
    changed = {n for n in targets if targets[n].spec != without[n].spec}
    assert changed == {n for n in targets if "notebooks_" in n}  # the analyses do not rerun
    assert all("samples.tsv" in targets[n].inputs["files"] for n in changed)
    params = json.loads((tmp_path / "steps/notebooks/nb01_a.json").read_text())
    assert params["inputs"] == {"sample_table": "samples.tsv"}
    assert params["sample_columns"] == {"sample": "ID"}
    define(**entries, sample_table="samples.tsv")
    params = json.loads((tmp_path / "steps/notebooks/nb01_a.json").read_text())
    assert params["sample_columns"] == {}
    with pytest.raises(gm.ConfigError, match="sample_table"):
        define(**entries, sample_table={"columns": {}})


@pytest.mark.parametrize("entries, message", [
    (None, "nb01_a.ipynb, nb02_b.ipynb"),
    ({"nb01_a.ipynb": {}}, "nb02_b.ipynb read"),
    ({"nb01_a.ipynb": {}, "nb02_b.ipynb": {}, "nb03_c.ipynb": {}}, "nb03_c"),
    ({"nb01_a.ipynb": {"like": "mod/nope/nb01_x"}, "nb02_b.ipynb": {}}, "no such standard"),
])
def test_wrong_project_notebooks_are_errors(project, entries, message):
    with pytest.raises(gm.ConfigError, match=message):
        project(entries)


@pytest.mark.filterwarnings("ignore")
def test_project_notebooks_wait_with_their_inputs(tables, tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/run_notebook.py").write_text("")
    tables(user=USER)  # writes analyses.yml
    for name in ("nb01_a", "nb02_b", "nb03_c"):
        _notebook(tmp_path / f"notebooks/{name}.ipynb", "1")
    config = yaml.safe_load((tmp_path / "analyses.yml").read_text())
    config["notebooks"] = {"nb01_a.ipynb": {}, "nb03_c.ipynb": {},
                           "nb02_b.ipynb": {"inputs": {"rows": "@user:row:out"}}}
    (tmp_path / "analyses.yml").write_text(yaml.safe_dump(config, sort_keys=False))
    with pytest.warns(UserWarning, match="nb02_b .and the later ones. waits"):
        gwf, _ = gm.workflow_from_yaml(tmp_path / "analyses.yml")
    assert [n for n in gwf.targets if n.startswith("notebooks_")] == ["notebooks_nb01_a"]


# -- tools/gwf2dot.py ------------------------------------------------------

def _arrows(text):
    return {tuple(line.strip(" ;").replace('"', "").split(" -> "))
            for line in text.splitlines() if " -> " in line}


def _drawn(needs, modules, **kwargs):
    class Target:
        spec = ""

        def __init__(self, name):
            self.name = name
    modules = {m: {s: [Target(n) for n in names] for s, names in steps.items()}
               for m, steps in modules.items()}
    return _load(ROOT / "tools/gwf2dot.py", "_test_gwf2dot").dot(needs, modules, **kwargs)


def test_graph_of_steps():
    needs = {"a1": set(), "a2": set(), "b1": {"a1"}, "b2": {"a2"}, "c": {"a1", "b1", "b2"},
             "notebooks_nb01_x": {"c"}}
    modules = {"one": {"a": ["a1", "a2"], "b": ["b1", "b2"]}, "two": {"c": ["c"]}}
    text = _drawn(needs, modules)
    assert '"one/a" [label="a (2)"];' in text and '"two/c" [label="c"];' in text
    assert 'subgraph "cluster_one"' in text and 'subgraph "cluster_notebooks"' in text
    # a -> c is left out: a -> b -> c says the same
    assert _arrows(text) == {("one/a", "one/b"), ("one/b", "two/c"),
                             ("two/c", "notebooks/nb01_x")}
    each = _drawn(needs, modules, per_target=True)
    assert ("one/a1", "one/b1") in _arrows(each) and ("one/a1", "two/c") not in _arrows(each)


def test_graph_of_steps_that_take_turns():
    needs = {"in": set(), "x1": {"in"}, "y1": {"x1", "in"}, "x2": {"y1", "in"},
             "y2": {"x2", "in"}, "end": {"y2"}}
    text = _drawn(needs, {"m": {"in": ["in"], "x": ["x1", "x2"], "y": ["y1", "y2"],
                                "end": ["end"]}})
    assert "subgraph" not in text  # one module needs no frame
    assert _arrows(text) == {("m/in", "m/x"), ("m/x", "m/y"), ("m/y", "m/x"), ("m/y", "m/end")}


def test_graph_of_nothing_and_of_a_long_chain():
    assert "no analyses yet" in _drawn({}, {})
    chain = {str(i): {str(i - 1)} if i else set() for i in range(5000)}
    assert _arrows(_drawn(chain, {"m": {"s": list(chain)}})) == set()


def test_graph_figure_is_as_high_as_its_levels():
    draw = _load(ROOT / "tools/gwf2dot.py", "_test_gwf2dot")

    def height(needs):
        page = draw.figure(_drawn(needs, {"m": {n: [n] for n in needs}}))
        assert page.startswith("```{dot}\n") and page.endswith("}\n```\n")
        return float(page.split("fig-height: ")[1].split("\n")[0])
    chain = {"a": set(), "b": {"a"}, "c": {"b"}}
    assert height({}) == height({"a": set()}) == 0.5
    assert height(chain) == height({**chain, "d": {"a"}}) == 2.2
    rounds = {"x1": set(), "y1": {"x1"}, "x2": {"y1"}, "y2": {"x2"}}
    text = _drawn(rounds, {"m": {"x": ["x1", "x2"], "y": ["y1", "y2"]}})
    assert "fig-height: 1.35" in draw.figure(text)  # two levels, although in a circle
