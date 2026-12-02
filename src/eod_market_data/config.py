"""Zero-dependency JSON config loader (with optional YAML support when [yaml] is installed)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import Identifier, Instrument, ValidationError
from .sources.base import FetchTarget


@dataclass(frozen=True)
class SyncConfig:
    """Declarative market-data configuration loaded from JSON or YAML."""

    instruments: tuple[Instrument, ...]
    identifiers: tuple[Identifier, ...]
    source_policies: dict[str, list[str]] = field(default_factory=dict)
    targets_by_source: dict[str, tuple[FetchTarget, ...]] = field(default_factory=dict)


def _read_mapping(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise ValidationError(
                "YAML config requires PyYAML; use .json or install `pip install eod-market-data[yaml]`"
            ) from exc
        raw = yaml.safe_load(text) or {}
    else:
        raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValidationError("Configuration root must be a mapping/object")
    return raw


def load_config(path: str | Path) -> SyncConfig:
    """Load instruments, identifiers, source policies, and source targets from JSON or YAML."""
    raw = _read_mapping(Path(path))
    instruments: list[Instrument] = []
    identifiers: list[Identifier] = []
    targets_by_source: dict[str, list[FetchTarget]] = {}

    for row in raw.get("instruments") or []:
        if not isinstance(row, dict):
            raise ValidationError("Each instrument entry must be a mapping")
        meta = dict(row.get("meta") or {})
        if row.get("sources"):
            meta.setdefault("sources", dict(row["sources"]))
            meta.setdefault("tracked", True)
        inst = Instrument(
            instrument_id=str(row["instrument_id"]),
            kind=str(row.get("kind") or "equity"),
            price_unit=str(row.get("price_unit") or "currency"),
            currency=str(row.get("currency") or ""),
            mic=row.get("mic"),
            name=str(row.get("name") or ""),
            meta=meta,
        )
        instruments.append(inst)
        for ident in row.get("identifiers") or []:
            identifiers.append(
                Identifier(
                    instrument_id=inst.instrument_id,
                    scheme=str(ident["scheme"]),
                    value=str(ident["value"]),
                    valid_from=str(ident.get("valid_from") or "1900-01-01"),
                    config=dict(ident.get("config") or {}),
                )
            )
        for src_name, src_spec in (row.get("sources") or {}).items():
            if isinstance(src_spec, str):
                sym, cfg = src_spec, {}
            elif isinstance(src_spec, dict):
                sym = str(src_spec["symbol"])
                cfg = {k: v for k, v in src_spec.items() if k != "symbol"}
            else:
                raise ValidationError(f"Invalid source mapping for {inst.instrument_id}.{src_name}")
            cfg.setdefault("price_unit", inst.price_unit)
            targets_by_source.setdefault(str(src_name), []).append(
                FetchTarget(
                    instrument_id=inst.instrument_id,
                    symbol=sym,
                    mic=inst.mic,
                    currency=inst.currency,
                    config=cfg,
                )
            )

    policies = {str(k): [str(p) for p in v] for k, v in (raw.get("source_policies") or {}).items()}
    return SyncConfig(
        instruments=tuple(instruments),
        identifiers=tuple(identifiers),
        source_policies=policies,
        targets_by_source={k: tuple(v) for k, v in targets_by_source.items()},
    )
