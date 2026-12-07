"""Regression tests for explicit Python package discovery configuration."""

from __future__ import annotations

import tomllib
from pathlib import Path


def test_pyproject_configures_explicit_setuptools_discovery() -> None:
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    build_system = data["build-system"]
    assert build_system["build-backend"] == "setuptools.build_meta"
    assert any(req.startswith("setuptools") for req in build_system["requires"])

    find_cfg = data["tool"]["setuptools"]["packages"]["find"]
    assert find_cfg["where"] == ["."]
    assert "app*" in find_cfg["include"]
    for excluded in ("frontend*", "tests*", "migrations*", "evaluation*"):
        assert excluded in find_cfg["exclude"]

    deps = " ".join(data["project"]["dependencies"])
    assert "pgvector" in deps and "sqlalchemy" in deps and "psycopg" in deps
    assert "package-data" not in data["tool"]["setuptools"]
