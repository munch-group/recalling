"""
Run a notebook for the gwf workflow (see "Notebooks" in _gwfmodule.py, which
writes the command). Belongs to the munch-group templates: do not edit it in
a project.

usage: python tools/run_notebook.py [--in-place] --code HASH --params FILE
           --output FILE NOTEBOOK

Runs in the folder it is started from, with the path of the params file in
the environment variable NOTEBOOK_PARAMS, which the notebook's first cell
reads. The saved notebook is NOTEBOOK with new outputs:

- without --in-place it is written to OUTPUT, and NOTEBOOK is not changed;
- with --in-place it replaces NOTEBOOK, and OUTPUT is an empty marker file.

HASH is that of the notebook's code when the workflow was defined. The run
fails, and leaves NOTEBOOK alone, when the code is or becomes another one, so
nobody's edits are lost and results are those of the code gwf knows. Text
cells may be edited meanwhile. When a cell fails, the notebook up to there is
saved as OUTPUT's name with .failed.ipynb.
"""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

#: As in tools/run-notebooks.sh: git-commit.sh refuses larger files.
MAX_BYTES = 50_000_000


def code_hash(notebook):
    """Hash of a notebook's code: notebook_hash() in _gwfmodule.py."""
    cells = [[c["cell_type"], c["source"] if isinstance(c["source"], str)
              else "".join(c["source"])]
             for c in notebook["cells"] if c["cell_type"] == "code"]
    return hashlib.sha256(json.dumps(cells).encode()).hexdigest()[:12]


def read(path):
    return json.loads(Path(path).read_text())


def write(path, text):
    """Write a file in one step, keeping the permissions of an existing one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    if path.exists():
        tmp.chmod(path.stat().st_mode & 0o777)
    os.replace(tmp, path)


def dump(notebook):
    return json.dumps(notebook, indent=1, ensure_ascii=False) + "\n"


def with_outputs(notebook, executed):
    """`notebook` with the outputs of the same code in `executed`."""
    done = iter([c for c in executed["cells"] if c["cell_type"] == "code"])
    for cell in notebook["cells"]:
        if cell["cell_type"] == "code":
            result = next(done)
            cell["outputs"] = result["outputs"]
            cell["execution_count"] = result["execution_count"]
    return notebook


def execute(path):
    """Run a notebook; returns (it with its outputs, the error or None)."""
    import nbformat
    from nbclient import NotebookClient
    from nbclient.exceptions import CellExecutionError, DeadKernelError

    notebook = nbformat.read(path, as_version=4)
    spec = notebook.metadata.get("kernelspec", {})
    # The Python of the environment this runs in, whatever the editor called
    # the kernel; for other languages, the kernel the notebook names.
    python = spec.get("language", "python").lower() == "python"
    client = NotebookClient(notebook, timeout=None, record_timing=False,
                            kernel_name="python3" if python else spec["name"],
                            resources={"metadata": {"path": os.getcwd()}})
    error = None
    try:
        client.execute()
    except (CellExecutionError, DeadKernelError) as e:
        error = e
    return json.loads(nbformat.writes(notebook)), error


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().split("\n")[0])
    parser.add_argument("notebook")
    parser.add_argument("--in-place", action="store_true")
    parser.add_argument("--code", required=True)
    parser.add_argument("--params", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    def check_code():
        notebook = read(args.notebook)
        if code_hash(notebook) != args.code:
            sys.exit(f"{args.notebook}: the code has changed since gwf started this run, "
                     f"so its results are not saved. Commit your changes and run gwf again.")
        return notebook

    os.environ["NOTEBOOK_PARAMS"] = os.path.abspath(args.params)
    os.environ.setdefault("JUPYTER_PREFER_ENV_PATH", "1")
    os.environ.setdefault("PYDEVD_DISABLE_FILE_VALIDATION", "1")
    Path(read(args.params)["files"]).mkdir(parents=True, exist_ok=True)

    check_code()
    executed, error = execute(args.notebook)
    failed = Path(args.output).with_suffix(".failed.ipynb")
    if error is not None:
        write(failed, dump(executed))
        sys.exit(f"{error}\n{args.notebook} failed; the run up to there: {failed}")

    text = dump(with_outputs(check_code(), executed))
    if len(text.encode()) > MAX_BYTES and args.in_place:
        print(f"{args.notebook} would be over 50 MB: saved without outputs "
              f"(make smaller figures or tables)")
        for cell in executed["cells"]:
            if cell["cell_type"] == "code":
                cell["outputs"] = []
        text = dump(with_outputs(check_code(), executed))
    if args.in_place:
        write(args.notebook, text)
        write(args.output, "")
    else:
        write(args.output, text)
    failed.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
