"""Tests that the README documents the environment variables the code reads.

Only reads that name the variable literally are found, so ``RESTIC_PASSWORD``,
which is checked in a loop over required names, is not covered.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent
README = ROOT / "README.md"
SOURCE_DIR = ROOT / "src" / "vault_backup"

# A table row whose first cell is a variable name: "| `NAME` | ..."
_TABLE_ROW = re.compile(r"^\| `([A-Z][A-Z0-9_]*)` \|", re.MULTILINE)


def _env_name(node: ast.AST) -> str | None:
    """Return the variable name if *node* reads an environment variable by literal name."""
    if isinstance(node, ast.Call) and node.args:
        reads_env = ast.unparse(node.func) in ("os.environ.get", "os.getenv") or (
            isinstance(node.func, ast.Name) and node.func.id.endswith("_env")
        )
        name = node.args[0]
    elif isinstance(node, ast.Subscript):
        reads_env = ast.unparse(node.value) == "os.environ"
        name = node.slice
    else:
        return None
    if reads_env and isinstance(name, ast.Constant) and isinstance(name.value, str):
        return name.value
    return None


def _env_names_in_source() -> set[str]:
    return {
        name
        for path in SOURCE_DIR.glob("**/*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (name := _env_name(node))
    }


def test_scan_finds_each_way_of_reading_a_variable() -> None:
    """Guards the test below against passing because the scan found nothing."""
    names = _env_names_in_source()
    assert "VAULT_PATH" in names  # os.environ.get
    assert "HEALTH_PORT" in names  # _int_env
    assert "RENAMER_ENABLED" in names  # _bool_env
    assert "RESTIC_REPOSITORY" in names  # os.environ[...]


def test_every_env_var_is_in_a_readme_table() -> None:
    documented = set(_TABLE_ROW.findall(README.read_text(encoding="utf-8")))
    missing = sorted(_env_names_in_source() - documented)
    assert not missing, f"Add these to a README configuration table: {missing}"
