"""Project authoritative Submission lookup values into canonical artifacts."""

from __future__ import annotations

import json
import re
from typing import Any

from .slicers.contracts import canonical_slicer_id


TABLE_TO_JSON = {
    "\u5bc6\u5ea6": "filament_density",
    "\u8f6f\u5316\u6e29\u5ea6": "temperature_vitrification",
    "\u6700\u5c0f\u6253\u5370\u6e29\u5ea6": "nozzle_temperature_range_low",
    "\u6700\u5927\u6253\u5370\u6e29\u5ea6": "nozzle_temperature_range_high",
}

PRUSA_TABLE_TO_INI = {"\u5bc6\u5ea6": "filament_density"}
_ASSIGNMENT = re.compile(r"^(?P<indent>\s*)(?P<key>[^=]+?)\s*=.*$")


def _lookup_text(value: Any) -> str | None:
    if isinstance(value, list):
        return _lookup_text(value[0]) if value else None
    if isinstance(value, dict):
        for key in ("text", "value", "name"):
            if value.get(key) not in (None, ""):
                return str(value[key]).strip()
        return None
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    # Lookup cells may contain a comma-separated list such as ``25, 30``.
    # The table contract intentionally uses the first numeric value only.
    text = text.replace("，", ",").split(",", 1)[0].strip()
    return text or None


def _json_cell(existing: Any, value: str) -> Any:
    if isinstance(existing, list):
        return [value] * len(existing) if existing else [value]
    return [value]


def _numbers(value: Any) -> list[float]:
    values = value if isinstance(value, list) else [value]
    result: list[float] = []
    for item in values:
        text = _lookup_text(item)
        if text is None:
            continue
        try:
            result.append(float(text))
        except ValueError:
            continue
    return result


def nozzle_temperature_warnings(content: bytes, slicer: str, fields: dict[str, Any]) -> list[str]:
    """Return non-blocking warnings for temperatures outside table limits."""
    minimum_text = _lookup_text(fields.get("\u6700\u5c0f\u6253\u5370\u6e29\u5ea6"))
    maximum_text = _lookup_text(fields.get("\u6700\u5927\u6253\u5370\u6e29\u5ea6"))
    if minimum_text is None or maximum_text is None:
        return []
    try:
        minimum = float(minimum_text)
        maximum = float(maximum_text)
    except ValueError:
        return []
    try:
        if canonical_slicer_id(slicer) == "PrusaSlicer":
            text = content.decode("utf-8-sig")
            source_value = next(
                (line.split("=", 1)[1].strip() for line in text.splitlines()
                 if "=" in line and line.split("=", 1)[0].strip() == "temperature"),
                None,
            )
            temperatures = _numbers(source_value)
        else:
            document = json.loads(content.decode("utf-8-sig"))
            temperatures = _numbers(document.get("nozzle_temperature")) if isinstance(document, dict) else []
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    out_of_range = [value for value in temperatures if value < minimum or value > maximum]
    if not out_of_range:
        return []
    values = ", ".join(str(int(value)) if value.is_integer() else str(value) for value in out_of_range)
    return [
        f"nozzle_temperature {values} 超出推荐打印温度范围 [{minimum_text}, {maximum_text}]"
    ]


def _inject_json(content: bytes, fields: dict[str, Any]) -> tuple[bytes, list[str]]:
    document = json.loads(content.decode("utf-8-sig"))
    if not isinstance(document, dict):
        raise ValueError("canonical JSON must be an object")
    changed: list[str] = []
    for table_field, json_field in TABLE_TO_JSON.items():
        value = _lookup_text(fields.get(table_field))
        if value is None:
            continue
        projected = _json_cell(document.get(json_field), value)
        if document.get(json_field) != projected:
            document[json_field] = projected
            changed.append(table_field)
    return json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8"), changed


def _inject_prusa(content: bytes, fields: dict[str, Any]) -> tuple[bytes, list[str]]:
    text = content.decode("utf-8-sig")
    lines = text.splitlines()
    changed: list[str] = []
    replaced: set[str] = set()
    for index, line in enumerate(lines):
        match = _ASSIGNMENT.match(line)
        if not match:
            continue
        ini_key = match.group("key").strip()
        table_field = next((key for key, value in PRUSA_TABLE_TO_INI.items() if value == ini_key), None)
        if table_field is None:
            continue
        value = _lookup_text(fields.get(table_field))
        if value is None:
            continue
        lines[index] = f"{match.group('indent')}{ini_key} = {value}"
        replaced.add(table_field)
        changed.append(table_field)
    for table_field, ini_key in PRUSA_TABLE_TO_INI.items():
        if table_field in replaced:
            continue
        value = _lookup_text(fields.get(table_field))
        if value is not None:
            lines.append(f"{ini_key} = {value}")
            changed.append(table_field)
    return ("\n".join(lines) + "\n").encode("utf-8"), changed


def inject_table_parameters(content: bytes, slicer: str, fields: dict[str, Any]) -> tuple[bytes, tuple[str, ...]]:
    """Return canonical content with table lookup values projected into it."""
    slicer_id = canonical_slicer_id(slicer)
    if slicer_id not in {
        "BambuStudio", "OrcaSlicer", "SnapmakerOrcaSlicer", "CrealityPrint",
        "ElegooSlicer", "FlashStudio", "PrusaSlicer",
    }:
        return content, ()
    if not any(_lookup_text(fields.get(key)) is not None for key in TABLE_TO_JSON):
        return content, ()
    if slicer_id == "PrusaSlicer":
        projected, changed = _inject_prusa(content, fields)
    else:
        projected, changed = _inject_json(content, fields)
    return projected, tuple(dict.fromkeys(changed))
