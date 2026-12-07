"""Synchronize the PI Code x Printer CoverageTarget matrix."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable


MIN_IMPORTANCE = 0
MAX_SOURCE_IMPORTANCE = 5
MAX_COVERAGE_IMPORTANCE = MAX_SOURCE_IMPORTANCE * 2


@dataclass(frozen=True)
class CoverageFieldConfig:
    pi_identity: str = "PI Code"
    pi_enabled: str = "enabled"
    pi_importance: str = "Importance"
    printer_identity: str = "all_printers"
    printer_enabled: str = "enabled"
    printer_importance: str = "Importance"
    coverage_key: str = "coverage_key"
    coverage_pi: str = "pi_code"
    coverage_printer: str = "printer"
    coverage_importance: str = "importance"
    coverage_active: str = "active"


@dataclass(frozen=True)
class CoverageTableConfig:
    pi_table_id: str
    printer_table_id: str
    coverage_table_id: str
    fields: CoverageFieldConfig = field(default_factory=CoverageFieldConfig)
    importance_managed: bool = True

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "CoverageTableConfig":
        names = (
            "FEISHU_PI_CODE_TABLE_ID",
            "FEISHU_PRINTER_TABLE_ID",
            "FEISHU_COVERAGE_TARGET_TABLE_ID",
        )
        missing = [name for name in names if not env.get(name)]
        if missing:
            raise ValueError(f"Missing .env values: {', '.join(missing)}")
        fields = CoverageFieldConfig(
            pi_identity=env.get("FEISHU_PI_CODE_FIELD", "PI Code"),
            pi_enabled=env.get("FEISHU_PI_CODE_ENABLED_FIELD", "enabled"),
            pi_importance=env.get("FEISHU_PI_CODE_IMPORTANCE_FIELD", "Importance"),
            printer_identity=env.get("FEISHU_PRINTER_FIELD", "all_printers"),
            printer_enabled=env.get("FEISHU_PRINTER_ENABLED_FIELD", "enabled"),
            printer_importance=env.get("FEISHU_PRINTER_IMPORTANCE_FIELD", "Importance"),
            coverage_key=env.get("FEISHU_COVERAGE_KEY_FIELD", "coverage_key"),
            coverage_pi=env.get("FEISHU_COVERAGE_PI_FIELD", "pi_code"),
            coverage_printer=env.get("FEISHU_COVERAGE_PRINTER_FIELD", "printer"),
            coverage_importance=env.get("FEISHU_COVERAGE_IMPORTANCE_FIELD", "importance"),
            coverage_active=env.get("FEISHU_COVERAGE_ACTIVE_FIELD", "active"),
        )
        return cls(env[names[0]], env[names[1]], env[names[2]], fields)


@dataclass(frozen=True)
class SourceRecord:
    identity: str
    record_id: str
    importance: int | None
    enabled: bool


@dataclass(frozen=True)
class CoveragePlan:
    key: str
    pi: SourceRecord
    printer: SourceRecord
    importance: int | None
    active: bool


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value).strip()
    if isinstance(value, list):
        return _text(value[0]) if value else ""
    if isinstance(value, dict):
        return _text(value.get("text") or value.get("name") or value.get("value"))
    return ""


def _record_id(record: dict[str, Any]) -> str:
    return str(record.get("record_id") or record.get("id") or "").strip()


def _importance(value: Any, label: str, errors: list[str]) -> int | None:
    raw = _text(value)
    if raw == "":
        return None
    if isinstance(value, bool) or not raw.isdigit() or not MIN_IMPORTANCE <= int(raw) <= MAX_SOURCE_IMPORTANCE:
        errors.append(
            f"{label}: importance must be integer {MIN_IMPORTANCE}-{MAX_SOURCE_IMPORTANCE}, got {value!r}"
        )
        return None
    return int(raw)


def _enabled(value: Any, label: str, errors: list[str]) -> bool | None:
    raw = _text(value).casefold()
    if raw in {"active", "enabled", "true", "1", "yes"}:
        return True
    if raw in {"inactive", "disabled", "false", "0", "no", "potential", "eol complete", "eol in progress"}:
        return False
    errors.append(f"{label}: unsupported enabled value {value!r}")
    return None


def _source_records(
    records: Iterable[dict[str, Any]],
    *,
    identity_field: str,
    importance_field: str,
    enabled_field: str,
    label: str,
    errors: list[str],
) -> list[SourceRecord]:
    result: list[SourceRecord] = []
    seen: dict[str, str] = {}
    for index, record in enumerate(records):
        fields = record.get("fields") or {}
        prefix = f"{label}[{index}]"
        # Filter by enabled before validating the other source fields. Disabled
        # source rows are intentionally outside the synchronization input.
        enabled = True if not enabled_field else _enabled(fields.get(enabled_field), f"{prefix}", errors)
        if enabled is None or not enabled:
            continue
        identity = _text(fields.get(identity_field))
        record_id = _record_id(record)
        if not identity:
            errors.append(f"{prefix}: missing identity field {identity_field!r}")
            continue
        if not record_id:
            errors.append(f"{prefix} {identity!r}: missing record_id")
            continue
        identity_key = identity.casefold()
        if identity_key in seen:
            errors.append(f"duplicate {label} identity {identity!r}: records {seen[identity_key]} and {record_id}")
            continue
        seen[identity_key] = record_id
        importance = _importance(fields.get(importance_field), f"{prefix} {identity!r}", errors)
        result.append(SourceRecord(identity, record_id, importance, enabled))
    return result


def _coverage_fields(plan: CoveragePlan, config: CoverageFieldConfig, *, include_importance: bool = True) -> dict[str, Any]:
    values = {
        # Bitable link fields accept the associated record IDs directly.
        config.coverage_pi: [plan.pi.record_id],
        config.coverage_printer: [plan.printer.record_id],
    }
    return values


def _relation_ids(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value.strip()} if value.strip() else set()
    if isinstance(value, list):
        result: set[str] = set()
        for item in value:
            result.update(_relation_ids(item))
        return result
    if isinstance(value, dict):
        return _relation_ids(value.get("record_ids") or value.get("record_id") or value.get("id"))
    return set()


def _managed_equal(name: str, current: Any, desired: Any, fields: CoverageFieldConfig) -> bool:
    if name in {fields.coverage_pi, fields.coverage_printer}:
        return _relation_ids(current) == _relation_ids(desired)
    if name == fields.coverage_key:
        return _text(current) == _text(desired)
    if name == fields.coverage_importance:
        return _text(current) == str(desired)
    if name == fields.coverage_active:
        return _is_active(current) == bool(desired)
    return current == desired


def build_plan(
    pi_records: list[dict[str, Any]],
    printer_records: list[dict[str, Any]],
    coverage_records: list[dict[str, Any]],
    config: CoverageTableConfig,
    *,
    field_names: set[str] | None = None,
) -> tuple[list[CoveragePlan], dict[str, dict[str, Any]], list[str], int, int, int]:
    errors: list[str] = []
    fields = config.fields
    if field_names is not None:
        required = {fields.coverage_pi, fields.coverage_printer}
        missing = sorted(required - field_names)
        if missing:
            errors.append(f"CoverageTarget missing required fields: {', '.join(missing)}")

    pis = _source_records(pi_records, identity_field=fields.pi_identity, importance_field=fields.pi_importance, enabled_field=fields.pi_enabled, label="PI Code", errors=errors)
    printers = _source_records(printer_records, identity_field=fields.printer_identity, importance_field=fields.printer_importance, enabled_field=fields.printer_enabled, label="Printer", errors=errors)
    plans = [
        CoveragePlan(
            key=f"{pi.identity}@{printer.identity}",
            pi=pi,
            printer=printer,
            importance=(
                pi.importance + printer.importance
                if pi.importance is not None and printer.importance is not None
                else None
            ),
            active=pi.enabled and printer.enabled,
        )
        for pi in pis
        for printer in printers
    ]

    pi_by_id = {item.record_id: item for item in pis}
    printer_by_id = {item.record_id: item for item in printers}
    existing: dict[str, dict[str, Any]] = {}
    missing_key_count = 0
    orphan_count = 0
    for index, record in enumerate(coverage_records):
        record_id = _record_id(record)
        record_fields = record.get("fields") or {}
        key = _text(record_fields.get(fields.coverage_key))
        if not key:
            # Empty scaffolding rows cannot match a coverage key. Preserve
            # them, but do not let them block generation of the real matrix.
            pi_ids = _relation_ids(record_fields.get(fields.coverage_pi))
            printer_ids = _relation_ids(record_fields.get(fields.coverage_printer))
            if not pi_ids and not printer_ids:
                orphan_count += 1
                continue
            if len(pi_ids) == 1 and len(printer_ids) == 1 and next(iter(pi_ids)) in pi_by_id and next(iter(printer_ids)) in printer_by_id:
                key = f"{pi_by_id[next(iter(pi_ids))].identity}@{printer_by_id[next(iter(printer_ids))].identity}"
            else:
                missing_key_count += 1
                continue
        key_norm = key.casefold()
        if key_norm in existing:
            errors.append(f"duplicate CoverageTarget key {key!r}: records {_record_id(existing[key_norm])} and {record_id}")
            continue
        existing[key_norm] = record
    if missing_key_count:
        errors.append(f"CoverageTarget records missing {fields.coverage_key!r}: {missing_key_count}")
    return plans, existing, errors, sum(item.enabled for item in pis), sum(item.enabled for item in printers), orphan_count


def _is_active(value: Any) -> bool:
    return _text(value).casefold() in {"true", "1", "yes", "active"}


def summarize(plans: list[CoveragePlan], existing: dict[str, dict[str, Any]], config: CoverageTableConfig, errors: list[str], enabled_pi_codes: int, enabled_printers: int, orphan_count: int = 0) -> dict[str, Any]:
    fields = config.fields
    to_create = to_update = to_deactivate = unchanged = 0
    importance_distribution = {str(value): 0 for value in range(MAX_COVERAGE_IMPORTANCE + 1)}
    importance_distribution["null"] = 0
    for plan in plans:
        importance_distribution["null" if plan.importance is None else str(plan.importance)] += 1
        current_record = existing.get(plan.key.casefold())
        if current_record is None:
            to_create += 1
            continue
        desired = _coverage_fields(plan, fields, include_importance=config.importance_managed)
        current = current_record.get("fields") or {}
        if any(not _managed_equal(name, current.get(name), value, fields) for name, value in desired.items()):
            to_update += 1
        else:
            unchanged += 1
    return {
        "enabled_pi_codes": enabled_pi_codes,
        "enabled_printers": enabled_printers,
        "expected_active_combination_count": sum(plan.active for plan in plans),
        "records_to_create": to_create,
        "records_to_update": to_update,
        "records_to_deactivate": 0,
        "unchanged_records": unchanged,
        "orphan_coverage_records": orphan_count,
        "importance_distribution": importance_distribution,
        "validation_errors": errors,
    }


def _pending_writes(plans: list[CoveragePlan], existing: dict[str, dict[str, Any]], config: CoverageTableConfig) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    fields = config.fields
    create_records = [_coverage_fields(plan, fields, include_importance=config.importance_managed) for plan in plans if plan.key.casefold() not in existing]
    update_records: list[dict[str, Any]] = []
    for plan in plans:
        record = existing.get(plan.key.casefold())
        if record is None:
            continue
        desired = _coverage_fields(plan, fields, include_importance=config.importance_managed)
        current = record.get("fields") or {}
        changed = {name: value for name, value in desired.items() if not _managed_equal(name, current.get(name), value, fields)}
        if changed:
            update_records.append({"record_id": _record_id(record), "fields": changed})
    return create_records, update_records


def _records_to_delete(
    coverage_records: list[dict[str, Any]],
    plans: list[CoveragePlan],
    existing: dict[str, dict[str, Any]],
) -> list[str]:
    """Return CoverageTarget records outside the current source matrix."""
    desired_keys = {plan.key.casefold() for plan in plans}
    existing_ids = {_record_id(record) for record in existing.values() if _record_id(record)}
    delete_ids = {
        _record_id(record)
        for key, record in existing.items()
        if key not in desired_keys and _record_id(record)
    }
    # build_plan intentionally excludes empty/malformed-key scaffolding rows;
    # those rows are also outside the desired matrix and should be removed.
    delete_ids.update(
        _record_id(record)
        for record in coverage_records
        if _record_id(record) and _record_id(record) not in existing_ids
    )
    return sorted(delete_ids)


def synchronize(
    client: Any,
    config: CoverageTableConfig,
    *,
    dry_run: bool,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    def report(message: str) -> None:
        if progress is not None:
            progress(message)

    try:
        pi_records = client.list_records(config.pi_table_id)
        printer_records = client.list_records(config.printer_table_id)
        coverage_records = client.list_records(config.coverage_table_id)
        field_items = client.list_fields(config.coverage_table_id)
        field_names = {str(item.get("field_name")) for item in field_items}
        report(
            f"已读取源表：PI Code={len(pi_records)}，Printer={len(printer_records)}，CoverageTarget={len(coverage_records)}"
        )
    except Exception as exc:
        return {
            "enabled_pi_codes": 0,
            "enabled_printers": 0,
            "expected_active_combination_count": 0,
            "records_to_create": 0,
            "records_to_update": 0,
            "records_to_deactivate": 0,
            "records_to_delete": 0,
            "unchanged_records": 0,
            "importance_distribution": {
                **{str(value): 0 for value in range(MAX_COVERAGE_IMPORTANCE + 1)},
                "null": 0,
            },
            "validation_errors": [f"source read failed; no writes or deactivation allowed: {exc}"],
        }
    schema_errors = []
    plans, existing, errors, enabled_pi_codes, enabled_printers, orphan_count = build_plan(pi_records, printer_records, coverage_records, config, field_names=field_names)
    errors.extend(schema_errors)
    summary = summarize(plans, existing, config, errors, enabled_pi_codes, enabled_printers, orphan_count)
    delete_record_ids = _records_to_delete(coverage_records, plans, existing)
    summary["records_to_delete"] = len(delete_record_ids)
    report(
        "同步计划：创建={records_to_create}，更新={records_to_update}，删除={records_to_delete}".format(**summary)
    )
    if dry_run or errors:
        return summary

    create_records, update_records = _pending_writes(plans, existing, config)
    try:
        if create_records:
            report(f"正在创建 {len(create_records)} 条 CoverageTarget...")
            client.batch_create_records(config.coverage_table_id, create_records)
        if update_records:
            report(f"正在更新 {len(update_records)} 条 CoverageTarget...")
            client.batch_update_records(config.coverage_table_id, update_records)
        if delete_record_ids:
            report(f"正在删除 {len(delete_record_ids)} 条多余 CoverageTarget...")
            client.batch_delete_records(config.coverage_table_id, delete_record_ids)
    except Exception as exc:
        # A batch endpoint may have committed part of a request before the
        # client observed an error. Re-read CoverageTarget and retry only the
        # still-missing/changed records, preventing duplicate creation.
        try:
            refreshed = client.list_records(config.coverage_table_id)
            refreshed_fields = {str(item.get("field_name")) for item in client.list_fields(config.coverage_table_id)}
            refreshed_plans, refreshed_existing, refreshed_errors, _, _, _ = build_plan(
                pi_records, printer_records, refreshed, config, field_names=refreshed_fields
            )
            if refreshed_errors:
                raise RuntimeError("; ".join(refreshed_errors))
            retry_create, retry_update = _pending_writes(refreshed_plans, refreshed_existing, config)
            if retry_create:
                client.batch_create_records(config.coverage_table_id, retry_create)
            if retry_update:
                client.batch_update_records(config.coverage_table_id, retry_update)
            retry_delete = _records_to_delete(refreshed, refreshed_plans, refreshed_existing)
            if retry_delete:
                report(f"正在重试删除 {len(retry_delete)} 条多余 CoverageTarget...")
                client.batch_delete_records(config.coverage_table_id, retry_delete)
            summary["recovered_after_partial_failure"] = True
            summary["applied"] = True
        except Exception as recovery_exc:
            summary["validation_errors"].append(f"write partially failed; recovery also failed: {exc}; {recovery_exc}")
        return summary
    summary["applied"] = True
    report("CoverageTarget 同步完成")
    return summary
