"""Analyze and backfill important parameters in the Submission table.

The script reads the canonical_json attachment first and falls back to the
original ``preset data`` attachment.  It is deliberately dry-run by default;
only ``--apply`` performs Bitable writes.  Values stored in slicer JSON are
usually arrays (one value per filament slot), so the selected slot is recorded
in the report and defaults to slot 0.
"""

from __future__ import annotations

import argparse
import configparser
import json
import logging
from pathlib import Path
from typing import Any

from .config import build_feishu_client
from .services.enrichment import _attachment_list, _preset_data_attachments
from .slicers.contracts import canonical_slicer_id

logger = logging.getLogger(__name__)

TARGET_FIELDS = (
    "fan_cooling", "fan_max", "slow_down", "fan_min", "nozzle_temp",
    "bed_temp", "chamber_temp", "MVS", "flow_ratio",
)

# The first JSON path is authoritative for the field.  The fallback is only
# for documented slicer variants where the primary key is absent.
JSON_MAPPING = {
    "fan_cooling": ("fan_cooling_layer_time",),
    "fan_max": ("fan_max_speed",),
    "slow_down": ("slow_down_layer_time",),
    "fan_min": ("fan_min_speed",),
    "nozzle_temp": ("nozzle_temperature",),
    "bed_temp": ("textured_plate_temp",),
    # Bambu's canonical catalog calls this plural; other JSON slicers use the
    # singular key.  Keep the order explicit because both may exist in future
    # exports.
    "chamber_temp": ("chamber_temperature", "chamber_temperatures"),
    "MVS": ("filament_max_volumetric_speed",),
    "flow_ratio": ("filament_flow_ratio",),
}

PRUSA_MAPPING = {
    "fan_cooling": "fan_below_layer_time",
    "fan_max": "max_fan_speed",
    "slow_down": "slowdown_below_layer_time",
    "fan_min": "min_fan_speed",
    "nozzle_temp": "temperature",
    "bed_temp": "bed_temperature",
    "chamber_temp": "chamber_temperature",
    "MVS": "filament_max_volumetric_speed",
    "flow_ratio": "extrusion_multiplier",
}


def _scalar(value: Any, slot_index: int) -> tuple[Any, dict[str, Any]]:
    if isinstance(value, list):
        meta = {"array_length": len(value), "slot_index": slot_index}
        if slot_index >= len(value):
            return None, {**meta, "missing_slot": True}
        return value[slot_index], meta
    return value, {"array_length": None, "slot_index": None}


def _number(value: Any) -> int | float | None:
    if value in (None, "", []):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def parse_ini(data: bytes) -> dict[str, str]:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    text = data.decode("utf-8-sig", errors="replace")
    parser.read_string("[preset]\n" + text)
    return {key: value.strip().strip('"') for key, value in parser.items("preset")}


def parse_attachment(data: bytes, slicer: str) -> dict[str, Any]:
    if canonical_slicer_id(slicer) == "PrusaSlicer":
        return parse_ini(data)
    value = json.loads(data.decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("preset attachment is not a JSON object")
    return value


def extract_parameters(data: dict[str, Any], slicer: str, slot_index: int = 0) -> tuple[dict[str, Any], dict[str, Any]]:
    slicer_id = canonical_slicer_id(slicer)
    mapping = PRUSA_MAPPING if slicer_id == "PrusaSlicer" else JSON_MAPPING
    values: dict[str, Any] = {}
    evidence: dict[str, Any] = {}
    for target in TARGET_FIELDS:
        paths = (mapping[target],) if isinstance(mapping[target], str) else mapping[target]
        for path in paths:
            if path not in data:
                continue
            raw, meta = _scalar(data[path], slot_index)
            normalized = _number(raw)
            evidence[target] = {"source_path": path, "raw_value": raw, **meta}
            if normalized is not None:
                values[target] = normalized
            break
    return values, evidence


def _attachment_for(record: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    fields = record.get("fields") or {}
    canonical = _attachment_list(fields.get("canonical_json"))
    if canonical:
        return "canonical_json", canonical[0]
    uploaded = _preset_data_attachments(fields)
    if uploaded:
        return "preset data", uploaded[0]
    return None


def analyze_record(client: Any, record: dict[str, Any], *, slot_index: int = 0) -> dict[str, Any]:
    fields = record.get("fields") or {}
    record_id = record.get("record_id") or record.get("id")
    result: dict[str, Any] = {
        "record_id": record_id,
        "submission_id": fields.get("submission_id"),
        "slicer": fields.get("slicer_ref_text") or fields.get("slicer"),
        "status": fields.get("status"),
        "source": None,
        "values": {},
        "evidence": {},
        "missing": [],
        "errors": [],
    }
    selected = _attachment_for(record)
    if not selected:
        result["errors"].append("missing canonical_json and preset data attachment")
        return result
    source, attachment = selected
    result["source"] = source
    try:
        data = client.download_attachment(attachment)
        values, evidence = extract_parameters(data=parse_attachment(data, str(result["slicer"] or "")), slicer=str(result["slicer"] or ""), slot_index=slot_index)
        result["values"] = values
        result["evidence"] = evidence
        result["missing"] = [field for field in TARGET_FIELDS if field not in values]
    except Exception as exc:  # keep one bad historical attachment from stopping the batch
        result["errors"].append(f"{type(exc).__name__}: {exc}")
    return result


def _changed_fields(result: dict[str, Any], *, overwrite: bool) -> dict[str, Any]:
    existing = result.get("existing") or {}
    return {
        field: value for field, value in (result.get("values") or {}).items()
        if overwrite or existing.get(field) in (None, "", [])
    }


def run_backfill(client: Any, *, apply: bool = False, overwrite: bool = False, limit: int | None = None, slicer: str | None = None, record_id: str | None = None, slot_index: int = 0) -> dict[str, Any]:
    records = client.list_records(client.submission_table_id, limit=limit)
    report: dict[str, Any] = {"record_count": len(records), "analyzed": 0, "eligible": 0, "updated": 0, "skipped": 0, "errors": 0, "records": []}
    for record in records:
        native_id = record.get("record_id") or record.get("id")
        if record_id and native_id != record_id:
            continue
        fields = record.get("fields") or {}
        current_slicer = str(fields.get("slicer_ref_text") or fields.get("slicer") or "")
        if slicer and canonical_slicer_id(current_slicer) != canonical_slicer_id(slicer):
            continue
        result = analyze_record(client, record, slot_index=slot_index)
        result["existing"] = {field: fields.get(field) for field in TARGET_FIELDS}
        result["update_fields"] = _changed_fields(result, overwrite=overwrite)
        report["records"].append(result)
        report["analyzed"] += 1
        if result["errors"]:
            report["errors"] += 1
            continue
        if not result["update_fields"]:
            report["skipped"] += 1
            continue
        report["eligible"] += 1
        if apply:
            client.update_submission(native_id, result["update_fields"])
            report["updated"] += 1
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--apply", action="store_true", help="write calculated values to Submission")
    parser.add_argument("--overwrite", action="store_true", help="overwrite non-empty target fields")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--record-id")
    parser.add_argument("--slicer")
    parser.add_argument("--slot-index", type=int, default=0)
    parser.add_argument("--report", type=Path, default=Path("reports/submission_parameter_backfill.json"))
    args = parser.parse_args(argv)
    if args.slot_index < 0:
        parser.error("--slot-index must be >= 0")
    client = build_feishu_client(args.env)
    report = run_backfill(client, apply=args.apply, overwrite=args.overwrite, limit=args.limit, slicer=args.slicer, record_id=args.record_id, slot_index=args.slot_index)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps({
        **{key: report[key] for key in ("record_count", "analyzed", "eligible", "updated", "skipped", "errors")},
        "report": str(args.report),
    }, ensure_ascii=False, indent=2))
    return 0 if report["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
