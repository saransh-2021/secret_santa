"""Guards for truthful direct-storage production docstrings."""

from __future__ import annotations

import ast

from backend.tests import PROJECT_ROOT

_STORAGE_FILES = (
    "backend/database/interface.py",
    "backend/database/repository.py",
    "backend/database/registry.py",
    "backend/database/plugins/mongodb/operations.py",
    "backend/database/plugins/mongodb/repository.py",
    "backend/database/plugins/mongodb/connection.py",
    "backend/database/plugins/postgres/operations.py",
    "backend/database/plugins/postgres/repository.py",
    "backend/database/plugins/postgres/connection.py",
    "backend/database/relational.py",
)
_FORBIDDEN_DOCSTRING_PHRASES = (
    "background synchronization",
    "buffered state",
    "pending whole-draw state",
)


def test_direct_storage_docstrings_do_not_claim_staging_behavior() -> None:
    """Production storage docstrings cannot describe removed staging machinery."""
    violations: list[str] = []
    for relative_path in _STORAGE_FILES:
        path = PROJECT_ROOT / relative_path
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(
                node,
                (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
            ):
                continue
            docstring = ast.get_docstring(node)
            if docstring is None:
                continue
            lowered = docstring.lower()
            for phrase in _FORBIDDEN_DOCSTRING_PHRASES:
                if phrase in lowered:
                    line = getattr(node, "lineno", 1)
                    violations.append(f"{relative_path}:{line} contains {phrase!r}")

    assert violations == []
