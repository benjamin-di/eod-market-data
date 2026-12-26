"""Exercise the public quick start in an empty directory with synthetic HTTP responses."""

import io
import json
import runpy
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import OpenerDirector

import pytest

from eod_market_data import ReadStore, cli

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def test_quickstart(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    today = datetime.now(UTC).date()
    days = [today - timedelta(days=n) for n in range(35)]

    def respond(self, req, **kwargs):
        if req.host == "home.treasury.gov":
            data = "Date,2 Yr,10 Yr\n" + "".join(
                f"{d:%m/%d/%Y},3.95,4.25\n" for d in days if f"-{d.year}.csv" in req.full_url
            )
        elif req.host == "data-api.ecb.europa.eu":
            data = "CURRENCY,TIME_PERIOD,OBS_VALUE\n" + "".join(f"USD,{d},1.125\n" for d in days)
        else:
            pytest.fail(f"Unexpected provider {req.host}")
        return io.BytesIO(data.encode())

    def command(*args):
        result = cli.main([*args, "--db", "market.db"])
        output = capsys.readouterr()
        assert result == 0, output
        return json.loads(output.out)

    monkeypatch.setattr(OpenerDirector, "open", respond)
    first = command("get", "US 10Y")
    assert first["status"] == "ok"
    assert first["provider"] == "treasury"
    assert first["value"] == pytest.approx(0.0425)
    assert first["unit"] == "decimal_fraction"

    with monkeypatch.context() as offline:
        offline.setattr(OpenerDirector, "open", lambda *a, **kw: pytest.fail("unexpected network request"))
        cached = command("get", "UST_PAR", "--offline")
        assert cached["curve_date"] == first["date"]
        assert cached["tenors"] == pytest.approx({"2Y": 0.0395, "10Y": 0.0425})
        curve, day = ReadStore.open("market.db").yield_curve("UST_PAR", today)
        assert day.isoformat() == first["date"]
        assert (curve["10Y"] - curve["2Y"]) * 10_000 == pytest.approx(30)

    assert command("sync")["ok"]
    assert command("status")["overdue_sources"] == []
    assert command("get", "EUR/USD")["provider"] == "ecb"
    assert command("get", "EUR/USD", "--offline")["rate"] == 1.125
    with sqlite3.connect("market.db") as db:
        assert db.execute(
            "SELECT ROUND(100 * yield_pct, 2) FROM yield_curves WHERE series_id = 'UST_PAR:10Y' AND provider = 'treasury'"
        ).fetchone() == (4.25,)

    monkeypatch.setattr(sys, "argv", ["curve.py", "market.db"])
    runpy.run_path(str(EXAMPLES / "curve.py"), run_name="__main__")
    plot = Path("curve.svg").read_text(encoding="utf-8")
    assert "+30 bp" in plot and day.isoformat() in plot


def test_sample_chart_and_missing_tenor(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["curve.py"])
    example = runpy.run_path(str(EXAMPLES / "curve.py"), run_name="__main__")
    assert Path("curve.svg").read_text(encoding="utf-8") == (EXAMPLES / "curve.svg").read_text(encoding="utf-8")
    with pytest.raises(SystemExit):
        example["chart"]({"10Y": 0.0425}, None)


def test_notebook_offline(tmp_path, monkeypatch):
    """Run the distributed Python cells, including the missing-rate day, without a Jupyter dependency."""
    import socket
    import subprocess

    def unexpected(*args, **kwargs):
        pytest.fail("The synthetic notebook path must run without network access or external commands")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)
    notebook = json.loads((EXAMPLES / "market-data.ipynb").read_text(encoding="utf-8"))
    cells = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"]
    assert all(cell["outputs"] == [] and cell["execution_count"] is None for cell in cells)
    script = tmp_path / "notebook.py"
    script.write_text("\n\n".join("".join(cell["source"]) for cell in cells), encoding="utf-8")
    result = runpy.run_path(str(script))
    assert result["spread_bp"] == pytest.approx(30)
    assert result["rows"] == [
        ("2025-06-17", "unadjusted", 126.0, None, None),
        ("2025-06-16", "unadjusted", 125.0, 1.25, 100.0),
    ]
    assert result["snapshot"].is_file()
