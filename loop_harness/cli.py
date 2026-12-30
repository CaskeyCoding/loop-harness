"""Console-script entrypoints for loop-harness (stdlib-only)."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Sequence

from loop_harness import __version__

COMMANDS: dict[str, tuple[str, str]] = {
    "pareto-evolve": (
        "pareto_evolve",
        "Noise-aware Pareto + MAP-Elites evolution engine (PE-1..PE-4)",
    ),
    "cache-axioms": (
        "cache_axioms",
        "Prompt-cache prefix stability verifier (CA-1..CA-4)",
    ),
    "verdict-axioms": (
        "verdict_axioms",
        "Git diff audit for escape hatches and assertion drops",
    ),
    "hypercheck": (
        "hypercheck",
        "Relational hyperproperty and mutant-adequacy engine",
    ),
    "patch-commute": (
        "patch_commute",
        "Read-write effect cone and commutativity analyzer",
    ),
    "causal-bisect": (
        "causal_bisect",
        "Counterfactual DAG bisector and Shapley fault attributor",
    ),
    "visual-axioms": (
        "visual_axioms",
        "Perceptual, layout, motion, and CSS token verifier (VA-1..VA-7)",
    ),
    "temporal-axioms": (
        "temporal_axioms",
        "Workflow protocol and crash-resume verifier (TA-1..TA-5)",
    ),
    "ci-slice": (
        "ci_slice",
        "Dependency-cone CI slicer (CS-1..CS-3)",
    ),
}


def _load_script_module(module_name: str) -> ModuleType:
    """Import a bundled verification script module without runtime dependencies."""
    try:
        return importlib.import_module(f"loop_harness._scripts.{module_name}")
    except ModuleNotFoundError:
        script_path = Path(__file__).resolve().parents[1] / "scripts" / f"{module_name}.py"
        if not script_path.is_file():
            raise
        spec = importlib.util.spec_from_file_location(
            f"loop_harness._scripts.{module_name}", script_path
        )
        if spec is None or spec.loader is None:
            raise ModuleNotFoundError(module_name)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


def _format_help() -> str:
    width = max(len(name) for name in COMMANDS) + 2
    lines = [
        "usage: loop-harness [-h] [--version] <command> [args ...]",
        "",
        "Stdlib-only verification scripts and agent-loop backlog harness.",
        "",
        "commands:",
    ]
    for name, (_, summary) in COMMANDS.items():
        lines.append(f"  {name:<{width}}{summary}")
    lines.extend(
        [
            "",
            "examples:",
            "  loop-harness cache-axioms --benchmark --strict",
            "  loop-harness pareto-evolve --help",
            "  loop-harness verdict-axioms --strict",
        ]
    )
    return "\n".join(lines)


def _dispatch(command: str, argv: Sequence[str]) -> int:
    module_name, _ = COMMANDS[command]
    module = _load_script_module(module_name)
    result = module.main(list(argv))
    return int(result) if result is not None else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(_format_help())
        return 0
    if args[0] in ("-V", "--version"):
        print(f"loop-harness {__version__}")
        return 0

    command = args[0]
    rest = args[1:]
    if command not in COMMANDS:
        available = ", ".join(COMMANDS)
        print(
            f"loop-harness: unknown command {command!r}. Available: {available}",
            file=sys.stderr,
        )
        return 2
    return _dispatch(command, rest)


def pareto_evolve_main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    return _dispatch("pareto-evolve", args)


def cache_axioms_main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    return _dispatch("cache-axioms", args)
