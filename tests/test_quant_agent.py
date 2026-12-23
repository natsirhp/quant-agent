"""Unit and CLI tests for quant_agent.py (F12)."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import quant_agent  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
QUANT_AGENT_PY = ROOT / "quant_agent.py"


def test_send_works_without_anthropic_or_yaml_installed(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "telegram.txt").write_text("Portfolio report - Wed, 23 Dec 2026 (WIB)\nOk.\nResearch from public data. Not investment advice.", encoding="utf-8")
    (out_dir / "chart_overview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (out_dir / "report.md").write_text("# Report\n", encoding="utf-8")

    # Block anthropic and yaml via sys.modules in a fresh subprocess before running quant_agent.py
    code = (
        "import runpy, sys\n"
        "sys.modules['anthropic'] = None\n"
        "sys.modules['yaml'] = None\n"
        f"sys.argv = ['quant_agent.py', 'send', {str(out_dir)!r}, '--dry-run']\n"
        f"runpy.run_path({str(QUANT_AGENT_PY)!r}, run_name='__main__')\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ANTHROPIC_API_KEY")}
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["dry_run"] is True
    assert payload["chunk_count"] == 1
    assert payload["photos"] == ["chart_overview.png"]
    assert payload["document"].startswith("portfolio-report-")


def test_split_telegram_text_paragraph_line_word_and_hard_boundaries() -> None:
    # 1. Paragraph preference
    text_para = ("A" * 60) + "\n\n" + ("B" * 60) + "\n\n" + ("C" * 30)
    chunks = quant_agent.split_telegram_text(text_para, limit=70)
    assert chunks == ["A" * 60, "B" * 60, "C" * 30]
    assert all(len(c) <= 70 for c in chunks)

    # 2. Line preference when no \n\n inside window
    text_line = ("line1-" + "x" * 20) + "\n" + ("line2-" + "y" * 20) + "\n" + ("line3-" + "z" * 10)
    chunks_l = quant_agent.split_telegram_text(text_line, limit=35)
    assert chunks_l == ["line1-" + "x" * 20, "line2-" + "y" * 20, "line3-" + "z" * 10]
    assert all(len(c) <= 35 for c in chunks_l)

    # 3. Whitespace preference when a single long line has spaces
    words = [f"tok{i:02d}" for i in range(15)]
    text_ws = " ".join(words)
    chunks_w = quant_agent.split_telegram_text(text_ws, limit=20)
    assert all(len(c) <= 20 and c.strip() for c in chunks_w)
    assert " ".join(chunks_w).split() == words  # zero words split or dropped

    # 4. Hard slice fallback on unbroken token > limit
    unbroken = "Z" * 105
    chunks_h = quant_agent.split_telegram_text(unbroken, limit=40)
    assert chunks_h == ["Z" * 40, "Z" * 40, "Z" * 25]
    assert "".join(chunks_h) == unbroken

    # 5. Empty & invalid limit
    assert quant_agent.split_telegram_text("", limit=4096) == []
    with pytest.raises(ValueError):
        quant_agent.split_telegram_text("hello", limit=0)


def test_wib_date_conversion_handles_late_utc_rollover() -> None:
    # 2026-12-22 22:47 UTC == 2026-12-23 05:47 WIB (cron schedule time!)
    utc_cron = dt.datetime(2026, 12, 22, 22, 47, 0, tzinfo=dt.timezone.utc)
    assert quant_agent.wib_today_str(utc_cron) == "2026-12-23"

    # Boundary around 17:00 UTC (00:00 WIB next day)
    assert quant_agent.wib_today_str(dt.datetime(2026, 12, 22, 16, 59, 59, tzinfo=dt.timezone.utc)) == "2026-12-22"
    assert quant_agent.wib_today_str(dt.datetime(2026, 12, 22, 17, 0, 0, tzinfo=dt.timezone.utc)) == "2026-12-23"


def test_send_to_telegram_sorted_pngs_and_wib_document_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    for name in ("chart_z.png", "chart_a.png", "chart_m.png"):
        (out_dir / name).write_bytes(b"\x89PNG\r\n\x1a\n")
    (out_dir / "report.md").write_text("# Weekly Deep-Dive\n", encoding="utf-8")

    # Freeze time at 2026-12-22T22:47:00Z -> 2026-12-23 WIB
    monkeypatch.setattr(
        quant_agent,
        "wib_today_str",
        lambda now_utc=None: "2026-12-23",
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999999:FAKE_TOKEN_FOR_TEST")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456789")

    calls: list[tuple[str, dict]] = []

    def fake_post(url: str, timeout: int = 60, **kwargs):
        method = url.rsplit("/", 1)[-1]
        record = {"data": kwargs.get("data")}
        if "files" in kwargs:
            record["files"] = {k: v[0] for k, v in kwargs["files"].items()}
        calls.append((method, record))
        return SimpleNamespace(status_code=200, text='{"ok":true}', json=lambda: {"ok": True})

    monkeypatch.setattr(quant_agent.requests, "post", fake_post)

    files = {f.name: f for f in out_dir.iterdir() if f.is_file()}
    quant_agent.send_to_telegram("Hello portfolio", files, dry_run=False)

    methods = [m for m, _ in calls]
    assert methods == ["sendMessage", "sendPhoto", "sendPhoto", "sendPhoto", "sendDocument"]
    photo_names = [rec["files"]["photo"] for m, rec in calls if m == "sendPhoto"]
    assert photo_names == ["chart_a.png", "chart_m.png", "chart_z.png"]
    doc_call = next(rec for m, rec in calls if m == "sendDocument")
    assert doc_call["files"]["document"] == "portfolio-report-2026-12-23.md"


def test_dry_run_makes_zero_network_calls_and_requires_no_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    long_text = "\n\n".join(f"Paragraph {i}: " + ("word " * 120).strip() for i in range(10))
    (out_dir / "telegram.txt").write_text(long_text, encoding="utf-8")
    (out_dir / "chart_risk.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (out_dir / "chart_overview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (out_dir / "report.md").write_text("# Report\n", encoding="utf-8")

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    def fail_post(*args, **kwargs):
        raise AssertionError("Network call attempted during --dry-run!")

    monkeypatch.setattr(quant_agent.requests, "post", fail_post)

    files = {f.name: f for f in sorted(out_dir.glob("*")) if f.is_file()}
    summary = quant_agent.send_to_telegram(long_text, files, dry_run=True)
    assert summary["dry_run"] is True
    assert summary["chunk_count"] >= 2
    assert all(1 <= s <= quant_agent.TELEGRAM_LIMIT for s in summary["chunk_sizes"])
    assert summary["photos"] == ["chart_overview.png", "chart_risk.png"]
    assert summary["document"].startswith("portfolio-report-")


def test_telegram_never_leaks_bot_token_on_http_or_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_token = "123456789:ABC_SECRET_TOKEN_XYZ"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secret_token)

    def fail_conn(url: str, timeout: int = 60, **kwargs):
        raise requests.exceptions.ConnectionError(f"Failed to connect to {url}")

    monkeypatch.setattr(quant_agent.requests, "post", fail_conn)
    with pytest.raises(RuntimeError) as exc_info:
        quant_agent.telegram("sendMessage", data={"chat_id": "1", "text": "hi"})
    assert secret_token not in str(exc_info.value)
    assert "ABC_SECRET_TOKEN_XYZ" not in str(exc_info.value)

    def fail_http(url: str, timeout: int = 60, **kwargs):
        return SimpleNamespace(
            status_code=401,
            text=f"Unauthorized at https://api.telegram.org/bot{secret_token}/sendMessage",
            json=lambda: {"ok": False},
        )

    monkeypatch.setattr(quant_agent.requests, "post", fail_http)
    with pytest.raises(RuntimeError) as exc_info2:
        quant_agent.telegram("sendMessage", data={"chat_id": "1", "text": "hi"})
    assert secret_token not in str(exc_info2.value)
    assert "401" in str(exc_info2.value)


def test_send_cli_missing_telegram_txt_uses_fallback_notice(tmp_path: Path) -> None:
    out_dir = tmp_path / "empty_out"
    out_dir.mkdir()
    (out_dir / "chart_overview.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    proc = subprocess.run(
        [sys.executable, str(QUANT_AGENT_PY), "send", str(out_dir), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["chunk_count"] == 1
    assert payload["text_chars"] > 0
    assert payload["photos"] == ["chart_overview.png"]
    assert payload["document"] is None


def test_split_telegram_text_skips_long_whitespace_runs() -> None:
    text = ("A" * 4000) + "\n\n" + (" " * 5000) + "B"
    chunks = quant_agent.split_telegram_text(text, limit=4096)
    assert chunks == ["A" * 4000, "B"]
    assert all(c.strip() and len(c) <= 4096 for c in chunks)

    text_token = ("A" * 4000) + "\n\n" + (" " * 4090) + ("B" * 20)
    chunks_tok = quant_agent.split_telegram_text(text_token, limit=4096)
    assert chunks_tok == ["A" * 4000, "B" * 20]
    assert all(c.strip() and len(c) <= 4096 for c in chunks_tok)

    assert quant_agent.split_telegram_text(" " * 5000, limit=4096) == []
    assert quant_agent.split_telegram_text("   \n\t  ", limit=4096) == []


def test_split_telegram_text_trims_trailing_and_inter_token_whitespace_padding() -> None:
    # Leading + trailing 5000 spaces around a single token
    assert quant_agent.split_telegram_text(" " * 5000 + "X" + " " * 5000) == ["X"]

    # Exact-limit token followed by long inter-token whitespace run
    assert quant_agent.split_telegram_text("A" * 4096 + " " * 5000 + "B") == ["A" * 4096, "B"]

    # Inter-token whitespace crossing the 4096 boundary
    assert quant_agent.split_telegram_text("X" + " " * 4095 + "Y") == ["X", "Y"]
    assert quant_agent.split_telegram_text("A" * 4090 + " " * 100 + "B") == ["A" * 4090, "B"]
    assert quant_agent.split_telegram_text("A" * 4000 + "\n\n" + " " * 100 + "B") == ["A" * 4000, "B"]

    # Trailing whitespace only
    assert quant_agent.split_telegram_text("X" + " " * 5000) == ["X"]
    assert quant_agent.split_telegram_text("X" + " " * 100) == ["X"]

    # Internal newlines and indentation within a chunk remain preserved
    assert quant_agent.split_telegram_text("A\n\nB") == ["A\n\nB"]
    assert quant_agent.split_telegram_text("  indented\n\n  body") == ["  indented\n\n  body"]


