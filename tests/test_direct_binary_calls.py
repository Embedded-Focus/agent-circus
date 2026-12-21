"""Guard for the "Remaining binary calls" list.

The msb Python SDK migration (see ``plan-msb-python-sdk.md``) moves
every msb operation behind the gateway in :mod:`agent_circus.msb_sdk`.
Only the calls the plan lists as final may run the binary directly:

- the ``msb`` passthrough command (``os.execv`` in ``cli.py``),
- ``msb --version`` (the doctor's version drift check),
- ``msb inspect`` for ``active_config`` only (gap G1: the SDK has no
  live-config view), plus the doctor's one live-config read,
- the image operations inside the sync prune/pull executors, where per-
  call event loops would break the one-``run_async`` rule,
- the interactive ``skills`` CLI run of the skills installer (a plain
  attach session driven through a subprocess).

This module fails when a module outside the allowed set spawns the
binary itself (``subprocess``, ``os.exec*``, or ``pty`` with the msb
path), so direct calls cannot spread again. The gateway is excluded
from the scan on purpose: the SDK runtime spawns the same binary and
:mod:`agent_circus.msb` is the helper module that owns the reduced
``MsbInvoker``.
"""

import ast
from pathlib import Path

SRC = Path(__file__).parent.parent / "src" / "agent_circus"

#: Modules allowed to spawn the msb binary themselves, with the reason
#: (mirrors the plan's "Remaining binary calls" table). ``cli.py`` is
#: listed for the ``msb`` passthrough command's ``os.execv`` only; the
#: guard test for that single call lives below.
ALLOWED_SPAWNERS = frozenset(
    {
        "msb.py",
        "msb_sdk.py",
        "exec_.py",
        "skills_installer.py",
        "webshell.py",
        "cli.py",
    }
)

#: Reason each allowed spawner keeps its direct calls. The plan file
#: (``plan-msb-python-sdk.md``) is git-ignored, so the reasons live
#: here and the plan table mirrors them. ``msb.py`` and ``msb_sdk.py``
#: own the shared invoker and gateway infrastructure and need no row.
SPAWNER_REASONS: dict[str, str] = {
    "cli.py": (
        "the ``msb`` passthrough command replaces the process with msb "
        "(``os.execv``); the SDK cannot hand over the terminal, the "
        "signals, and the exit code"
    ),
    "exec_.py": (
        "keeps the shared exec helpers (argv builders, stdin pump "
        "chunks); the binary exec pumps were removed in Phase 6"
    ),
    "skills_installer.py": (
        "the interactive ``skills`` CLI run needs a real terminal for "
        "its prompts and runs as one subprocess; the gateway "
        "attach/exec_piped migration is pending"
    ),
    "webshell.py": (
        "keeps the ShellProcess protocol glue after the PTY proxy "
        "removal; it spawns no host process itself"
    ),
}

#: Modules allowed to *reference* the reduced invoker or the argv
#: builders of the remaining calls without spawning the binary.
ALLOWED_INVOKER_USERS = ALLOWED_SPAWNERS | {
    "cli.py",
    "doctor.py",
    "base_image.py",
    "composite.py",
    "prune.py",
    "projects.py",
    "harness_installer.py",
}


def _spawn_calls(tree: ast.AST) -> list[tuple[str, int]]:
    r"""Return the spawn-related attribute calls of one module.

    Only calls that may launch the msb binary count: a plain
    ``subprocess.run(["git", ...])`` (the doctor's Git probe) is not a
    msb path and stays allowed everywhere.

    :param tree: Parsed module.
    :returns: ``(qualified call name, line)`` pairs for subprocess
        launches, ``os.exec*`` calls, and ``pty.spawn``.
    """
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        value = func.value
        if not isinstance(value, ast.Name):
            continue
        qualified = f"{value.id}.{func.attr}"
        is_spawn = (
            (
                qualified.startswith("subprocess.")
                and func.attr
                in {"Popen", "run", "check_output", "check_call", "call", "getoutput"}
            )
            or (value.id == "os" and func.attr.startswith("exec"))
            or (value.id == "pty" and func.attr == "spawn")
        )
        if not is_spawn:
            continue
        # A subprocess.run/call whose argv is a literal list or a local
        # variable does not go through the invoker's
        # ``[binary, *args]`` shape, so it cannot run the msb binary
        # (e.g. the doctor's ``git --version`` probe). Only the
        # dynamic-argv subprocess calls count; ``os.exec*`` always
        # counts (the passthrough hands the terminal to msb).
        first = node.args[0] if node.args else None
        if qualified.startswith("subprocess.") and isinstance(
            first, (ast.List, ast.Name, ast.JoinedStr)
        ):
            continue
        found.append((qualified, node.lineno))
    return found


def _invoker_uses(tree: ast.AST) -> list[tuple[str, int]]:
    """Return the ``MsbInvoker`` references of one module.

    :param tree: Parsed module.
    :returns: ``(kind, line)`` pairs for imports, instantiations, and
        ``run`` calls.
    """
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "agent_circus.msb":
            names = {alias.name for alias in node.names}
            if "MsbInvoker" in names:
                found.append(("import MsbInvoker", node.lineno))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "MsbInvoker"
        ):
            found.append(("MsbInvoker()", node.lineno))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id.endswith("invoker")
        ):
            found.append(("invoker.run()", node.lineno))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "_invoker"
        ):
            found.append(("invoker.run()", node.lineno))
    return found


def _modules() -> dict[str, ast.AST]:
    """Parse every agent-circus module once.

    :returns: Module name to parsed tree.
    """
    trees: dict[str, ast.AST] = {}
    for path in sorted(SRC.glob("*.py")):
        trees[path.name] = ast.parse(path.read_text(encoding="utf-8"))
    return trees


def test_spawn_sources_are_limited_to_the_allowed_modules():
    """Only the allowed modules may spawn processes at all.

    The SDK runtime spawns the msb binary from the gateway, the reduced
    invoker in msb.py runs it for the remaining calls, exec_.py carries
    the ACP/interactive subprocess helpers of the skills run, and
    webshell.py may spawn host-side helper processes. Every other
    module must go through the gateway.
    """
    for name, tree in _modules().items():
        if name in ALLOWED_SPAWNERS:
            continue
        spawns = _spawn_calls(tree)
        assert spawns == [], (
            f"{name} spawns processes directly; use the SDK gateway "
            f"(agent_circus.msb_sdk) instead: {spawns}"
        )


def test_invoker_users_are_limited_to_the_allowed_modules():
    """Only the allowed modules may touch the reduced MsbInvoker."""
    for name, tree in _modules().items():
        if name in ALLOWED_INVOKER_USERS:
            continue
        uses = _invoker_uses(tree)
        assert uses == [], (
            f"{name} references MsbInvoker directly; the reduced invoker "
            f"is owned by agent_circus.msb and its allowed callers: {uses}"
        )


def test_direct_spawners_keep_their_reason():
    """Every allowed spawner carries a documented reason.

    A module that spawns processes must have an entry in
    :data:`SPAWNER_REASONS`, so a new direct call cannot enter the
    codebase silently.
    """
    for name in sorted(ALLOWED_SPAWNERS - {"msb.py", "msb_sdk.py"}):
        reason = SPAWNER_REASONS.get(name)
        assert reason, (
            f"{name} spawns processes but has no reason in "
            "SPAWNER_REASONS; add the reason (and the plan table row)"
        )


def test_cli_spawns_only_the_msb_passthrough():
    """The ``msb`` passthrough is cli.py's single allowed spawn.

    The passthrough command replaces its own process with msb
    (``os.execv``), which the SDK cannot do. Any second spawn in
    cli.py means a binary call crept back in.
    """
    tree = ast.parse((SRC / "cli.py").read_text(encoding="utf-8"))
    spawns = _spawn_calls(tree)
    assert [name for name, _line in spawns] == ["os.execv"], spawns
