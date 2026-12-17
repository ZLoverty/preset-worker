import json

from preset_worker.table_parameter_projection import inject_table_parameters
from preset_worker.table_parameter_projection import nozzle_temperature_warnings


def test_projects_lookup_values_into_json_arrays():
    content = json.dumps({
        "name": "old",
        "filament_density": ["1.20", "1.20"],
        "temperature_vitrification": ["50"],
        "nozzle_temperature_range_low": ["190"],
        "nozzle_temperature_range_high": ["230"],
    }).encode()
    fields = {
        "\u5bc6\u5ea6": [{"text": "1.34"}],
        "\u8f6f\u5316\u6e29\u5ea6": [{"text": "59"}],
        "\u6700\u5c0f\u6253\u5370\u6e29\u5ea6": [{"text": "210"}],
        "\u6700\u5927\u6253\u5370\u6e29\u5ea6": [{"text": "230"}],
    }
    projected, changed = inject_table_parameters(content, "BambuStudio", fields)
    value = json.loads(projected)
    assert value["filament_density"] == ["1.34", "1.34"]
    assert value["temperature_vitrification"] == ["59"]
    assert value["nozzle_temperature_range_low"] == ["210"]
    assert value["nozzle_temperature_range_high"] == ["230"]
    assert set(changed) == set(fields)
    assert value["name"] == "old"


def test_uses_first_comma_separated_value_and_skips_missing_values():
    content = b'{"filament_density":["1.20"],"temperature_vitrification":["50"]}'
    projected, changed = inject_table_parameters(content, "BambuStudio", {
        "\u5bc6\u5ea6": [{"text": "1.34, 1.35"}],
        "\u8f6f\u5316\u6e29\u5ea6": [{"text": ""}],
        "\u6700\u5c0f\u6253\u5370\u6e29\u5ea6": [],
        "\u6700\u5927\u6253\u5370\u6e29\u5ea6": [{"text": "230，240"}],
    })
    value = json.loads(projected)
    assert value["filament_density"] == ["1.34"]
    assert value["temperature_vitrification"] == ["50"]
    assert value["nozzle_temperature_range_high"] == ["230"]
    assert "nozzle_temperature_range_low" not in value
    assert set(changed) == {"\u5bc6\u5ea6", "\u6700\u5927\u6253\u5370\u6e29\u5ea6"}


def test_warns_when_uploaded_nozzle_temperature_is_outside_range():
    warnings = nozzle_temperature_warnings(
        b'{"nozzle_temperature":["210", "250"]}',
        "BambuStudio",
        {"\u6700\u5c0f\u6253\u5370\u6e29\u5ea6": [{"text": "210"}], "\u6700\u5927\u6253\u5370\u6e29\u5ea6": [{"text": "230"}]},
    )
    assert warnings == ["nozzle_temperature 250 超出推荐打印温度范围 [210, 230]"]


def test_missing_recommended_range_does_not_warn():
    from preset_worker.table_parameter_projection import nozzle_temperature_warnings

    assert nozzle_temperature_warnings(
        b'{"nozzle_temperature":["250"]}', "BambuStudio", {}
    ) == []


def test_projects_density_only_into_prusa_ini():
    content = b"filament_density = 1.20\ntemperature = 210\n"
    projected, changed = inject_table_parameters(
        content,
        "PrusaSlicer",
        {"\u5bc6\u5ea6": [{"text": "1.34"}], "\u8f6f\u5316\u6e29\u5ea6": [{"text": "59"}]},
    )
    text = projected.decode()
    assert "filament_density = 1.34" in text
    assert "temperature_vitrification" not in text
    assert changed == ("\u5bc6\u5ea6",)
