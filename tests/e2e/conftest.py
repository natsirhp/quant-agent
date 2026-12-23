"""Pytest fixtures for the opaque-box E2E test suite."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest

from tests.e2e.helpers import (
    build_offline_cache,
    make_portfolio_json_from_xlsx,
    run_analytics_cli,
    write_custom_instruments_yaml,
)


@pytest.fixture
def synthetic_portfolio(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    """Standard synthetic 16-holding portfolio.json + build metadata."""
    return make_portfolio_json_from_xlsx(tmp_path, subdir="std_portfolio")


@pytest.fixture
def standard_offline_cache(tmp_path: Path) -> Path:
    """Standard 620-day deterministic Yahoo v8 + Frankfurter + open.er-api offline cache."""
    return build_offline_cache(tmp_path / "offline_cache")


@pytest.fixture
def standard_instruments(tmp_path: Path) -> Path:
    """Synthetic instruments.yaml fallback if tests override settings."""
    return write_custom_instruments_yaml(tmp_path / "instruments_custom.yaml")


@pytest.fixture
def standard_weekly_run(
    tmp_path: Path,
    synthetic_portfolio: tuple[Path, dict[str, Any]],
    standard_offline_cache: Path,
) -> dict[str, Any]:
    """Executed weekly analytics run returning summary JSON, snapshot path, and input paths."""
    portfolio_json, p_meta = synthetic_portfolio
    proc, summary, snap_out = run_analytics_cli(
        tmp_path, portfolio_json, standard_offline_cache, mode="weekly", subdir="std_weekly"
    )
    return {
        "proc": proc,
        "summary": summary,
        "summary_path": tmp_path / "std_weekly" / "quant_summary.json",
        "md_path": tmp_path / "std_weekly" / "analytics_summary.md",
        "snap_path": snap_out,
        "portfolio_json": portfolio_json,
        "portfolio_meta": p_meta,
        "cache_dir": standard_offline_cache,
    }
