"""Extract important native parameters from downloaded canonical presets."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from preset_worker.slicers.contracts import canonical_slicer_id


KEY_PARAMETER_PATHS = {
    "nozzle_temperature": {
        "default": "nozzle_temperature",
        "PrusaSlicer": "temperature",
    },
    "filament_max_volumetric_speed": {
        "default": "filament_max_volumetric_speed",
        "PrusaSlicer": "filament_max_volumetric_speed",
    },
    "filament_flow_ratio": {
        "default": "filament_flow_ratio",
        "PrusaSlicer": "extrusion_multiplier",
    },
}


def parse_ini(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def load_parameters(path: Path, slicer: str) -> dict[str, object]:
    if canonical_slicer_id(slicer) == "PrusaSlicer":
        return parse_ini(path)
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("canonical preset must be a JSON object")
    return value


def extract(parameters: dict[str, object], slicer: str) -> tuple[dict[str, object], list[str]]:
    slicer_id = canonical_slicer_id(slicer)
    result: dict[str, object] = {}
    missing: list[str] = []
    for parameter_id, paths in KEY_PARAMETER_PATHS.items():
        native_path = paths.get(slicer_id, paths["default"])
        if native_path in parameters:
            value = parameters[native_path]
            if isinstance(value, list):
                if not value:
                    missing.append(parameter_id)
                    continue
                value = value[0]
            result[parameter_id] = value
        else:
            missing.append(parameter_id)
    return result, missing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        type=Path,
        default=Path("downloads/canonical_json_by_pi_code_latest_redownload"),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("downloads/important_parameters_by_pi_code.json"),
    )
    args = parser.parse_args()

    manifest_path = args.input / "manifest.json"
    if not manifest_path.exists():
        raise RuntimeError(f"manifest.json not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))

    presets: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    for item in manifest:
        source = Path(str(item["path"]))
        if not source.is_absolute():
            source = Path.cwd() / source
        try:
            all_parameters = load_parameters(source, str(item.get("slicer", "")))
            important, missing = extract(all_parameters, str(item.get("slicer", "")))
        except (OSError, ValueError, json.JSONDecodeError, KeyError) as exc:
            errors.append({"path": str(source), "error": str(exc)})
            continue
        presets.append(
            {
                "pi_code": item.get("pi_code", ""),
                "preset_key": item.get("preset_key", ""),
                "printer": item.get("printer", ""),
                "slicer": item.get("slicer", ""),
                "version_record_id": item.get("version_record_id", ""),
                "source_file": str(source),
                "parameters": important,
                "missing_important_parameters": missing,
            }
        )

    grouped: dict[str, list[dict[str, object]]] = {}
    for preset in presets:
        grouped.setdefault(str(preset["pi_code"]), []).append(preset)
    output = {
        "source": str(args.input),
        "preset_count": len(presets),
        "pi_code_count": len(grouped),
        "error_count": len(errors),
        "presets_by_pi_code": grouped,
        "errors": errors,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(args.output), "preset_count": len(presets), "pi_code_count": len(grouped), "error_count": len(errors)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
