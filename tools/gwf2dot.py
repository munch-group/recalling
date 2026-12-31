#!/usr/bin/env python
"""
Draw the workflow as a Graphviz graph, in the dot language. Shared by the
munch-group templates (tool, project): keep the copies the same.

usage: python tools/gwf2dot.py [--targets] [--output FILE]
       (or: pixi run graph)

  --targets      one box per target, not one per step of a module
  --output FILE  write to FILE, not to the terminal; as a figure for a Quarto
                 page when FILE ends in .qmd

The graph is what analyses.yml defines now, as `gwf status` sees it (with
GWF_ANALYSES, another configuration file). A box is a step of a module, with
its number of targets when there are several, and an arrow goes from a step to
one that needs it. With several modules, each has a frame. An arrow is left
out when a longer way through the graph says the same. Steps that take turns,
as when an analysis runs in rounds, have arrows both ways round.

Analyses that wait for a table made by the workflow have no targets yet, so
they are not in the graph (a warning says which).

`pixi run graph` writes _workflow.qmd, which the front page of the site includes
and Quarto draws. For a figure elsewhere, use graphviz:
`python tools/gwf2dot.py | dot -Tpdf -o workflow.pdf`.
"""

import argparse
import importlib.util
import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_workflow(path):
    """The module workflow.py: its `gwf`, and `targets` {module: {step: [target]}}."""
    spec = importlib.util.spec_from_file_location("_gwf2dot_workflow", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def dependencies(workflow):
    """{target name: set of the names of the targets it needs}, for a gwf Workflow."""
    from gwf.core import CachedFilesystem, Graph

    graph = Graph.from_targets(workflow.targets, CachedFilesystem())
    return {name: {d.name for d in graph.dependencies.get(target, ())}
            for name, target in graph.targets.items()}


def _names(targets):
    """The names of the targets in what a build() returned for a step."""
    if hasattr(targets, "spec"):
        yield targets.name
    elif targets is not None:
        for item in targets.values() if isinstance(targets, dict) else targets:
            yield from _names(item)


def steps_of(modules, names):
    """
    {target name: (module, step)}. Targets that no module returned, such as the
    project's own notebooks, are steps by themselves; those are in "notebooks".
    """
    known = {name: (module, step) for module, steps in modules.items()
             for step, targets in steps.items() for name in _names(targets)}
    own = "notebooks_"
    return {n: known.get(n) or (("notebooks", n.removeprefix(own)) if n.startswith(own)
                                else ("", n)) for n in names}


def _direct(needs):
    """`needs` without the targets that another one needed already needs."""
    order, state = [], {}
    for start in needs:  # depth first, without recursion: chains can be long
        stack = [start]
        while stack:
            node = stack[-1]
            if node not in state:
                state[node] = "open"
                stack += [d for d in needs[node] if d not in state]
            else:
                stack.pop()
                if state[node] == "open":
                    state[node] = "done"
                    order.append(node)
    bit = {node: 1 << i for i, node in enumerate(order)}
    above, direct = {}, {}  # above: all that a node needs, as bits
    for node in order:
        indirect = 0
        for d in needs[node]:
            indirect |= above[d]
        direct[node] = {d for d in needs[node] if not bit[d] & indirect}
        above[node] = indirect
        for d in needs[node]:
            above[node] |= bit[d]
    return direct


def _reaches(arrows, start, end, without=None):
    """Whether arrows {from: {to}} lead from start to end, not using `without`."""
    todo, seen = [start], set()
    while todo:
        node = todo.pop()
        for to in arrows.get(node, ()):
            if (node, to) == without or to in seen:
                continue
            if to == end:
                return True
            seen.add(to)
            todo.append(to)
    return False


def step_arrows(needs, step):
    """The arrows (from, to) between steps, given `needs` and `step` of each target."""
    arrows = {}
    for name, direct in _direct(needs).items():
        for d in direct:
            if step[d] != step[name]:
                arrows.setdefault(step[d], set()).add(step[name])
    for a, b in sorted((start, end) for start in arrows for end in arrows[start]):
        # Steps that take turns are in a circle, where every arrow counts.
        if not _reaches(arrows, b, a) and _reaches(arrows, a, b, without=(a, b)):
            arrows[a].discard(b)
    return sorted((a, b) for a in arrows for b in arrows[a])


def dot(needs, modules, per_target=False):
    """The graph in the dot language, from dependencies() and workflow.py's `targets`."""
    step = steps_of(modules, needs)
    if per_target:
        node = {name: (step[name][0], name) for name in needs}
        arrows = sorted((node[d], node[name]) for name, direct in _direct(needs).items()
                        for d in direct)
    else:
        node = step
        arrows = step_arrows(needs, step)
    count = Counter(node[name] for name in needs)

    def quote(text):
        return json.dumps(text, ensure_ascii=False)

    def box(n):
        label = n[1] + (f" ({count[n]})" if count[n] > 1 else "")
        return f"{quote('/'.join(n))} [label={quote(label)}];"

    groups = {}  # in the order of the workflow's definition
    for name in needs:
        group = groups.setdefault(node[name][0], [])
        if node[name] not in group:
            group.append(node[name])
    lines = ["digraph workflow {",
             "  // Made by tools/gwf2dot.py (pixi run graph): do not edit.",
             '  graph [rankdir=TB, fontname="Helvetica", fontsize=12, color="#adb5bd"];',
             '  node [shape=box, style="rounded,filled", fillcolor="#f1f3f5", '
             'color="#868e96", fontname="Helvetica", fontsize=11, height=0.35];',
             '  edge [color="#495057", arrowsize=0.7];']
    if not groups:
        lines.append('  "no analyses yet";')
    for module, nodes in groups.items():
        if len(groups) > 1 and module:
            lines.append(f"  subgraph {quote('cluster_' + module)} {{")
            lines.append(f'    label={quote(module)}; style="rounded";')
            lines += [f"    {box(n)}" for n in nodes] + ["  }"]
        else:
            lines += [f"  {box(n)}" for n in nodes]
    lines += [f"  {quote('/'.join(a))} -> {quote('/'.join(b))};" for a, b in arrows]
    return "\n".join([*lines, "}"]) + "\n"


def figure(text):
    """
    A graph made by dot() as a figure in a Quarto page. Quarto fits a graph to
    the figure's size, so the height is that of the graph's levels: else small
    graphs come out huge, and large ones tiny.
    """
    arrows, frames = {}, text.count("  subgraph ")
    for line in text.splitlines():
        if " -> " in line:
            start, end = line.strip(" ;").split(" -> ")
            arrows.setdefault(start, []).append(end)
    level, back = {}, set()
    todo = [(node, iter(arrows[node])) for node in reversed(arrows)]
    path = set()
    # the arrows that close a circle do not add levels
    while todo:
        node, rest = todo[-1]
        if node in level:
            todo.pop()
            continue
        path.add(node)
        for end in rest:
            if end in path:
                back.add((node, end))
            elif end not in level:
                todo.append((end, iter(arrows.get(end, ()))))
                break
        else:
            level[node] = 1 + max((level[e] for e in arrows.get(node, ())
                                   if (node, e) not in back), default=0)
            path.discard(node)
            todo.pop()
    levels = max(level.values(), default=1)
    # inches: boxes, the space between them, margins and frames with their labels
    height = 0.35 * levels + 0.5 * (levels - 1) + 0.15 + 0.5 * frames
    return (f"```{{dot}}\n//| fig-width: 6.5\n//| fig-height: {height:.2f}\n{text}```\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Draw the workflow as a graph (dot).")
    parser.add_argument("--targets", action="store_true",
                        help="one box per target, not one per step")
    parser.add_argument("--output", type=Path, help="file to write (default: the terminal)")
    args = parser.parse_args(argv)
    # Drawing runs nothing, so uncommitted changes do not matter.
    os.environ.setdefault("GWF_ALLOW_DIRTY", "1")
    workflow = load_workflow(ROOT / "workflow.py")
    text = dot(dependencies(workflow.gwf), workflow.targets, per_target=args.targets)
    if args.output:
        args.output.write_text(figure(text) if args.output.suffix == ".qmd" else text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
