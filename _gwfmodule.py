"""
Shared helpers for munch-group gwf analysis modules.

THIS FILE BELONGS TO THE munch-group-tool TEMPLATE. Do not edit it in a
project: change it in the template, and projects get the change with
`copier update`. Each module loads its own copy under a unique name, so
modules with different versions of this file can share one workflow.

It imports only the standard library, PyYAML and gwf, because it runs in the
Python environment of whichever project defines the workflow: the module
itself when run standalone, the parent project when used as a submodule.

Contents:

- `workflow_from_yaml`: builds a gwf Workflow from an analyses.yml that lists
  modules (the standalone workflow.py and parent projects both use it);
- `Module`: what a module's `build()` uses to validate its configuration,
  name targets and outputs, run commands in its pixi environment, stamp
  specs, read tables that decide which targets there are (`Module.table`)
  and record provenance;
- `validate`: a small JSON Schema subset validator that fills in defaults;
- notebooks run by the workflow: a module's standard ones
  (`Module.notebooks`) and a project's own, run in place (`notebooks` in its
  analyses.yml). tools/run_notebook.py runs them.
"""

import copy
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import warnings
from pathlib import Path

import yaml

HELPER_VERSION = "1.3"

#: Set to 1 to define the workflow although the module or project repository
#: has uncommitted changes. Provenance then records the run as dirty.
ALLOW_DIRTY_VAR = "GWF_ALLOW_DIRTY"


class ConfigError(ValueError):
    """The configuration does not match the module's schema."""


class DirtyRepositoryError(RuntimeError):
    """The module or project has uncommitted changes."""


class Waiting(Exception):
    """A reference to targets that cannot be defined yet (see Module.table)."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def load_yaml(path):
    """Read a YAML file safely (no arbitrary Python objects)."""
    with open(path) as f:
        return yaml.safe_load(f) or {}


_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


def _is_type(value, name):
    if name in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[name])


def validate(instance, schema, path="config"):
    """
    Check `instance` against a JSON Schema and return a copy with defaults
    filled in. Raises ConfigError listing every problem.

    Supports the subset of JSON Schema that configuration files need: type
    (a name or a list of names), properties, required, additionalProperties
    (bool or schema), items, minItems, enum, minimum, maximum, pattern,
    default and description. A `default` is filled in when its key is absent.
    """
    errors = []
    result = _validate(copy.deepcopy(instance), schema, path, errors)
    if errors:
        raise ConfigError("invalid configuration:\n  " + "\n  ".join(errors))
    return result


def _validate(value, schema, path, errors):
    types = schema.get("type")
    if types is not None:
        types = [types] if isinstance(types, str) else list(types)
        if not any(_is_type(value, t) for t in types):
            errors.append(f"{path}: expected {' or '.join(types)}, "
                          f"got {type(value).__name__} {value!r}")
            return value
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} is less than {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} is more than {schema['maximum']}")
    if isinstance(value, str) and "pattern" in schema:
        if not re.search(schema["pattern"], value):
            errors.append(f"{path}: {value!r} does not match {schema['pattern']!r}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required key {key!r}")
        for key, sub in props.items():
            if key not in value and "default" in sub:
                value[key] = copy.deepcopy(sub["default"])
        extra = schema.get("additionalProperties", True)
        for key in list(value):
            if key in props:
                value[key] = _validate(value[key], props[key], f"{path}.{key}", errors)
            elif extra is False:
                errors.append(f"{path}: unknown key {key!r} "
                              f"(allowed: {', '.join(props) or 'none'})")
            elif isinstance(extra, dict):
                value[key] = _validate(value[key], extra, f"{path}.{key}", errors)
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: needs at least {schema['minItems']} item(s)")
        if "items" in schema:
            value = [_validate(v, schema["items"], f"{path}[{i}]", errors)
                     for i, v in enumerate(value)]
    return value


#: Schema for gwf resource options (cores, memory, walltime, account, ...),
#: for use in module schemas: {step: RESOURCES_SCHEMA, ...}.
RESOURCES_SCHEMA = {
    "type": "object",
    "description": "gwf target options: cores, memory, walltime, account, ...",
    "properties": {
        "cores": {"type": "integer", "minimum": 1},
        "memory": {"type": "string", "pattern": r"^\d+[kmgtKMGT]?[bB]?$"},
        "walltime": {"type": "string", "pattern": r"^(\d+-)?\d+:\d\d:\d\d$"},
    },
    "additionalProperties": True,
}


# ---------------------------------------------------------------------------
# Files, hashes and git
# ---------------------------------------------------------------------------

def sha256(path, length=None):
    """Hex sha256 of a file's content (first `length` characters)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:length]


def sha256_text(text, length=None):
    return hashlib.sha256(text.encode()).hexdigest()[:length]


def write_if_changed(path, text):
    """
    Write `text` to `path` unless it already holds exactly that, so the
    file's mtime only changes when its content does. Returns True if written.
    """
    path = Path(path)
    try:
        if path.read_text() == text:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    return True


def _git(directory, *args):
    try:
        out = subprocess.run(["git", "-C", str(directory), *args],
                             capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def _strip_credentials(url):
    return re.sub(r"^(\w+://)[^/@]+@", r"\1", url) if url else url


def _only_outputs_changed(top, status_line):
    """
    Whether a line of `git status --porcelain` is a notebook whose cells have
    the same text as in HEAD: running a notebook in place changes only its
    outputs and metadata, which do not decide any result.
    """
    status, _, path = status_line.strip().partition(" ")
    path = path.strip()
    if status not in ("M", "MM") or not path.endswith(".ipynb"):
        return False
    committed = _git(top, "show", f"HEAD:{path}")
    try:
        return (notebook_cells(json.loads(committed))
                == notebook_cells(json.loads((Path(top) / path).read_text())))
    except (OSError, TypeError, ValueError, KeyError):
        return False


def git_state(directory):
    """
    Commit, tag description, remote and uncommitted changes of the git
    repository at `directory`. `commit` is None outside a repository.
    Untracked files count as changes; ignored files and new outputs of
    committed notebooks do not.
    """
    top = _git(directory, "rev-parse", "--show-toplevel")
    if top is None:
        return {"commit": None, "dirty": True, "changes": ["(not a git repository)"]}
    status = _git(directory, "status", "--porcelain", "--untracked-files=normal", ".")
    # .gwfconf.json holds gwf's runtime settings (backend, worker port), which
    # do not change results, and the smoke run edits it temporarily.
    changes = [line for line in (status or "").splitlines()
               if line.strip() and not line.endswith(".gwfconf.json")
               and not _only_outputs_changed(top, line)]
    describe = _git(directory, "describe", "--tags", "--always")
    return {
        "commit": _git(directory, "rev-parse", "HEAD"),
        "describe": f"{describe}-dirty" if describe and changes else describe,
        "remote": _strip_credentials(_git(directory, "remote", "get-url", "origin")),
        "dirty": bool(changes),
        "changes": changes[:50],
    }


def _check_clean(label, state):
    if not state["dirty"]:
        return
    listing = "\n    ".join(state["changes"][:20])
    message = (f"{label} has uncommitted changes, so results could not be "
               f"reproduced from a commit:\n    {listing}\n"
               f"Commit them, or set {ALLOW_DIRTY_VAR}=1 to go on anyway "
               f"(provenance.json then records the run as dirty).")
    if os.environ.get(ALLOW_DIRTY_VAR, "") not in ("", "0"):
        warnings.warn(f"{label} has {len(state['changes'])} uncommitted "
                      f"change(s); going on because {ALLOW_DIRTY_VAR} is set",
                      stacklevel=3)
    else:
        raise DirtyRepositoryError(message)


# ---------------------------------------------------------------------------
# Notebooks
# ---------------------------------------------------------------------------

#: Notebooks the workflow runs are named nb01_*.ipynb, nb02_*.ipynb, ...
NOTEBOOK_NAME = re.compile(r"^nb\d\d_[A-Za-z0-9_.-]+\.ipynb$")

#: Schema for a module's `notebooks` setting.
NOTEBOOKS_SCHEMA = {
    "type": "boolean", "default": True,
    "description": "run the module's standard notebooks for each analysis",
}


def notebook_cells(notebook, code_only=False):
    """[type, text] of a notebook's cells: what it says, without outputs."""
    cells = []
    for cell in notebook["cells"]:
        source = cell["source"]
        text = source if isinstance(source, str) else "".join(source)
        if not code_only or cell["cell_type"] == "code":
            cells.append([cell["cell_type"], text])
    return cells


def notebook_hash(path):
    """Hash of a notebook's code. tools/run_notebook.py has the same function."""
    cells = notebook_cells(json.loads(Path(path).read_text()), code_only=True)
    return sha256_text(json.dumps(cells), 12)


def find_notebooks(folder):
    """
    The notebooks in `folder` that the workflow runs, in the order they run:
    nb01_*.ipynb, nb02_*.ipynb, ... sorted by name. Others are ignored,
    except names that look like a mistake (nb1_x, nb100_x).
    """
    names = sorted(p.name for p in Path(folder).glob("*.ipynb"))
    wrong = [n for n in names if re.match(r"^nb\d", n) and not NOTEBOOK_NAME.match(n)]
    if wrong:
        raise ConfigError(f"{folder}: notebooks run by the workflow are named "
                          f"nb01_NAME.ipynb, with two digits and only letters, "
                          f"digits and _.- in NAME; not {', '.join(wrong)}")
    return [n for n in names if NOTEBOOK_NAME.match(n)]


def _files(value):
    """All the paths in (nested) notebook inputs, each once."""
    if value is None:
        return []
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        return list(dict.fromkeys(p for v in value for p in _files(v)))
    return [str(value)]


def _add_sample_table(gwf, params):
    """
    `params` of a notebook with the project's `sample_table`, if it has one:
    its path in `inputs`, and in `sample_columns` what it calls its columns.
    """
    table = getattr(gwf, "sample_table", None)  # workflow_from_yaml's
    if not table:
        return params
    if isinstance(table, str):
        table = {"path": table}
    return {**params, "inputs": {**params["inputs"], "sample_table": table["path"]},
            "sample_columns": table.get("columns") or {}}


def _notebook_target(root, *, label, notebook, runner, run, lock, params_file,
                     params, output, earlier, options, in_place):
    """
    A target that runs `notebook` with `runner` (tools/run_notebook.py). All
    paths are relative to `root`. `output` is the notebook with its results
    or, when it is run in place, a marker file: the notebook itself is then
    neither input nor output, as each run changes it. Its code is in the spec
    as a hash instead. `earlier`: outputs of the notebooks before this one.
    """
    from gwf import AnonymousTarget

    text = json.dumps(params, indent=2, default=str) + "\n"
    try:
        write_if_changed(root / params_file, text)
    except OSError as e:
        warnings.warn(f"could not write {params_file}: {e}", stacklevel=2)
    code = notebook_hash(root / notebook)
    lock_hash = sha256(root / lock, 12) if (root / lock).exists() else "none"
    spec = f"""
# {label}: notebook environment pixi.lock sha256 {lock_hash}
# {notebook} code sha256 {code}
# {params_file} sha256 {sha256_text(text, 12)}
# {runner} sha256 {sha256(root / runner, 12)}
set -euo pipefail
{run} python {runner} {"--in-place " if in_place else ""}--code {code} \\
    --params {params_file} --output {output} {notebook}
"""
    return AnonymousTarget(
        inputs={"files": _files(params["inputs"]), "earlier": list(earlier)},
        outputs={"done" if in_place else "notebook": output},
        options=options, spec=spec, working_dir=str(root))


# ---------------------------------------------------------------------------
# Module
# ---------------------------------------------------------------------------

def target_name(*parts):
    """Join parts into a valid gwf target name ([A-Za-z_][A-Za-z0-9._]*)."""
    name = "_".join(re.sub(r"[^A-Za-z0-9._]", "_", str(p)) for p in parts if p != "")
    return name if re.match(r"^[A-Za-z_]", name) else f"_{name}"


def _spec_hashes_enabled(root):
    try:
        with open(Path(root) / ".gwfconf.json") as f:
            value = json.load(f).get("use_spec_hashes", False)
    except (OSError, ValueError):
        return False
    return value is True or str(value).lower() in ("true", "yes", "1")


# The pixi executable is looked up when the job runs, not when the workflow is
# defined, so that the spec text (and gwf's spec hash) is the same for every
# user and machine. In batch jobs pixi may exist only as an interactive shell
# function, hence the fallbacks.
_PIXI = '"${PIXI_EXE:-$(command -v pixi || echo "$HOME/.pixi/bin/pixi")}"'


class Module:
    """
    One use of an analysis module in a workflow. A module's `build()`
    creates it first and then uses it to define targets:

        m = Module(COMPONENT_DIR, gwf, config, SCHEMA,
                   prefix=prefix, output_dir=output_dir, run_prefix=run_prefix)
        m.config            # validated configuration, defaults filled in
        m.workdir           # working_dir for every AnonymousTarget
        m.target_name(...)  # prefix_part_part
        m.path(...)         # output_dir/part/part
        m.script(name)      # scripts/<name> of the module
        m.run               # runs a command line in the module's tool env
        m.stamp(*files)     # spec comment that reruns targets on changes
        m.resources(...)    # merged gwf options for a step
        m.table(path, ...)  # a file that decides which targets there are
        m.notebooks(...)    # targets that run the module's notebooks

    On creation it checks that the module and the project have no
    uncommitted changes, and writes `config.yml` and `provenance.json` to
    the output folder.
    """

    def __init__(self, component_dir, gwf, config, schema, *, prefix,
                 output_dir, run_prefix=None, env="tool"):
        self.dir = Path(component_dir).resolve()
        self.gwf = gwf
        self.root = Path(gwf.working_dir).resolve()
        #: working_dir for AnonymousTarget: gwf's default, ".", would be the
        #: folder gwf was started from rather than the workflow's folder.
        self.workdir = str(self.root)
        self.prefix = target_name(prefix)
        self._run_prefix = run_prefix
        self.output_dir = Path(output_dir).as_posix().rstrip("/")
        self.env = env
        self.config = validate(config or {}, schema, path=prefix)

        names = [a.get("name") for a in self.config.get("analyses", [])]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ConfigError(f"{prefix}: analysis names must be unique: {dupes}")

        self.lock = self.dir / "pixi.lock"
        if not self.lock.exists():
            warnings.warn(f"{self.lock} is missing: run `pixi install --all` "
                          f"in {self.dir} and commit pixi.lock", stacklevel=2)
        self.env_hash = sha256(self.lock, 12) if self.lock.exists() else "none"

        self.git = git_state(self.dir)
        self.project_git = git_state(self.root) if self.root != self.dir else None
        _check_clean(f"Module {self._rel(self.dir)}", self.git)
        if self.project_git:
            _check_clean(f"Project {self.root}", self.project_git)

        if run_prefix is None:
            run_prefix = (f"{_PIXI} run --frozen --manifest-path "
                          f"{self._rel(self.dir / 'pixi.toml')} -e {env}")
            if not (self.dir / ".pixi" / "envs" / env).exists():
                warnings.warn(
                    f"The pixi environment '{env}' of {self._rel(self.dir)} is "
                    f"not installed. Install it before submitting jobs, so they "
                    f"do not all install it at once:\n    python _gwfmodule.py install-envs",
                    stacklevel=2)
        self.run = run_prefix

        if not _spec_hashes_enabled(self.root):
            warnings.warn(
                f"gwf's spec hashes are off in {self.root}, so targets will not "
                f"rerun when their specs change (new parameters, scripts or "
                f"environment). Turn them on and commit .gwfconf.json:\n"
                f"    gwf config set use_spec_hashes true", stacklevel=2)

        self._write_records()

    # -- naming ------------------------------------------------------------

    def _rel(self, path):
        """`path` relative to the workflow root when inside it, else absolute."""
        path = Path(path).resolve()
        try:
            return path.relative_to(self.root).as_posix() or "."
        except ValueError:
            return path.as_posix()

    def target_name(self, *parts):
        """Target name: prefix_part1_part2..."""
        return target_name(self.prefix, *parts)

    def path(self, *parts):
        """Output path under the module's output folder, as a string."""
        return "/".join([self.output_dir, *map(str, parts)])

    def script(self, name):
        """Path of scripts/<name> in the module, as it appears in specs."""
        return self._rel(self.dir / "scripts" / name)

    def file(self, relative):
        """Path of any file of the module, as it appears in specs."""
        return self._rel(self.dir / relative)

    # -- reruns ------------------------------------------------------------

    def stamp(self, *files):
        """
        Comment lines for the top of a spec. With spec hashes on
        (`use_spec_hashes` in .gwfconf.json, which the template sets), gwf
        reruns a target when its spec text changes, so stamping a spec with the hash of the module's
        pixi.lock and the content hashes of the scripts and configuration
        files it reads makes the target rerun when any of them changes.
        Stamp small files only: they are hashed every time the workflow is
        defined. Data files belong in the target's inputs instead.
        """
        lines = [f"# {self.prefix}: tool environment pixi.lock sha256 {self.env_hash}"]
        for f in files:
            p = Path(f)
            p = p if p.is_absolute() else (self.root / p)
            lines.append(f"# {self._rel(p)} sha256 {sha256(p, 12)}")
        return "\n".join(lines)

    def resources(self, step, analysis=None, **defaults):
        """
        gwf options for `step`: `defaults`, overridden by the module-level
        `resources: {step: {...}}` and then by the analysis's own
        `resources: {step: {...}}`.
        """
        merged = dict(defaults)
        merged.update((self.config.get("resources") or {}).get(step) or {})
        if analysis:
            merged.update((analysis.get("resources") or {}).get(step) or {})
        return merged

    # -- tables that decide which targets there are -------------------------

    def table(self, path, read=None, analysis=None):
        """
        Read a file that `build()` needs to know which targets to define (a
        sample table, a list of regions), when a target may make that file.
        Returns `read(path)`, with the absolute path (without `read`, the
        path itself), or None when the file is not ready:

        - it does not exist, but a target defined earlier makes it;
        - it exists, but the target that makes it has to run again, because
          its inputs are newer (gwf's own rule).

        On None, define no targets that depend on the file, normally by
        skipping `analysis`, whose name the warning mentions. They appear the
        next time gwf is run after the file is made. A missing file that no
        target makes is a ConfigError.

        Only for files that decide which targets there are: any other file
        belongs in a target's inputs, and gwf then handles the order.
        """
        path = _absolute(self.root, path)
        what = f"{self.prefix}: analysis {analysis}" if analysis else self.prefix
        maker = _maker(self.gwf, path)
        if maker is None:
            if not path.exists():
                raise ConfigError(f"{what}: {self._rel(path)} does not exist, and "
                                  f"no target defined earlier makes it")
        elif not path.exists() or _outdated(self.gwf, maker):
            state = "is out of date" if path.exists() else "does not exist yet"
            _wait(self.gwf, self.prefix, analysis,
                  f"{self._rel(path)} {state}: {maker.name} makes it", stacklevel=3)
            return None
        return read(str(path)) if read else str(path)

    # -- notebooks ---------------------------------------------------------

    def notebooks(self, analysis, inputs, **options):
        """
        Targets that run the module's standard notebooks, notebooks/nb01_*.ipynb,
        nb02_*.ipynb, ..., for one analysis, in name order: each also depends
        on all the earlier ones. `inputs` says what each of them reads:

            targets["notebooks"] += m.notebooks(analysis, {
                "nb01_summary.ipynb": {"windows": gc.outputs["windows"]},
            })

        with paths, or lists or dicts of paths. Every such notebook in the
        folder must be there. `options` are default gwf options (the step is
        called `notebooks` in `resources`). Returns no targets when the
        module's `notebooks` setting is false.

        A notebook gets its `inputs`, the analysis's `config` and a folder
        for `files` it writes for later ones from a JSON file (see its first
        cell). The results are in <output_dir>/notebooks/<analysis>/. They run
        in the environment of notebooks/pixi.toml, which is apart from the
        module's own, so that a change to it does not rerun the analyses.
        """
        name = analysis["name"]
        folder = self.dir / "notebooks"
        found = find_notebooks(folder)
        if set(found) != set(inputs):
            raise ConfigError(
                f"{self.prefix}: m.notebooks() in build() must name the notebooks "
                f"in {self._rel(folder)}: not named {sorted(set(found) - set(inputs))}, "
                f"not found {sorted(set(inputs) - set(found))}")
        settings = {k: v for k, v in {**self.config, **analysis}.items()
                    if k not in ("analyses", "resources", "notebooks")}
        out = self.path("notebooks", name)
        registry = getattr(self.gwf, "notebooks", None)  # workflow_from_yaml's
        run = self._run_prefix
        if run is None:
            run = (f"{_PIXI} run --frozen --manifest-path "
                   f"{self._rel(folder / 'pixi.toml')}")
        enabled = self.config.get("notebooks", True)
        if enabled and found and self._run_prefix is None \
                and not (folder / ".pixi" / "envs" / "default").exists():
            warnings.warn(f"The notebook environment of {self._rel(self.dir)} is not "
                          f"installed. Install it before submitting jobs:\n"
                          f"    python _gwfmodule.py install-envs", stacklevel=2)
        options = self.resources("notebooks", analysis, **{
            "cores": 1, "memory": "8g", "walltime": "02:00:00", **options})
        targets, earlier = [], []
        for notebook in found:
            stem = notebook.removesuffix(".ipynb")
            params = _add_sample_table(self.gwf, {
                "inputs": inputs[notebook], "config": settings, "files": f"{out}/files"})
            if registry is not None:  # for `like` in the project's notebooks
                registry[f"{self.prefix}/{name}/{stem}"] = params
            if not enabled:
                continue
            template = _notebook_target(
                self.root, label=self.prefix,
                notebook=self._rel(folder / notebook),
                runner=self.file("tools/run_notebook.py"), run=run,
                lock=self._rel(folder / "pixi.lock"),
                params_file=f"{out}/{stem}.json", params=params,
                output=f"{out}/{notebook}", earlier=earlier,
                options=options, in_place=False)
            targets.append(self.gwf.target_from_template(
                self.target_name("notebooks", name, stem), template))
            earlier.append(f"{out}/{notebook}")
        return targets

    # -- records -----------------------------------------------------------

    def _write_records(self):
        out = self.root / self.output_dir
        config_text = yaml.safe_dump(self.config, sort_keys=False)
        try:
            from importlib.metadata import version
            gwf_version = version("gwf")
        except Exception:
            gwf_version = None
        record = {
            "module": self.prefix,
            "module_dir": self._rel(self.dir),
            "module_git": self.git,
            "project_git": self.project_git,
            "pixi_lock_sha256": sha256(self.lock) if self.lock.exists() else None,
            "tool_environment": self.env,
            "config_sha256": sha256_text(config_text),
            "gwf_version": gwf_version,
            "helper_version": HELPER_VERSION,
        }
        try:
            write_if_changed(out / "config.yml", config_text)
            text = json.dumps(record, indent=2) + "\n"
            if write_if_changed(out / "provenance.json", text):
                with open(out / "provenance-history.jsonl", "a") as f:
                    stamped = {"recorded": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **record}
                    f.write(json.dumps(stamped) + "\n")
        except OSError as e:
            warnings.warn(f"could not write provenance records to {out}: {e}",
                          stacklevel=3)


# ---------------------------------------------------------------------------
# Targets that wait for a table
# ---------------------------------------------------------------------------

def _absolute(root, path):
    return Path(os.path.abspath(Path(root) / path))


def _maker(gwf, path):
    """The target defined so far that has the file among its outputs, or None."""
    for target in gwf.targets.values():
        if str(path) in map(os.path.abspath, target.flattened_outputs()):
            return target
    return None


def _outdated(gwf, target, seen=()):
    """
    Whether the target has to run (again) going by its files, as gwf decides
    it: an output is missing, or an input is newer than an output, or this
    holds for a target that makes an input. A changed spec does not count.
    """
    if target.name in seen:
        return False  # a cycle, which gwf reports
    try:
        made = min(os.stat(p).st_mtime for p in target.flattened_outputs())
        for p in target.flattened_inputs():
            maker = _maker(gwf, os.path.abspath(p))
            if maker and _outdated(gwf, maker, (*seen, target.name)):
                return True
            if os.stat(p).st_mtime > made:
                return True
    except FileNotFoundError:
        return True
    return False


def _wait(gwf, prefix, analysis, reason, stacklevel=2):
    """
    Warn that an analysis (None: the whole module) has no targets yet, and
    note it on the workflow, so that references to it wait too.
    """
    waiting = getattr(gwf, "waiting", None)  # only on workflow_from_yaml's own
    if waiting is not None:
        waiting.setdefault(prefix, {})[analysis] = reason
    what = f"{prefix}: analysis {analysis}" if analysis else prefix
    warnings.warn(f"{what} waits, so it has no targets yet: {reason}. When that "
                  f"is done, run gwf again.", stacklevel=stacklevel + 1)


# ---------------------------------------------------------------------------
# Building a workflow from analyses.yml
# ---------------------------------------------------------------------------

PROJECT_SCHEMA = {
    "type": "object",
    "required": ["modules"],
    "properties": {
        "account": {"type": ["string", "null"],
                    "description": "Slurm account for every target"},
        "defaults": {"type": "object",
                     "description": "default gwf options for every target"},
        "sample_table": {
            "type": ["string", "object", "null"],
            "required": ["path"], "additionalProperties": False,
            "description": "the project's own table of samples, given to all notebooks: "
                           "a tab-separated file with a header and a row per sample, or "
                           "its path and columns",
            "properties": {
                "path": {"type": "string", "description": "the file"},
                "columns": {"type": "object", "default": {},
                            "additionalProperties": {"type": "string"},
                            "description": "what the file calls the columns sample, "
                                           "population and sex, when not that"},
            },
        },
        "modules": {
            "type": "object",
            "description": "one section per module use; the key prefixes its target names",
            "additionalProperties": {
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string",
                             "description": "folder of the module (submodule)"},
                    "output_dir": {"type": "string",
                                   "description": "default steps/<key>"},
                    "run_prefix": {"type": "string",
                                   "description": "replaces the pixi run prefix"},
                },
            },
        },
        "notebooks": {
            "type": ["object", "null"],
            "description": "what the project's own notebooks/nb01_*.ipynb, ... read; "
                           "one entry per notebook",
            "additionalProperties": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "like": {"type": "string", "pattern": r"^[^/]+/[^/]+/[^/]+$",
                             "description": "module/analysis/notebook: the inputs and "
                                            "configuration of that standard notebook"},
                    "inputs": {"type": "object",
                               "description": "name: path, @ reference or a list of "
                                              "them; added to those of `like`"},
                    "settings": {"type": "object",
                                 "description": "values for the notebook, added to its "
                                                "`config`"},
                    "files": {"type": "string",
                              "description": "folder for files it writes for later "
                                             "notebooks; default steps/notebooks/files, "
                                             "or with `like` one per module and analysis"},
                    "resources": RESOURCES_SCHEMA,
                },
            },
        },
    },
    "additionalProperties": False,
}


def load_module(path):
    """
    Import the module's `<name>_workflow.py` (exactly one in `path`) under a
    name unique to its folder, without touching sys.path.
    """
    path = Path(path).resolve()
    entries = sorted(p for p in path.glob("*_workflow.py"))
    if len(entries) != 1:
        raise ConfigError(f"{path} must hold exactly one *_workflow.py, found "
                          f"{[p.name for p in entries]}")
    unique = f"_gwfmodule_entry_{sha256_text(str(entries[0]), 12)}"
    if unique not in sys.modules:
        spec = importlib.util.spec_from_file_location(unique, entries[0])
        module = importlib.util.module_from_spec(spec)
        sys.modules[unique] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[unique]
            raise
    return sys.modules[unique]


def _outputs(target, key=None):
    outputs = target.outputs
    if isinstance(outputs, dict):
        if key is not None:
            if key not in outputs:
                raise ConfigError(f"target {target.name} has no output {key!r} "
                                  f"(has {', '.join(outputs)})")
            outputs = [outputs[key]]
        else:
            outputs = list(outputs.values())
    elif key is not None:
        raise ConfigError(f"target {target.name} has unnamed outputs; "
                          f"cannot select {key!r}")
    flat = []
    for o in outputs:
        flat.extend(o if isinstance(o, list) else [o])
    return flat


_REF = re.compile(r"^@(?P<module>[^:/@]+):(?P<step>[^:/]+)"
                  r"(?:/(?P<analysis>[^:]+))?(?::(?P<output>.+))?$")


def resolve_refs(value, built, waiting=None):
    """
    Replace references to other modules' outputs in a configuration value:

        @module:step                  all outputs of the step's targets (list)
        @module:step:output           that named output of each target (list)
        @module:step/analysis:output  one analysis's named output (string)

    `built` maps module keys to (Module prefix, targets dict). Strings that
    start with @@ stand for a literal string starting with @. `waiting` maps
    prefixes to analyses without targets yet ({name: reason}): a reference
    to a target missing there, or to all of a step's, raises Waiting.
    """
    if isinstance(value, dict):
        return {k: resolve_refs(v, built, waiting) for k, v in value.items()}
    if isinstance(value, list):
        out = []
        for v in value:
            r = resolve_refs(v, built, waiting)
            out.extend(r if isinstance(v, str) and isinstance(r, list) else [r])
        return out
    if not isinstance(value, str) or not value.startswith("@"):
        return value
    if value.startswith("@@"):
        return value[1:]
    m = _REF.match(value)
    if not m:
        raise ConfigError(f"malformed reference {value!r}")
    if m["module"] not in built:
        raise ConfigError(f"{value!r}: no module {m['module']!r} defined before "
                          f"this one (modules are built in file order)")
    prefix, targets = built[m["module"]]
    held = (waiting or {}).get(prefix)
    if held and (m["analysis"] is None or
                 target_name(prefix, m["step"], m["analysis"])
                 not in [t.name for t in targets.get(m["step"], [])]):
        raise Waiting(f"{value} waits: {'; '.join(dict.fromkeys(held.values()))}")
    if m["step"] not in targets:
        raise ConfigError(f"{value!r}: module {m['module']!r} has no step "
                          f"{m['step']!r} (has {', '.join(targets)})")
    selected = targets[m["step"]]
    if m["analysis"] is not None:
        name = target_name(prefix, m["step"], m["analysis"])
        selected = [t for t in selected if t.name == name]
        if not selected:
            raise ConfigError(f"{value!r}: no target {name}")
    paths = [p for t in selected for p in _outputs(t, m["output"])]
    if m["analysis"] is not None and m["output"] is not None and len(paths) == 1:
        return paths[0]
    return paths


def _resolve_section(gwf, prefix, section, built):
    """
    The module's section with its references resolved, without the analyses
    that refer to targets that wait; None when nothing is left to build.
    """
    waiting = getattr(gwf, "waiting", None)
    analyses = section.get("analyses")
    split = (isinstance(analyses, list) and bool(analyses)
             and all(isinstance(a, dict) for a in analyses))
    rest = {k: v for k, v in section.items() if not (split and k == "analyses")}
    try:
        resolved = resolve_refs(rest, built, waiting)
    except Waiting as e:
        _wait(gwf, prefix, None, str(e))
        return None
    if split:
        kept = []
        for analysis in analyses:
            try:
                kept.append(resolve_refs(analysis, built, waiting))
            except Waiting as e:
                _wait(gwf, prefix, analysis.get("name"), str(e))
        if not kept:
            return None
        # in the section's own order, which config.yml records
        resolved = {k: kept if k == "analyses" else resolved[k] for k in section}
    return resolved


def _like(gwf, ref):
    """What the standard notebook module/analysis/notebook reads."""
    module, analysis, stem = ref.split("/")
    prefix = target_name(module)
    key = f"{prefix}/{analysis}/{stem.removesuffix('.ipynb')}"
    known = getattr(gwf, "notebooks", {})
    if key in known:
        return known[key], f"{prefix}_{analysis}"
    waiting = (getattr(gwf, "waiting", None) or {}).get(prefix, {})
    for name in (analysis, None):
        if name in waiting:
            raise Waiting(f"{ref} waits: {waiting[name]}")
    raise ConfigError(f"like: {ref}: there is no such standard notebook "
                      f"(there are: {', '.join(known) or 'none'})")


def project_notebooks(gwf, entries, root, built):
    """
    Targets that run the project's notebooks/nb01_*.ipynb, nb02_*.ipynb, ...
    in place, in name order: each depends on its inputs and on all the
    earlier ones. `entries` is the `notebooks` section of analyses.yml.
    """
    folder = root / "notebooks"
    if (folder / "pixi.toml").exists():
        # a module's standard notebooks, which its build() runs
        if entries:
            raise ConfigError("notebooks: this folder is a module, whose build() "
                              "says what its notebooks read (m.notebooks)")
        return []
    found = find_notebooks(folder)
    entries = entries or {}
    unknown = sorted(set(entries) - set(found))
    if unknown:
        raise ConfigError(f"notebooks: not in notebooks/, or not named "
                          f"nb01_NAME.ipynb: {', '.join(unknown)}")
    missing = [n for n in found if n not in entries]
    if missing:
        raise ConfigError(
            f"notebooks: say in analyses.yml what {', '.join(missing)} read(s), so "
            f"that it runs after that is made, for example\n"
            f"    notebooks:\n"
            f"      {missing[0]}: {{inputs: {{}}}}   # only needs the earlier notebooks")
    if not found:
        return []
    _check_clean(f"Project {root}", git_state(root))

    targets, earlier = [], []
    for notebook in found:
        entry, stem = entries[notebook], notebook.removesuffix(".ipynb")
        inputs, settings, files = {}, {}, "steps/notebooks/files"
        try:
            if "like" in entry:
                like, label = _like(gwf, entry["like"])
                inputs.update(like["inputs"])
                settings.update(like["config"])
                files = f"steps/notebooks/{label}"
            inputs.update(resolve_refs(entry.get("inputs", {}), built,
                                       getattr(gwf, "waiting", None)))
        except Waiting as e:
            _wait(gwf, "notebooks", f"{stem} (and the later ones)", str(e))
            break
        settings.update(entry.get("settings", {}))
        done = f"steps/notebooks/{stem}.done"
        template = _notebook_target(
            root, label="notebooks", notebook=f"notebooks/{notebook}",
            runner="tools/run_notebook.py",
            run=f"{_PIXI} run --frozen --manifest-path pixi.toml",
            lock="pixi.lock", params_file=f"steps/notebooks/{stem}.json",
            params=_add_sample_table(gwf, {"inputs": inputs, "config": settings,
                                           "files": entry.get("files", files)}),
            output=done, earlier=earlier, in_place=True,
            options={"cores": 1, "memory": "8g", "walltime": "02:00:00",
                     **entry.get("resources", {})})
        targets.append(gwf.target_from_template(target_name("notebooks", stem), template))
        earlier.append(done)
    return targets


def _warn_old_helpers(key, folder):
    """Modules with helpers before 1.3 refuse a project with new notebook outputs."""
    try:
        text = (folder / "_gwfmodule.py").read_text()
        version = re.search(r'^HELPER_VERSION = "(\d+)\.(\d+)"', text, re.M)
    except OSError:
        return
    if version and (int(version[1]), int(version[2])) < (1, 3):
        warnings.warn(f"module {key} is made with an older munch-group-tool: it refuses "
                      f"to run while notebooks have new, uncommitted outputs. Commit "
                      f"them after each run, or update the module.", stacklevel=3)


def workflow_from_yaml(config_path, gwf=None, root=None):
    """
    Build a gwf Workflow from an analyses.yml:

        account: my-slurm-account        # optional
        defaults: {walltime: '1:00:00'}  # optional gwf options for all targets
        sample_table: data/samples.tsv   # optional, given to all notebooks
        modules:
          itrails:                       # key: target-name prefix
            path: modules/itrails        # the module's folder
            output_dir: steps/itrails    # optional, default steps/<key>
            analyses: [...]              # the module's own configuration
          other:
            path: modules/other
            analyses:
              - name: x
                input: "@itrails:optimize/primates:best_model"
        notebooks:                       # the project's own, run in place
          nb01_sizes.ipynb: {like: itrails/primates/nb01_sizes}
          nb02_compare.ipynb:
            inputs: {model: "@itrails:optimize/primates:best_model"}

    Paths are relative to `root`, the workflow's working directory, which
    defaults to the folder holding the file. Returns (gwf, {key: targets}).
    """
    from gwf import Workflow

    class ModulesWorkflow(Workflow):
        """
        A Workflow that can carry `waiting`: {prefix: {analysis: reason}}, and
        `notebooks`: {prefix/analysis/notebook: what it reads}, and
        `sample_table`, as in analyses.yml.
        """

    config_path = Path(config_path).resolve()
    root = Path(root).resolve() if root is not None else config_path.parent
    config = validate(load_yaml(config_path), PROJECT_SCHEMA, path=config_path.name)
    defaults = dict(config.get("defaults") or {})
    if config.get("account"):
        defaults["account"] = config["account"]
    if gwf is None:
        gwf = ModulesWorkflow(working_dir=str(root), defaults=defaults)
        gwf.waiting = {}
        gwf.notebooks = {}
        gwf.sample_table = config.get("sample_table")

    built, results = {}, {}
    for key, section in config["modules"].items():
        section = _resolve_section(gwf, target_name(key), section, built)
        if section is None:  # all of it waits for a table
            built[key] = (target_name(key), {})
            results[key] = {}
            continue
        folder = root / section.pop("path")
        if config.get("notebooks"):
            _warn_old_helpers(key, folder)
        module = load_module(folder)
        output_dir = section.pop("output_dir", f"steps/{key}")
        run_prefix = section.pop("run_prefix", None)
        targets = module.build(gwf, section, prefix=key, output_dir=output_dir,
                               run_prefix=run_prefix)
        built[key] = (target_name(key), targets)
        results[key] = targets
    project_notebooks(gwf, config.get("notebooks"), root, built)
    return gwf, results


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def install_envs(config_path="analyses.yml", root=None):
    """
    Install, exactly as pixi.lock records them, the tool environments (and
    those of the notebooks) of the modules listed in an analyses.yml. Do this before submitting jobs, so
    they do not all install the environments at once. Module paths are
    relative to `root`, by default the folder holding the file.
    """
    config_path = Path(config_path).resolve()
    root = Path(root).resolve() if root is not None else config_path.parent
    config = validate(load_yaml(config_path), PROJECT_SCHEMA, path=config_path.name)
    pixi = os.environ.get("PIXI_EXE") or "pixi"
    done = set()
    for section in config["modules"].values():
        manifest = (root / section["path"] / "pixi.toml").resolve()
        if manifest in done:
            continue
        done.add(manifest)
        print(f"installing the tool environment of {manifest.parent}", flush=True)
        subprocess.run([pixi, "install", "--frozen", "-e", "tool",
                        "--manifest-path", str(manifest)], check=True)
        notebooks = manifest.parent / "notebooks" / "pixi.toml"
        if notebooks.exists():
            print(f"installing the notebook environment of {manifest.parent}", flush=True)
            subprocess.run([pixi, "install", "--locked",
                            "--manifest-path", str(notebooks)], check=True)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="munch-group gwf module helpers")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("install-envs", help=install_envs.__doc__.strip().split("\n")[0])
    p.add_argument("config", nargs="?", default="analyses.yml")
    p.add_argument("--root", default=None,
                   help="folder module paths are relative to (default: the config's)")
    args = parser.parse_args()
    if args.command == "install-envs":
        install_envs(args.config, args.root)
