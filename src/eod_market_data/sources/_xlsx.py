"""Shared stdlib-only safe XLSX zip/XML reader (bounded decompression, rels resolution, XXE guard)."""

from __future__ import annotations

import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib

from ..models import ProviderSchemaError

_XLSX_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_CELL_COLUMN_RE = re.compile(r"[A-Z]{1,3}")


def parse_safe_xml(data: bytes) -> ET.Element:
    """Parse bounded XML while rejecting DOCTYPE/ENTITY declarations (XXE/billion-laughs guard)."""
    head = data[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ProviderSchemaError("Rejected XML containing DOCTYPE or ENTITY declaration")
    try:
        return ET.fromstring(data)  # noqa: S314
    except ET.ParseError as exc:
        raise ProviderSchemaError(f"Malformed XLSX XML: {exc}") from exc


def _read_zip_member(zf: zipfile.ZipFile, name: str, max_xml_bytes: int) -> bytes:
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise ProviderSchemaError(f"XLSX missing member {name!r}") from exc
    if info.file_size > max_xml_bytes:
        raise ProviderSchemaError(f"XLSX member {name!r} exceeds {max_xml_bytes} bytes")
    try:
        with zf.open(info) as handle:
            data = handle.read(max_xml_bytes + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise ProviderSchemaError(f"Corrupt XLSX member {name!r}: {exc}") from exc
    if len(data) > max_xml_bytes:
        raise ProviderSchemaError(f"XLSX member {name!r} uncompressed payload exceeds cap")
    return data


def _normalize_sheet_target(target: str) -> str:
    cleaned = target.strip().replace("\\", "/")
    if not cleaned:
        raise ProviderSchemaError("Empty XLSX worksheet relationship target")
    if cleaned.startswith("/"):
        norm = posixpath.normpath(cleaned.lstrip("/"))
    else:
        norm = posixpath.normpath(posixpath.join("xl", cleaned))
    if norm.startswith("..") or norm.startswith("/"):
        raise ProviderSchemaError(f"Invalid XLSX worksheet relationship target: {target!r}")
    return norm


def _resolve_sheet_path(
    zf: zipfile.ZipFile,
    sheet_el: ET.Element,
    sheet_idx: int,
    max_xml_bytes: int,
) -> str:
    r_id = sheet_el.attrib.get(_REL_ATTR)
    rels_name = "xl/_rels/workbook.xml.rels"
    if r_id and rels_name in zf.namelist():
        rels_xml = parse_safe_xml(_read_zip_member(zf, rels_name, max_xml_bytes))
        for rel in rels_xml:
            if rel.tag.endswith("Relationship") and rel.attrib.get("Id") == r_id:
                return _normalize_sheet_target(rel.attrib.get("Target", ""))
        raise ProviderSchemaError(f"XLSX workbook.xml.rels missing relationship {r_id!r}")
    return f"xl/worksheets/sheet{sheet_idx}.xml"


def _cell_value(c_el: ET.Element, shared: list[str]) -> str | None:
    v_el = c_el.find("m:v", _XLSX_NS)
    if v_el is None or v_el.text is None:
        return None
    if c_el.attrib.get("t") == "s":
        try:
            idx = int(v_el.text)
        except ValueError as exc:
            raise ProviderSchemaError(f"Invalid XLSX shared string index: {v_el.text!r}") from exc
        if not (0 <= idx < len(shared)):
            raise ProviderSchemaError(f"XLSX shared string index out of range: {idx} (table size {len(shared)})")
        return shared[idx]
    return v_el.text


def _load_sheet_xml(
    xlsx_bytes: bytes,
    sheet_name: str,
    *,
    max_xml_bytes: int = 16 * 1024 * 1024,
) -> tuple[ET.Element, list[str]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(xlsx_bytes))
    except zipfile.BadZipFile as exc:
        raise ProviderSchemaError(f"Invalid XLSX archive: {exc}") from exc

    with zf:
        wb = parse_safe_xml(_read_zip_member(zf, "xl/workbook.xml", max_xml_bytes))
        target_name = sheet_name.strip().lower()
        sheet_el: ET.Element | None = None
        sheet_idx = 0
        for idx, sh in enumerate(wb.findall(".//m:sheet", _XLSX_NS), 1):
            if (sh.attrib.get("name") or "").strip().lower() == target_name:
                sheet_el = sh
                sheet_idx = idx
                break
        if sheet_el is None:
            raise ProviderSchemaError(f"XLSX missing sheet {sheet_name!r}")

        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst = parse_safe_xml(_read_zip_member(zf, "xl/sharedStrings.xml", max_xml_bytes))
            shared = [
                "".join(t.text or "" for t in si.findall(".//m:t", _XLSX_NS)) for si in sst.findall(".//m:si", _XLSX_NS)
            ]

        sheet_path = _resolve_sheet_path(zf, sheet_el, sheet_idx, max_xml_bytes)
        sh_xml = parse_safe_xml(_read_zip_member(zf, sheet_path, max_xml_bytes))
        return sh_xml, shared


def read_xlsx_sheet_rows(
    xlsx_bytes: bytes,
    sheet_name: str,
    *,
    max_xml_bytes: int = 16 * 1024 * 1024,
) -> list[list[str]]:
    """Read an XLSX worksheet into dense row lists (padding skipped sparse columns with '')."""
    sh_xml, shared = _load_sheet_xml(xlsx_bytes, sheet_name, max_xml_bytes=max_xml_bytes)
    rows: list[list[str]] = []
    for row_el in sh_xml.findall(".//m:row", _XLSX_NS):
        cells: list[str] = []
        for c_el in row_el.findall("m:c", _XLSX_NS):
            # Blank cells may be left out, so the reference ("C7") decides the column, not the order.
            ref = _CELL_COLUMN_RE.match(c_el.attrib.get("r", ""))
            if ref is not None:
                column = 0
                for letter in ref.group():
                    column = column * 26 + ord(letter) - 64
                cells.extend([""] * (column - 1 - len(cells)))
            val = _cell_value(c_el, shared)
            cells.append("" if val is None else val)
        if any(cells):
            rows.append(cells)
    return rows


def read_xlsx_sheet_maps(
    xlsx_bytes: bytes,
    sheet_name: str,
    *,
    max_xml_bytes: int = 16 * 1024 * 1024,
) -> list[dict[str, str]]:
    """Read an XLSX worksheet into per-row sparse column-letter maps (e.g. {'A': '2026M10', 'BR': '4105.0'})."""
    sh_xml, shared = _load_sheet_xml(xlsx_bytes, sheet_name, max_xml_bytes=max_xml_bytes)
    out_rows: list[dict[str, str]] = []
    for row_el in sh_xml.findall(".//m:row", _XLSX_NS):
        row_map: dict[str, str] = {}
        for c_el in row_el.findall("m:c", _XLSX_NS):
            col = "".join(ch for ch in c_el.attrib.get("r", "") if ch.isalpha())
            if not col:
                continue
            val = _cell_value(c_el, shared)
            if val is not None:
                row_map[col] = val
        out_rows.append(row_map)
    return out_rows
