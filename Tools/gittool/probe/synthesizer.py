"""Autonomous Probe Synthesizer for Untested Functions.

Solves the 'Zero-Test Impasse': when a developer or AI edits a function
that has NO unit tests in the repository, this engine inspects the AST
definition and synthesizes a deterministic runtime probe in ``scratch/gt_probes/``.
Executing the synthesized probe generates baseline input/output records
in ``harvest.jsonl``, allowing the Quantitative Anti-Regression Vault
to protect previously untested code without requiring manual test authoring.
"""
from __future__ import annotations

import ast
import inspect
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gittool.analysis.project import ProjectModel


@dataclass
class SynthesizedProbe:
    target_module: str
    target_qualname: str
    probe_path: str
    input_vectors_count: int
    probe_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_module": self.target_module,
            "target_qualname": self.target_qualname,
            "probe_path": self.probe_path,
            "input_vectors_count": self.input_vectors_count,
        }


def _type_name_from_annotation(node: ast.AST | None) -> str:
    if node is None:
        return "any"
    if isinstance(node, ast.Name):
        return node.id.lower()
    if isinstance(node, ast.Attribute):
        return node.attr.lower()
    if isinstance(node, ast.Subscript):
        if isinstance(node.value, (ast.Name, ast.Attribute)):
            base = node.value.id if isinstance(node.value, ast.Name) else node.value.attr
            return base.lower()
    return "any"


def generate_boundary_values(param_name: str, type_str: str) -> list[Any]:
    """Generate realistic boundary values for a given parameter."""
    p_lower = param_name.lower()

    if "ticker" in p_lower or "symbol" in p_lower:
        return ["NIFTY26OCT23650CE", "NIFTY26OCT23650PE", "TEST_SYMBOL_A"]
    if "price" in p_lower or "ltp" in p_lower:
        return [100.0, 2500.50, 0.0]
    if "depth" in p_lower or "orderbook" in p_lower:
        return [
            {},
            {"buy": [{"price": 100.0, "quantity": 100, "orders": 5}], "sell": [{"price": 100.05, "quantity": 50, "orders": 2}]},
            {"buy": [], "sell": []},
            {"buy": [{"price": 100.0, "quantity": 60000, "orders": 1}], "sell": []},  # spoofing shape
        ]
    if "quantity" in p_lower or "qty" in p_lower or "lot" in p_lower:
        return [1, 25, 50, 100]
    if "pnl" in p_lower or "amount" in p_lower:
        return [0.0, 500.0, -1500.0]
    if "direction" in p_lower:
        return ["BUY", "SELL"]

    # Type-based defaults
    if type_str in ("int", "integer"):
        return [0, 1, 10, -5]
    if type_str in ("float",):
        return [0.0, 1.0, 25.5, -10.0]
    if type_str in ("str", "string"):
        return ["test", "default", ""]
    if type_str in ("bool", "boolean"):
        return [True, False]
    if type_str in ("dict", "mapping"):
        return [{}, {"k": 1}]
    if type_str in ("list", "sequence", "tuple"):
        return [[], [1, 2]]
    return [0, 1, "test", {}]


def synthesize_probe_for_function(
    model: ProjectModel,
    target_module: str,
    target_qualname: str,
    output_dir: str | None = None,
) -> SynthesizedProbe | None:
    """Inspect AST of target function and synthesize a deterministic executable probe."""
    rel_path = model.rel_of_module(target_module)
    if not rel_path or rel_path not in model.indexes:
        return None

    abs_path = model.files.get(rel_path)
    if not abs_path or not os.path.exists(abs_path):
        return None

    try:
        source = Path(abs_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
    except Exception:
        return None

    target_fn_node = None
    target_class_node = None
    parts = target_qualname.split(".")

    for node in ast.walk(tree):
        if len(parts) == 1 and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == parts[0]:
                target_fn_node = node
                break
        elif len(parts) == 2 and isinstance(node, ast.ClassDef) and node.name == parts[0]:
            target_class_node = node
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == parts[1]:
                    target_fn_node = sub
                    break

    if target_fn_node is None:
        return None

    # Never synthesize blind probes for long-running daemon loops
    fn_name_lower = target_fn_node.name.lower()
    if any(k in fn_name_lower for k in ("start", "run_daemon", "run_forever", "serve", "listen", "loop")):
        return None

    # Inspect parameters
    args = target_fn_node.args
    param_names = [a.arg for a in args.args if a.arg not in ("self", "cls")]
    param_types = [_type_name_from_annotation(a.annotation) for a in args.args if a.arg not in ("self", "cls")]

    # Build matrix of inputs (up to 4 combinations)
    vector_matrix: list[dict[str, Any]] = []
    candidates_per_param = [
        generate_boundary_values(name, t)
        for name, t in zip(param_names, param_types)
    ]

    max_cases = 4
    if param_names:
        for i in range(max_cases):
            vec = {}
            for name, candidates in zip(param_names, candidates_per_param):
                vec[name] = candidates[i % len(candidates)]
            vector_matrix.append(vec)
    else:
        vector_matrix.append({})

    # Generate Python code for probe
    mod_slug = target_module.replace(".", "_")
    fn_slug = target_qualname.replace(".", "_")
    root_abs = os.path.abspath(model.root)

    lines = [
        f'"""Synthesized boundary probe for {target_module}:{target_qualname}."""',
        "import sys, os",
        f"ROOT = {repr(root_abs)}",
        "if ROOT not in sys.path:",
        "    sys.path.insert(0, ROOT)",
        "",
        f"from {target_module} import {parts[0]}",
        "",
        "def test_probe():",
        "    results = []",
    ]

    if target_class_node:
        is_staticmethod = any(
            isinstance(d, ast.Name) and d.id == "staticmethod"
            for d in getattr(target_fn_node, "decorator_list", ())
        )
        for idx, vec in enumerate(vector_matrix):
            args_str = ", ".join(f"{k}={repr(v)}" for k, v in vec.items())
            if is_staticmethod:
                call_expr = f"{parts[0]}.{parts[1]}({args_str})"
            else:
                call_expr = f"{parts[0]}().{parts[1]}({args_str})"
            lines.append(f"    # Test Vector {idx + 1}")
            lines.append("    try:")
            lines.append(f"        res = {call_expr}")
            lines.append(f"        results.append(('vector_{idx+1}', repr(res)))")
            lines.append("    except Exception as exc:")
            lines.append(f"        results.append(('vector_{idx+1}', f'RAISED:{{type(exc).__name__}}:{{exc}}'))")
    else:
        for idx, vec in enumerate(vector_matrix):
            args_str = ", ".join(f"{k}={repr(v)}" for k, v in vec.items())
            lines.append(f"    # Test Vector {idx + 1}")
            lines.append("    try:")
            lines.append(f"        res = {parts[0]}({args_str})")
            lines.append(f"        results.append(('vector_{idx+1}', repr(res)))")
            lines.append("    except Exception as exc:")
            lines.append(f"        results.append(('vector_{idx+1}', f'RAISED:{{type(exc).__name__}}:{{exc}}'))")

    lines.append("    for tag, val in results:")
    lines.append("        print(f'{tag}: {val}')")
    lines.append("")
    lines.append("def main():")
    lines.append("    test_probe()")
    lines.append("")
    lines.append('if __name__ == "__main__":')
    lines.append("    main()")
    lines.append("")

    code = "\n".join(lines)

    # Write probe file
    if output_dir is None:
        output_dir = os.path.join(root_abs, "scratch", "gt_probes")
    os.makedirs(output_dir, exist_ok=True)
    probe_filename = f"test_probe_{mod_slug}_{fn_slug}.py"
    probe_path = os.path.join(output_dir, probe_filename)
    Path(probe_path).write_text(code, encoding="utf-8")

    return SynthesizedProbe(
        target_module=target_module,
        target_qualname=target_qualname,
        probe_path=probe_path,
        input_vectors_count=len(vector_matrix),
        probe_code=code,
    )
