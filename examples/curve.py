"""Run python curve.py [market.db] to write a Treasury par yield curve to curve.svg."""

import sys
from datetime import date
from pathlib import Path

# Maturities are evenly spaced categories, ordered from shortest to longest.
SAMPLE = {
    "1M": 0.043,
    "3M": 0.042,
    "6M": 0.041,
    "1Y": 0.040,
    "2Y": 0.0395,
    "3Y": 0.0397,
    "5Y": 0.0405,
    "7Y": 0.0415,
    "10Y": 0.0425,
    "20Y": 0.0455,
    "30Y": 0.046,
}


def chart(curve: dict[str, float], day: date | None) -> str:
    tenors = [t for t in SAMPLE if t in curve]
    if not {"2Y", "10Y"} <= curve.keys():
        raise SystemExit("No recent 2Y/10Y pair. Sync the database and check the Treasury report.")
    spread = (curve["10Y"] - curve["2Y"]) * 10_000
    label = day.isoformat() if day else "Synthetic example"
    values = [curve[t] * 100 for t in tenors]
    floor = min(values)
    span = max(max(values) - floor, 0.1)
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 920 350" width="920" height="350">',
        f"<title>US Treasury par yields by maturity · {label}</title>",
        '<rect width="920" height="350" rx="16" fill="#102538"/>',
        '<g font-family="DejaVu Sans, sans-serif" fill="#f4fafc">',
        '<text x="36" y="48" font-size="25" font-weight="bold">US Treasury par yields</text>',
        f'<text x="37" y="75" font-size="16" fill="#b6cbd9">{label} · selected maturities</text>',
        '<g text-anchor="end"><text x="880" y="41" fill="#b6cbd9" font-size="16">10Y − 2Y</text>',
        f'<text x="880" y="76" font-size="30" fill="#62e2ca" font-weight="bold">{spread:+.0f} bp</text></g>',
        '<g font-size="15" text-anchor="middle">',
    ]
    for step in range(5):
        y = 266 - step * 35
        svg.append(f'<path d="M90 {y}H880" stroke="#324b5e"/>')
        svg.append(f'<text x="49" y="{y + 5}" fill="#b6cbd9">{floor + span * step / 4:.2f}%</text>')
    points = [(108 + i * 744 / (len(values) - 1), 266 - (v - floor) * 140 / span) for i, v in enumerate(values)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    svg.append(f'<polyline points="{line}" fill="none" stroke="#62e2ca" stroke-width="3"/>')
    for tenor, (x, y) in zip(tenors, points, strict=True):
        focus = tenor in ("2Y", "10Y")
        color = "#ffcf80" if focus else "#b6cbd9"
        if focus:
            svg.append(f'<path d="M{x:.1f} {y:.1f}V294" stroke="{color}" stroke-dasharray="4 4"/>')
            svg.append(
                f'<text x="{x - 12:.1f}" y="{y - 21:.1f}" fill="{color}" font-weight="bold">{curve[tenor]:.2%}</text>'
            )
        svg.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{6 if focus else 4}" fill="{color}"/>')
        svg.append(f'<text x="{x:.1f}" y="317" fill="{color}">{tenor}</text>')
    return "\n".join([*svg, "</g></g></svg>", ""])


if __name__ == "__main__":
    if len(sys.argv) > 1:
        from eod_market_data import ReadStore

        curve, day = ReadStore.open(sys.argv[1]).yield_curve("UST_PAR", date.today())
    else:
        curve, day = SAMPLE, None
    Path("curve.svg").write_text(chart(curve, day), encoding="utf-8")
