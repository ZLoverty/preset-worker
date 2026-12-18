import json

from preset_worker.backfill_submission_parameters import extract_parameters, parse_attachment, run_backfill


def test_extracts_json_mapping_and_slot_zero():
    data = {
        "fan_cooling_layer_time": ["40"],
        "fan_max_speed": ["80"],
        "slow_down_layer_time": ["8"],
        "fan_min_speed": ["20"],
        "nozzle_temperature": ["230", "220"],
        "textured_plate_temp": ["55"],
        "chamber_temperature": ["0"],
        "filament_max_volumetric_speed": ["12"],
        "filament_flow_ratio": ["0.98"],
    }
    values, evidence = extract_parameters(data, "BambuStudio")
    assert values == {
        "fan_cooling": 40, "fan_max": 80, "slow_down": 8, "fan_min": 20,
        "nozzle_temp": 230, "bed_temp": 55, "chamber_temp": 0,
        "MVS": 12, "flow_ratio": 0.98,
    }
    assert evidence["nozzle_temp"]["array_length"] == 2


def test_extracts_bambu_plural_chamber_temperature():
    values, evidence = extract_parameters({"chamber_temperatures": ["0"]}, "BambuStudio")
    assert values["chamber_temp"] == 0
    assert evidence["chamber_temp"]["source_path"] == "chamber_temperatures"


def test_extracts_prusa_mapping():
    values, evidence = extract_parameters({
        "fan_below_layer_time": "100", "max_fan_speed": "90",
        "slowdown_below_layer_time": "15", "min_fan_speed": "20",
        "temperature": "210", "bed_temperature": "60",
        "chamber_temperature": "20", "filament_max_volumetric_speed": "8",
        "extrusion_multiplier": "1.02",
    }, "PrusaSlicer")
    assert values["nozzle_temp"] == 210
    assert values["bed_temp"] == 60
    assert values["MVS"] == 8
    assert values["flow_ratio"] == 1.02
    assert evidence["flow_ratio"]["source_path"] == "extrusion_multiplier"


def test_parse_attachment_supports_ini():
    assert parse_attachment(b'temperature = "210"\n', "PrusaSlicer")["temperature"] == "210"


class FakeClient:
    submission_table_id = "submission"

    def __init__(self):
        self.updates = []
        self.records = [{
            "record_id": "rec1",
            "fields": {
                "submission_id": "S1", "slicer_ref_text": "BambuStudio",
                "canonical_json": [{"file_token": "f1"}],
                "preset data": [],
            },
        }]

    def list_records(self, _table, *, limit=None):
        return self.records[:limit] if limit else self.records

    def download_attachment(self, _attachment):
        return json.dumps({
            "fan_cooling_layer_time": ["40"], "fan_max_speed": ["80"],
            "slow_down_layer_time": ["8"], "fan_min_speed": ["20"],
            "nozzle_temperature": ["230"], "textured_plate_temp": ["55"],
            "chamber_temperature": ["0"], "filament_max_volumetric_speed": ["12"],
            "filament_flow_ratio": ["0.98"],
        }).encode()

    def update_submission(self, record_id, fields):
        self.updates.append((record_id, fields))


def test_run_is_dry_by_default_and_applies_only_with_flag():
    client = FakeClient()
    report = run_backfill(client)
    assert report["eligible"] == 1
    assert report["updated"] == 0
    assert client.updates == []
    report = run_backfill(client, apply=True)
    assert report["updated"] == 1
    assert client.updates[0][0] == "rec1"
