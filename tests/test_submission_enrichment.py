import json
import unittest

from preset_worker.services.enrichment import (
    CandidateFailure,
    FeishuClient,
    SubmissionEnrichment,
    UnsupportedSlicerError,
    ValidationFailure,
)
from preset_worker.slicers.bambu_studio import calculate_diff
from preset_worker.services.preview import PreviewService


class FakeClient:
    submission_table_id = "submission"
    preset_table_id = "preset"
    version_table_id = "version"

    def __init__(self, uploaded):
        self.submission = {
            "record_id": "record-1",
            "fields": {
                "submission_id": "S123",
                "status": "VALIDATING",
                "pi_code": [{"text": "L2002CF"}],
                "printer": [{"text": "BBL P2S"}],
                "slicer": [{"text": "BambuStudio"}],
                "method_version": "2.1",
                "preset_key": "L2002CF | BBL P2S | BambuStudio",
                "preset data": [{"file_token": "uploaded"}],
            },
        }
        self.files = {"uploaded": json.dumps(uploaded).encode() if isinstance(uploaded, dict) else uploaded}
        self.presets = []
        self.versions = []
        self.updates = []
        self.uploads = []
        self.downloads = []
        self.list_calls = []
        self.get_record_calls = []

    def get_submission(self, _submission_id):
        return self.submission

    def list_records(self, table_id, **kwargs):
        self.list_calls.append((table_id, kwargs))
        return {
            self.submission_table_id: [self.submission],
            self.preset_table_id: self.presets,
            self.version_table_id: self.versions,
        }[table_id]

    def get_record(self, table_id, record_id):
        self.get_record_calls.append((table_id, record_id))
        return next((item for item in self.versions if item.get("record_id") == record_id), {})

    def download_attachment(self, attachment):
        self.downloads.append(attachment["file_token"])
        return self.files[attachment["file_token"]]

    def upload_attachment(self, filename, content):
        self.uploads.append((filename, content))
        self.files["canonical-1"] = content
        return {"file_token": "canonical-1"}

    def update_submission(self, _record_id, fields):
        self.updates.append(fields)
        self.submission["fields"].update(fields)


class SubmissionEnrichmentTests(unittest.TestCase):
    def test_formal_enrichment_projects_important_parameters(self):
        client = FakeClient({
            "name": "new", "version": "1",
            "fan_cooling_layer_time": ["40"],
            "fan_max_speed": ["80"],
            "slow_down_layer_time": ["8"],
            "fan_min_speed": ["20"],
            "nozzle_temperature": ["230"],
            "textured_plate_temp": ["55"],
            "chamber_temperatures": ["0"],
            "filament_max_volumetric_speed": ["12"],
            "filament_flow_ratio": ["0.98"],
        })

        SubmissionEnrichment(client).enrich_submission("S123")

        update = client.updates[-1]
        self.assertEqual(update["fan_cooling"], 40)
        self.assertEqual(update["bed_temp"], 55)
        self.assertEqual(update["chamber_temp"], 0)
        self.assertEqual(update["MVS"], 12)
        self.assertEqual(update["flow_ratio"], 0.98)

    def test_formal_enrichment_projects_table_values_into_canonical_json(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"].update({
            "\u5bc6\u5ea6": [{"text": "1.34"}],
            "\u8f6f\u5316\u6e29\u5ea6": [{"text": "59"}],
            "\u6700\u5c0f\u6253\u5370\u6e29\u5ea6": [{"text": "210"}],
            "\u6700\u5927\u6253\u5370\u6e29\u5ea6": [{"text": "230"}],
        })

        SubmissionEnrichment(client).enrich_submission("S123")

        canonical = json.loads(client.files["canonical-1"])
        self.assertEqual(canonical["filament_density"], ["1.34"])
        self.assertEqual(canonical["temperature_vitrification"], ["59"])
        self.assertEqual(canonical["nozzle_temperature_range_low"], ["210"])
        self.assertEqual(canonical["nozzle_temperature_range_high"], ["230"])

    def test_formal_enrichment_adds_nozzle_range_warning_without_blocking(self):
        client = FakeClient({"name": "new", "version": "1", "nozzle_temperature": ["250"]})
        client.submission["fields"].update({
            "\u6700\u5c0f\u6253\u5370\u6e29\u5ea6": [{"text": "210"}],
            "\u6700\u5927\u6253\u5370\u6e29\u5ea6": [{"text": "230"}],
        })

        result = SubmissionEnrichment(client).enrich_submission("S123")

        self.assertEqual(result.status, "READY_FOR_REVIEW")
        validation = json.loads(client.updates[-1]["validation"])
        self.assertEqual(validation["warnings"], ["nozzle_temperature 250 超出推荐打印温度范围 [210, 230]"])

    def test_formal_enrichment_preserves_existing_parameter_value(self):
        client = FakeClient({"name": "new", "version": "1", "nozzle_temperature": ["230"]})
        client.submission["fields"]["nozzle_temp"] = 999

        SubmissionEnrichment(client).enrich_submission("S123")

        self.assertNotIn("nozzle_temp", client.updates[-1])

    def test_get_submission_accepts_record_id_and_wrapped_submission_id(self):
        client = FeishuClient.__new__(FeishuClient)
        client.submission_table_id = "submission"
        record = {
            "record_id": "recvw7M1BWm0um",
            "fields": {"submission_id": [{"text": "S123"}]},
        }
        client.list_records = lambda _table_id: [record]

        self.assertIs(client.get_submission("recvw7M1BWm0um"), record)
        self.assertIs(client.get_submission("S123"), record)

    def test_draft_is_rejected_without_mutation(self):
        client = FakeClient({"name": "draft", "version": "1"})
        client.submission["fields"]["status"] = "DRAFT"
        before = dict(client.submission["fields"])
        with self.assertRaisesRegex(RuntimeError, "DRAFT.*not eligible"):
            SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(client.submission["fields"], before)
        self.assertFalse(client.updates)

    def test_preview_create_returns_to_draft_without_publication_artifacts(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"]["status"] = "PREVIEW_REQUESTED"

        result = PreviewService(client).preview_submission("S123")

        self.assertEqual(result.operation, "CREATE")
        self.assertEqual(client.submission["fields"]["status"], "DRAFT")
        self.assertEqual(client.presets, [])
        self.assertEqual(client.versions, [])
        self.assertEqual(client.submission["fields"]["canonical_json"], [{"file_token": "canonical-1"}])
        self.assertEqual(len(client.updates), 1)
        self.assertEqual(client.updates[0]["consistency_report"], "")
        self.assertNotIn("consistency_status", client.updates[0])
        self.assertNotIn("consistency_generated_at", client.updates[0])

    def test_preview_upload_failure_does_not_write_success_status(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"]["status"] = "PREVIEW_REQUESTED"

        def fail_upload(_filename, _content):
            raise RuntimeError("upload failed")

        client.upload_attachment = fail_upload
        with self.assertRaisesRegex(RuntimeError, "upload failed"):
            PreviewService(client).preview_submission("S123")

        self.assertEqual(client.submission["fields"]["status"], "PREVIEW_REQUESTED")
        self.assertFalse(client.updates)

    def test_validation_can_reuse_discovered_submission_record(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"]["status"] = "VALIDATING"
        discovered = client.submission

        def fail_get(_submission_id):
            raise AssertionError("validation should reuse the discovered record")

        client.get_submission = fail_get
        result = SubmissionEnrichment(client).enrich_submission("S123", record=discovered)

        self.assertEqual(result.status, "READY_FOR_REVIEW")

    def test_existing_canonical_is_downloaded_before_reference_reuse(self):
        client = FakeClient({"name": "new", "version": "1"})
        candidate = SubmissionEnrichment(client).process_candidate(client.submission, "S123")
        client.submission["fields"]["status"] = "VALIDATING"
        client.submission["fields"]["canonical_json"] = [{"file_token": "existing"}]
        client.files["existing"] = candidate.canonical_artifact.content

        SubmissionEnrichment(client).enrich_submission("S123")

        self.assertIn("existing", client.downloads)
        self.assertFalse(client.uploads)

    def test_preview_update_uses_current_base_without_publication_artifacts(self):
        client = FakeClient({"name": "new", "version": "1", "temperature": "220"})
        client.submission["fields"]["status"] = "PREVIEW_REQUESTED"
        client.submission["fields"]["base_version_id"] = [{"record_ids": ["version-record-7"]}]
        client.presets = [{
            "fields": {
                "preset_key": "L2002CF | BBL P2S | BambuStudio",
                "current_version_id": [{"text": "P42@v7"}],
            }
        }]
        client.versions = [{
            "record_id": "version-record-7",
            "fields": {"version_id": "P42@v7", "version_no": 7, "canonical_json": [{"file_token": "base"}]},
        }]
        client.files["base"] = b'{"name":"old","version":"1","temperature":"220"}'

        result = PreviewService(client).preview_submission("S123")

        self.assertEqual(result.operation, "UPDATE")
        self.assertEqual(result.base_version_id, "P42@v7")
        self.assertEqual(result.diff.changes[0].path, "name")
        self.assertEqual(client.submission["fields"]["status"], "DRAFT")
        self.assertEqual(client.presets[0]["fields"]["current_version_id"][0]["text"], "P42@v7")
        self.assertEqual(client.get_record_calls, [("version", "version-record-7")])
        self.assertFalse([call for call in client.list_calls if call[0] == client.version_table_id])

    def test_preview_update_resolves_reused_canonical_reference_from_source_submission(self):
        client = FakeClient({"name": "new", "version": "1", "temperature": "220"})
        client.submission["fields"].update({
            "status": "PREVIEW_REQUESTED",
            "base_version_id": [{"record_ids": ["version-record-7"]}],
            "canonical_json": [{"file_token": "base"}],
        })
        client.presets = [{
            "fields": {
                "preset_key": client.submission["fields"]["preset_key"],
                "current_version_id": [{"text": "P42@v7"}],
            }
        }]
        client.versions = [{
            "record_id": "version-record-7",
            "fields": {
                "version_id": "P42@v7",
                "version_no": 7,
                "canonical_json": [{"name": "canonical.json"}],
                "source_submission": [{"record_ids": ["record-1"]}],
            },
        }]
        client.files["base"] = b'{"name":"old","version":"1","temperature":"220"}'
        original_get_record = client.get_record

        def get_record(table_id, record_id):
            if table_id == client.submission_table_id and record_id == "record-1":
                return client.submission
            return original_get_record(table_id, record_id)

        client.get_record = get_record

        result = PreviewService(client).preview_submission("S123")

        self.assertEqual(result.base_version_id, "P42@v7")
        self.assertIn("base", client.downloads)

    def test_update_preview_uses_stale_linked_snapshot_not_latest_preset_version(self):
        client = FakeClient({"name": "new", "version": "1", "temperature": "220"})
        client.submission["fields"].update({
            "status": "PREVIEW_REQUESTED",
            "base_version_id": [{"record_ids": ["version-record-7"]}],
        })
        client.presets = [{"fields": {"preset_key": client.submission["fields"]["preset_key"], "current_version_id": [{"text": "P42@v8"}]}}]
        client.versions = [
            {"record_id": "version-record-7", "fields": {"version_id": "P42@v7", "version_no": 7, "canonical_json": [{"file_token": "base7"}]}},
            {"record_id": "version-record-8", "fields": {"version_id": "P42@v8", "version_no": 8, "canonical_json": [{"file_token": "base8"}]}},
        ]
        client.files.update({"base7": b'{"name":"old7","version":"1"}', "base8": b'{"name":"old8","version":"1"}'})
        result = PreviewService(client).preview_submission("S123")
        self.assertEqual(result.base_version_id, "P42@v7")
        self.assertIn("old7", client.files["base7"].decode())
        self.assertEqual(client.get_record_calls, [("version", "version-record-7")])

    def test_update_preview_rejects_missing_base_version_id(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"]["status"] = "PREVIEW_REQUESTED"
        client.presets = [{"fields": {"preset_key": client.submission["fields"]["preset_key"]}}]
        with self.assertRaisesRegex(CandidateFailure, "base_version_id"):
            PreviewService(client).preview_submission("S123")

    def test_update_preview_rejects_malformed_base_version_id(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"].update({"status": "PREVIEW_REQUESTED", "base_version_id": [{"record_ids": ["v7", "v8"]}]})
        client.presets = [{"fields": {"preset_key": client.submission["fields"]["preset_key"]}}]
        with self.assertRaisesRegex(CandidateFailure, "exactly one"):
            PreviewService(client).preview_submission("S123")

    def test_update_preview_rejects_nonexistent_base_version_record(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"].update({"status": "PREVIEW_REQUESTED", "base_version_id": [{"record_ids": ["missing"]}]})
        client.presets = [{"fields": {"preset_key": client.submission["fields"]["preset_key"]}}]
        with self.assertRaisesRegex(RuntimeError, "nonexistent"):
            PreviewService(client).preview_submission("S123")

    def test_update_preview_rejects_missing_current_preset_with_base_reference(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"].update({
            "status": "PREVIEW_REQUESTED",
            "base_version_id": [{"record_ids": ["version-record-7"]}],
        })
        with self.assertRaisesRegex(CandidateFailure, "no matching Preset"):
            PreviewService(client).preview_submission("S123")

    def test_create_preview_treats_empty_linked_base_version_as_missing(self):
        client = FakeClient({"name": "new", "version": "1"})
        client.submission["fields"].update({
            "status": "PREVIEW_REQUESTED",
            "base_version_id": [{"record_ids": []}],
        })

        result = PreviewService(client).preview_submission("S123")

        self.assertEqual(result.operation, "CREATE")
        self.assertEqual(result.base_version_id, "")

    def test_preview_invalid_candidate_returns_to_draft(self):
        client = FakeClient(b"not-json")
        client.submission["fields"]["status"] = "PREVIEW_REQUESTED"

        with self.assertRaises(ValidationFailure):
            PreviewService(client).preview_submission("S123")

        self.assertEqual(client.submission["fields"]["status"], "DRAFT")
        self.assertNotEqual(client.submission["fields"].get("status"), "VALIDATION_FAILED")
        self.assertFalse(client.uploads)

    def test_preview_state_guard_does_not_mutate_draft(self):
        client = FakeClient({"name": "draft", "version": "1"})
        client.submission["fields"]["status"] = "DRAFT"
        before = dict(client.submission["fields"])

        with self.assertRaisesRegex(RuntimeError, "DRAFT.*not eligible"):
            PreviewService(client).preview_submission("S123")

        self.assertEqual(client.submission["fields"], before)
        self.assertFalse(client.updates)

    def test_preview_and_enrichment_share_candidate_computation(self):
        formal_client = FakeClient({"name": "new", "version": "1", "temperature": "220"})
        preview_client = FakeClient({"name": "new", "version": "1", "temperature": "220"})
        preview_client.submission["fields"]["status"] = "PREVIEW_REQUESTED"

        formal = SubmissionEnrichment(formal_client).process_candidate(
            formal_client.submission,
            "S123",
        )
        preview = PreviewService(preview_client).preview_submission("S123")

        self.assertEqual(preview.canonical_artifact.content, formal.canonical_artifact.content)
        self.assertEqual(preview.diff, formal.diff)

    def test_create(self):
        client = FakeClient({"name": "new", "version": "1", "temperature": "220"})
        result = SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(result.operation, "CREATE")
        self.assertEqual(result.base_version_id, "")
        self.assertIsNone(result.base_version_record_id)
        self.assertEqual(result.base_version_no_text, "")
        self.assertTrue(result.diff.changes)
        self.assertTrue(all(change.change_type.value == "ADDED" for change in result.diff.changes))
        self.assertEqual(result.status, "READY_FOR_REVIEW")
        canonical = json.loads(result.canonical_artifact.content)
        self.assertEqual(canonical["name"], "L2002CF @BBL P2S")
        self.assertEqual(canonical["pm_method_version"], "2.1")
        self.assertEqual(client.uploads[0][0], "L2002CF @BBL P2S.json")

    def test_formula_preset_key_is_read_but_not_written(self):
        client = FakeClient({"name": "new", "version": "1"})
        SubmissionEnrichment(client).enrich_submission("S123")
        self.assertNotIn("preset_key", client.updates[-1])

    def test_update_against_current_version(self):
        client = FakeClient({"name": "new", "version": "1", "temperature": "220"})
        client.presets = [{
            "fields": {"preset_key": "L2002CF | BBL P2S | BambuStudio", "current_version_id": [{"text": "P42@v7"}]}
        }]
        client.submission["fields"]["base_version_id"] = [{"record_ids": ["version-record-7"]}]
        client.versions = [{
            "record_id": "version-record-7",
            "fields": {"version_id": "P42@v7", "version_no": 7, "canonical_json": [{"file_token": "base"}]}
        }]
        client.files["base"] = b'{"name":"old","version":"1","temperature":"220"}'
        result = SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(result.operation, "UPDATE")
        self.assertEqual(result.base_version_id, "P42@v7")
        self.assertEqual(result.base_version_no_text, "7")
        self.assertEqual(result.diff.changes[0].path, "name")

    def test_formal_enrichment_writes_base_pair_together(self):
        client = FakeClient({"name": "new", "version": "1", "temperature": "220"})
        client.submission["fields"]["base_version_id"] = [{"record_ids": ["version-record-7"]}]
        client.presets = [{
            "fields": {"preset_key": "L2002CF | BBL P2S | BambuStudio", "current_version_id": [{"text": "P42@v7"}]}
        }]
        client.versions = [{
            "record_id": "version-record-7",
            "fields": {"version_id": "P42@v7", "version_no": 7, "canonical_json": [{"file_token": "base"}]},
        }]
        client.files["base"] = b'{"name":"old","version":"1","temperature":"220"}'

        SubmissionEnrichment(client).enrich_submission("S123")

        update = client.updates[-1]
        self.assertEqual(update["base_version_id"], ["version-record-7"])
        self.assertEqual(update["base_version_no_text"], "7")
        self.assertEqual(client.submission["fields"]["base_version_no_text"], "7")

    def test_invalid_json_updates_validation_only(self):
        client = FakeClient(b"not-json")
        with self.assertRaises(ValidationFailure):
            SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(client.updates[-1]["status"], "VALIDATION_FAILED")
        self.assertFalse(client.uploads)

    def test_validation_failure_for_non_object(self):
        client = FakeClient(b"[1, 2]")
        with self.assertRaises(ValidationFailure):
            SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(client.updates[-1]["status"], "VALIDATION_FAILED")

    def test_bambu_version_is_required(self):
        client = FakeClient({"name": "preset without version"})
        with self.assertRaises(ValidationFailure) as context:
            SubmissionEnrichment(client).enrich_submission("S123")
        self.assertIn("version", context.exception.validation["errors"][0])
        self.assertEqual(client.updates[-1]["status"], "VALIDATION_FAILED")

    def test_bambu_canonicalization_preserves_other_fields(self):
        uploaded = {
            "name": "Generic PLA",
            "version": "1",
            "inherits": "Generic PLA",
            "filament_settings_id": ["x"],
            "custom": {"nested": True},
            "pm_method_version": "1.0",
        }
        client = FakeClient(uploaded)
        SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(json.loads(client.files["uploaded"]), uploaded)
        canonical = json.loads(client.uploads[0][1])
        self.assertEqual(canonical["name"], "L2002CF @BBL P2S")
        self.assertEqual(canonical["pm_method_version"], "2.1")
        self.assertEqual(canonical["inherits"], uploaded["inherits"])
        self.assertEqual(canonical["custom"], uploaded["custom"])

    def test_diff(self):
        diff = calculate_diff({"a": 1, "old": True}, {"a": 2, "new": False})
        self.assertEqual(diff.changes[0].path, "a")
        self.assertEqual(diff.changes[0].change_type.value, "MODIFIED")
        self.assertEqual(diff.changes[1].path, "new")
        self.assertEqual(diff.changes[1].change_type.value, "ADDED")
        self.assertEqual(diff.changes[2].path, "old")
        self.assertEqual(diff.changes[2].change_type.value, "REMOVED")

    def test_rerun_does_not_create_preset_or_version(self):
        client = FakeClient({"name": "same", "version": "1"})
        service = SubmissionEnrichment(client)
        first = service.enrich_submission("S123")
        second = service.enrich_submission("S123")
        self.assertEqual(first.diff, second.diff)
        self.assertEqual(len(client.presets), 0)
        self.assertEqual(len(client.versions), 0)
        self.assertEqual(len(client.uploads), 1)

    def test_unsupported_slicer(self):
        client = FakeClient({"name": "same", "version": "1"})
        client.submission["fields"]["slicer"] = [{"text": "Cura"}]
        with self.assertRaises(UnsupportedSlicerError):
            SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(client.updates[-1]["status"], "VALIDATION_FAILED")

    def test_missing_method_version(self):
        client = FakeClient({"name": "same", "version": "1"})
        del client.submission["fields"]["method_version"]
        with self.assertRaises(ValidationFailure):
            SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(client.updates[-1]["status"], "VALIDATION_FAILED")

    def test_ready_submission_keeps_frozen_baseline(self):
        client = FakeClient({"name": "same", "version": "1"})
        client.submission["fields"].update({
            "status": "READY_FOR_REVIEW",
            "preset_key": "L2002CF | BBL P2S | BambuStudio",
            "operation": "UPDATE",
            "base_version_id": "P42@v7",
            "diff": "{}",
            "validation": '{"valid":true}',
        })
        client.presets = [{"fields": {"preset_key": "L2002CF | BBL P2S | BambuStudio", "current_version_id": [{"text": "P42@v8"}]}}]
        result = SubmissionEnrichment(client).enrich_submission("S123")
        self.assertEqual(result.base_version_id, "P42@v7")
        self.assertFalse(client.updates)

    def test_preserve_status_recomputes_ready_submission_without_status_change(self):
        client = FakeClient({"name": "same", "version": "1"})
        client.submission["fields"]["status"] = "READY_FOR_REVIEW"

        result = SubmissionEnrichment(client).enrich_submission("S123", preserve_status=True)

        self.assertEqual(result.status, "READY_FOR_REVIEW")
        self.assertEqual(client.updates[-1]["status"], "READY_FOR_REVIEW")

    def test_preserve_status_keeps_status_on_validation_failure(self):
        client = FakeClient(b"not-json")
        client.submission["fields"]["status"] = "DRAFT"

        with self.assertRaises(ValidationFailure):
            SubmissionEnrichment(client).enrich_submission("S123", preserve_status=True)

        self.assertEqual(client.updates[-1]["status"], "DRAFT")

    def test_normalize_json_only_does_not_resolve_operation_or_change_status(self):
        client = FakeClient({"name": "same", "version": "1"})
        client.submission["fields"].update({"status": "DRAFT", "operation": "UPDATE"})
        client.presets = [{"fields": {"preset_key": client.submission["fields"]["preset_key"]}}]

        result = SubmissionEnrichment(client).enrich_submission("S123", normalize_json_only=True)

        self.assertTrue(result["normalized"])
        self.assertEqual(client.submission["fields"]["status"], "DRAFT")
        self.assertEqual(client.submission["fields"]["operation"], "UPDATE")
        self.assertEqual(client.updates, [{"canonical_json": [{"file_token": "canonical-1"}]}])

    def test_normalize_json_batch_filters_slicer_and_continues(self):
        client = FakeClient({"name": "same", "version": "1"})
        other = FakeClient({"name": "other", "version": "1"}).submission
        other["record_id"] = "record-2"
        other["fields"]["submission_id"] = "S124"
        other["fields"]["slicer"] = [{"text": "OrcaSlicer"}]
        client.list_records = lambda table_id, **kwargs: [client.submission, other]

        result = SubmissionEnrichment(client).normalize_json_batch(slicer="Bambu Studio")

        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["normalized"], 1)
        self.assertEqual(result["failed"], 0)

    def test_backfill_uses_linked_historical_version_only(self):
        client = FakeClient({"name": "same", "version": "1"})
        client.submission["fields"].update({
            "status": "READY_FOR_REVIEW",
            "operation": "UPDATE",
            "base_version_id": [{"record_ids": ["version-record-7"]}],
        })
        client.presets = [{
            "fields": {"preset_key": "L2002CF | BBL P2S | BambuStudio", "current_version_id": [{"text": "P42@v10"}]}
        }]
        client.versions = [{
            "record_id": "version-record-7",
            "fields": {"version_id": "P42@v7", "version_no": 7},
        }, {
            "record_id": "version-record-10",
            "fields": {"version_id": "P42@v10", "version_no": 10},
        }]

        result = SubmissionEnrichment(client).backfill_base_version_no_text()

        self.assertEqual(result["repaired"], 1)
        self.assertEqual(client.updates, [{"base_version_no_text": "7"}])


if __name__ == "__main__":
    unittest.main()
