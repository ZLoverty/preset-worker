"""Phase 1 workflow: enrich one Submission record.

This module deliberately stops before review and publication.  It only reads
Submission/Preset/PresetVersion records and writes enrichment fields back to
the same Submission.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..slicers import Artifact, ProcessingContext, SlicerProcessorRegistry, process_artifact
from ..slicers.registry import canonical_slicer_id
from ..slicers.registry import default_processor_registry
from ..diff import UnifiedDiff, deserialize_unified_diff, serialize_unified_diff
from ..slicers.contracts import UnsupportedSlicerError
from ..profiling import current_timing, lifecycle_timing


logger = logging.getLogger(__name__)


def _timed_download(client: Any, attachment: dict[str, Any], stage: str) -> bytes:
    timing = current_timing()
    if timing:
        with timing.stage(stage, summary_key="attachment_download_ms"):
            return client.download_attachment(attachment)
    return client.download_attachment(attachment)


def _timed_diff(processor: Any, base: Artifact | None, candidate: Artifact, context: ProcessingContext, *, operation: str) -> UnifiedDiff:
    timing = current_timing()
    if timing:
        with timing.stage(operation, summary_key="diff_ms"):
            return processor.diff(base, candidate, context)
    return processor.diff(base, candidate, context)


AUTH_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
BITABLE_API = "https://open.feishu.cn/open-apis/bitable/v1"
MEDIA_URL = "https://open.feishu.cn/open-apis/drive/v1/medias/{}/download"
UPLOAD_URL = "https://open.feishu.cn/open-apis/drive/v1/medias/upload_all"

SUBMISSION_TABLE_ENV = "FEISHU_SUBMISSION_TABLE_ID"
PRESET_TABLE_ENV = "FEISHU_TABLE_ID"
VERSION_TABLE_ENV = "FEISHU_VERSION_TABLE_ID"
PRESET_DATA_FIELD = "preset data"
LEGACY_PRESET_DATA_FIELD = "uploaded_json"
FORMAL_ENRICHMENT_STATUS = "VALIDATING"
BASE_VERSION_NO_TEXT_FIELD = "base_version_no_text"
DATA_NOT_READY_CODE = 1254607
MAX_DATA_NOT_READY_RETRIES = 3


def load_env(path: Path = Path(".env")) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _api_json(url: str, token: str, *, method: str = "GET", payload: dict | None = None, retry_count: int = 0) -> dict:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"}
    request_body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = Request(
        url,
        data=request_body,
        headers=headers,
        method=method,
    )
    started = time.perf_counter()
    status: int | str = "error"
    try:
        with urlopen(request, timeout=30) as response:
            status = response.status
            response_body = response.read()
            result = json.loads(response_body.decode("utf-8"))
    except HTTPError as exc:
        status = exc.code
        detail = exc.read().decode("utf-8", errors="replace").strip()
        try:
            error_code = json.loads(detail).get("code")
        except (TypeError, json.JSONDecodeError):
            error_code = None
        if (
            method == "GET"
            and error_code == DATA_NOT_READY_CODE
            and retry_count < MAX_DATA_NOT_READY_RETRIES
        ):
            delay = min(2**retry_count, 8)
            logger.warning(
                "Feishu data not ready; retrying attempt=%d/%d method=%s url=%s delay=%ss",
                retry_count + 1,
                MAX_DATA_NOT_READY_RETRIES,
                method,
                url,
                delay,
            )
            time.sleep(delay)
            return _api_json(
                url,
                token,
                method=method,
                payload=payload,
                retry_count=retry_count + 1,
            )
        raise RuntimeError(f"飞书 API 请求失败: {method} {url} -> HTTP {exc.code}: {detail or exc.reason}") from exc
    except (URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"飞书 API 请求失败: {method} {url}: {exc}") from exc
    succeeded = result.get("code", 0) == 0
    if (
        result.get("code") == DATA_NOT_READY_CODE
        and method == "GET"
        and retry_count < MAX_DATA_NOT_READY_RETRIES
    ):
        delay = min(2**retry_count, 8)
        logger.warning(
            "Feishu data not ready; retrying attempt=%d/%d method=%s url=%s delay=%ss",
            retry_count + 1,
            MAX_DATA_NOT_READY_RETRIES,
            method,
            url,
            delay,
        )
        time.sleep(delay)
        return _api_json(
            url,
            token,
            method=method,
            payload=payload,
            retry_count=retry_count + 1,
        )
    timing = current_timing()
    if timing:
        path = url.split("?", 1)[0]
        endpoint = "bitable_record" if "/records" in path else "bitable_app" if "/apps/" in path else "tenant_auth" if "/auth/" in path else "feishu_api"
        if "/auth/" in path:
            operation = "authenticate"
        elif method == "GET" and "/records/" in path:
            operation = "get_record"
        elif method == "GET" and path.endswith("/records"):
            operation = "list_records"
        elif method == "GET" and path.endswith("/fields"):
            operation = "list_fields"
        elif method == "PUT" and "/records/" in path:
            operation = "update_record"
        else:
            operation = "api_request"
        timing.api(operation=operation, method=method, endpoint=endpoint, duration_ms=(time.perf_counter() - started) * 1000, status=status, retry_count=retry_count, succeeded=succeeded, request_bytes=len(request_body or b""), response_bytes=len(response_body))
    if not succeeded:
        raise RuntimeError(
            f"飞书 API 错误 {result.get('code')}: {result.get('msg')} "
            f"({method} {url})"
        )
    return result


def _attachment_url(attachment: dict[str, Any]) -> str | None:
    url = attachment.get("url") or attachment.get("tmp_url")
    if url:
        return url
    token = attachment.get("file_token") or attachment.get("token")
    return MEDIA_URL.format(token) if token else None


def _attachment_list(value: object) -> list[dict[str, Any]]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if isinstance(value, dict):
        value = [value]
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _preset_data_attachments(fields: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the renamed field, with a transition fallback for old records."""
    value = fields.get(PRESET_DATA_FIELD)
    if value in (None, "", []):
        value = fields.get(LEGACY_PRESET_DATA_FIELD)
    return _attachment_list(value)


class FeishuClient:
    """Small Bitable adapter used by the enrichment service."""

    def __init__(self, env: dict[str, str]):
        missing = [key for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_APP_TOKEN") if not env.get(key)]
        missing += [key for key in (SUBMISSION_TABLE_ENV, PRESET_TABLE_ENV, VERSION_TABLE_ENV) if not env.get(key)]
        if missing:
            raise RuntimeError(f".env 缺少配置: {', '.join(missing)}")
        self.app_id = env["FEISHU_APP_ID"]
        self.app_secret = env["FEISHU_APP_SECRET"]
        self.token = ""
        self._token_refresh_at = 0.0
        self._authenticate()
        self.app_token = env["FEISHU_APP_TOKEN"]
        app_info = self._request_json(f"{BITABLE_API}/apps/{self.app_token}")
        self.parent_node = app_info.get("data", {}).get("app", {}).get("app_token", self.app_token)
        self.submission_table_id = env[SUBMISSION_TABLE_ENV]
        self.preset_table_id = env[PRESET_TABLE_ENV]
        self.version_table_id = env[VERSION_TABLE_ENV]

    def _authenticate(self) -> None:
        """Get a fresh tenant token and schedule a refresh before expiry."""
        auth = _api_json(
            AUTH_URL,
            token="",
            method="POST",
            payload={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        self.token = auth["tenant_access_token"]
        try:
            expire = max(60, int(auth.get("expire", 7200)))
        except (TypeError, ValueError):
            expire = 7200
        self._token_refresh_at = time.monotonic() + expire - 60

    def _request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        payload: dict | None = None,
    ) -> dict:
        """Call Feishu with token refresh and bounded transient retries."""
        if time.monotonic() >= self._token_refresh_at:
            self._authenticate()
        token_retry = False
        transient_attempt = 0
        while True:
            try:
                return _api_json(url, self.token, method=method, payload=payload)
            except RuntimeError as exc:
                detail = str(exc)
                invalid_token = "99991663" in detail or "Invalid access token" in detail
                transient = any(marker in detail for marker in (
                    "timed out", "timeout", "HTTP 408", "HTTP 429", "HTTP 500",
                    "HTTP 502", "HTTP 503", "HTTP 504", "暂时不可用",
                ))
                if invalid_token and not token_retry:
                    token_retry = True
                    timing = current_timing()
                    if timing:
                        timing.retry_count += 1
                    self._authenticate()
                    continue
                if not transient or transient_attempt >= 3:
                    raise
                transient_attempt += 1
                logger.warning(
                    "transient Feishu request failure attempt=%d/3 method=%s url=%s error=%s",
                    transient_attempt,
                    method,
                    url,
                    detail,
                )
                time.sleep(min(2 ** (transient_attempt - 1), 8))

    def list_records(
        self,
        table_id: str,
        *,
        limit: int | None = None,
        filter_expression: str | None = None,
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        page_token = ""
        while True:
            page_size = min(limit, 100) if limit else 100
            query = {"page_size": str(page_size)}
            if filter_expression:
                query["filter"] = filter_expression
            if page_token:
                query["page_token"] = page_token
            url = f"{BITABLE_API}/apps/{self.app_token}/tables/{table_id}/records?{urlencode(query)}"
            data = self._request_json(url).get("data", {})
            records.extend(data.get("items", []))
            if limit and len(records) >= limit:
                return records[:limit]
            if not data.get("has_more"):
                return records
            page_token = data.get("page_token", "")
            if not page_token:
                raise RuntimeError("分页响应缺少 page_token")

    def find_submission_candidates(
        self,
        status: str,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Find actionable Submission records using a server-side filter."""
        if limit <= 0:
            return []
        expression = f'CurrentValue.[status]="{status}"'
        return self.list_records(
            self.submission_table_id,
            limit=limit,
            filter_expression=expression,
        )

    def list_fields(self, table_id: str) -> list[dict[str, Any]]:
        """List a table's field definitions."""
        url = f"{BITABLE_API}/apps/{self.app_token}/tables/{table_id}/fields?page_size=100"
        return self._request_json(url).get("data", {}).get("items", [])

    def list_preview_candidates(self, *, limit: int) -> list[dict[str, Any]]:
        """Find explicit preview requests without loading inactive records."""
        return self.find_submission_candidates("PREVIEW_REQUESTED", limit=limit)

    def get_submission(self, submission_id: str) -> dict[str, Any]:
        for record in self.list_records(self.submission_table_id):
            record_id = record.get("record_id") or record.get("id")
            fields = record.get("fields", {})
            field_submission_id = _lookup_text(fields.get("submission_id"))
            if submission_id in {record_id, field_submission_id}:
                return record
        raise LookupError(f"找不到 submission: {submission_id}")

    def update_submission(self, record_id: str, fields: dict[str, Any]) -> None:
        url = f"{BITABLE_API}/apps/{self.app_token}/tables/{self.submission_table_id}/records/{record_id}"
        self._request_json(url, method="PUT", payload={"fields": fields})

    def get_record(self, table_id: str, record_id: str) -> dict[str, Any]:
        """Fetch a record by native Bitable record_id only."""
        url = f"{BITABLE_API}/apps/{self.app_token}/tables/{table_id}/records/{record_id}"
        return self._request_json(url).get("data", {}).get("record", {})

    def find_preset_by_key(self, preset_key: str) -> list[dict[str, Any]]:
        """Use an exact server-side filter for the formula-backed key."""
        escaped = preset_key.replace(chr(34), chr(92) + chr(34))
        return self.list_records(
            self.preset_table_id,
            filter_expression=f'CurrentValue.[preset_key]="{escaped}"',
        )

    def find_version_by_id(self, version_id: str) -> list[dict[str, Any]]:
        """Find a PresetVersion by its exact business identifier."""
        escaped = version_id.replace(chr(34), chr(92) + chr(34))
        return self.list_records(
            self.version_table_id,
            filter_expression=f'CurrentValue.[version_id]="{escaped}"',
        )

    def create_record(self, table_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        url = f"{BITABLE_API}/apps/{self.app_token}/tables/{table_id}/records"
        return self._request_json(url, method="POST", payload={"fields": fields}).get("data", {}).get("record", {})

    def batch_create_records(self, table_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Create records in bounded batches using the existing retry policy."""
        created: list[dict[str, Any]] = []
        for start in range(0, len(records), 500):
            chunk = records[start:start + 500]
            url = f"{BITABLE_API}/apps/{self.app_token}/tables/{table_id}/records/batch_create"
            data = self._request_json(
                url,
                method="POST",
                payload={"records": [{"fields": fields} for fields in chunk]},
            ).get("data", {})
            created.extend(data.get("records", []))
        return created

    def update_record(self, table_id: str, record_id: str, fields: dict[str, Any]) -> None:
        url = f"{BITABLE_API}/apps/{self.app_token}/tables/{table_id}/records/{record_id}"
        self._request_json(url, method="PUT", payload={"fields": fields})

    def batch_update_records(self, table_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Update records in bounded batches using the existing retry policy."""
        updated: list[dict[str, Any]] = []
        for start in range(0, len(records), 500):
            chunk = records[start:start + 500]
            url = f"{BITABLE_API}/apps/{self.app_token}/tables/{table_id}/records/batch_update"
            data = self._request_json(url, method="POST", payload={"records": chunk}).get("data", {})
            updated.extend(data.get("records", []))
        return updated

    def batch_delete_records(self, table_id: str, record_ids: list[str]) -> None:
        """Delete records in bounded batches using the existing retry policy."""
        for start in range(0, len(record_ids), 500):
            chunk = record_ids[start:start + 500]
            url = f"{BITABLE_API}/apps/{self.app_token}/tables/{table_id}/records/batch_delete"
            self._request_json(url, method="POST", payload={"records": chunk})

    def download_attachment(self, attachment: dict[str, Any]) -> bytes:
        url = _attachment_url(attachment)
        if not url:
            raise RuntimeError("附件缺少下载地址或 file_token")
        request = Request(url, headers={"Authorization": f"Bearer {self.token}"})
        started = time.perf_counter()
        try:
            with urlopen(request, timeout=120) as response:
                content = response.read()
                timing = current_timing()
                if timing:
                    timing.api(operation="download_attachment", method="GET", endpoint="media_download", duration_ms=(time.perf_counter() - started) * 1000, status=response.status, retry_count=0, succeeded=True, response_bytes=len(content))
                return content
        except (HTTPError, URLError, TimeoutError) as exc:
            raise RuntimeError(f"下载附件失败: {exc}") from exc

    def upload_attachment(self, filename: str, content: bytes) -> dict[str, Any]:
        """Upload a file for use in a Bitable attachment field."""
        boundary = f"----preset-worker-{uuid.uuid4().hex}"
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        fields = {
            "file_name": filename,
            "parent_type": "bitable_file",
            # The upload API expects the canonical Bitable app token here.
            # The value in .env can be an alias, so use the token returned by
            # GET /bitable/v1/apps/{app_token}.
            "parent_node": self.parent_node,
            "size": str(len(content)),
        }
        body = bytearray()
        for key, value in fields.items():
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode())
        body.extend(f"Content-Type: {content_type}\r\n\r\n".encode())
        body.extend(content)
        body.extend(f"\r\n--{boundary}--\r\n".encode())
        request = Request(
            UPLOAD_URL,
            data=bytes(body),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        started = time.perf_counter()
        try:
            with urlopen(request, timeout=120) as response:
                response_body = response.read()
                result = json.loads(response_body.decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"上传 canonical_json 失败: HTTP {exc.code}: {detail or exc.reason}") from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"上传 canonical_json 失败: {exc}") from exc
        timing = current_timing()
        if timing:
            timing.api(operation="upload_attachment", method="POST", endpoint="media_upload", duration_ms=(time.perf_counter() - started) * 1000, status=response.status, retry_count=0, succeeded=result.get("code", 0) == 0, request_bytes=len(body), response_bytes=len(response_body))
        if result.get("code", 0) != 0:
            raise RuntimeError(f"上传 canonical_json 失败: {result.get('msg')}")
        return result.get("data", {})


def _lookup_text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list) and value:
        return _lookup_text(value[0])
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "").strip()
    return ""


def _link_record_ids(value: object) -> list[str]:
    """Extract record IDs from a Bitable SingleLink value."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_link_record_ids(item))
        return result
    if isinstance(value, dict):
        return [str(record_id) for record_id in value.get("record_ids", []) if record_id]
    return []


def _has_base_version_reference(value: object) -> bool:
    """Return whether a base-version field contains a semantic value."""
    return bool(_link_record_ids(value) or _lookup_text(value))


def _version_no(record: dict[str, Any]) -> str:
    value = record.get("fields", {}).get("version_no")
    if value in (None, "") or isinstance(value, bool):
        raise RuntimeError("PresetVersion 缺少 version_no")
    return str(value)


def _submission_method_version(fields: dict[str, Any]) -> str:
    # The deployed table calls this field method_version.  Keep the logical
    # P2 name pm_method_version at the processor boundary.
    value = fields.get("pm_method_version") or fields.get("method_version")
    return _lookup_text(value)


def _json_field(value: object, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return value if value is not None else default


@dataclass
class CandidateResult:
    operation: str
    preset_key: str
    base_version_id: str
    base_version_record_id: str | None
    base_version_no_text: str
    source_artifact: Artifact
    canonical_artifact: Artifact
    diff: UnifiedDiff
    validation: dict[str, Any]


@dataclass
class EnrichmentResult(CandidateResult):
    status: str


class CandidateFailure(ValueError):
    """A candidate is invalid feedback, rather than an infrastructure error."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class SubmissionEnrichment:
    def __init__(self, client: FeishuClient, *, processor_registry: SlicerProcessorRegistry | None = None):
        self.client = client
        self.processor_registry = processor_registry or default_processor_registry()

    def _find_preset(self, preset_key: str) -> dict[str, Any] | None:
        find_filtered = getattr(self.client, "find_preset_by_key", None)
        if callable(find_filtered):
            candidates = list(find_filtered(preset_key))
        else:
            candidates = self.client.list_records(self.client.preset_table_id)
        matches = [
            record for record in candidates
            if _lookup_text(record.get("fields", {}).get("preset_key")) == preset_key
        ]
        if len(matches) > 1:
            raise CandidateFailure(f"preset_key 存在重复 Preset: {preset_key}")
        return matches[0] if matches else None

    def _base_artifact(self, base_reference: object) -> tuple[str, str | None, str, Artifact]:
        """Load the exact historical version referenced by Submission.base_version_id."""
        linked_ids = _link_record_ids(base_reference)
        if len(linked_ids) > 1:
            raise CandidateFailure("Submission.base_version_id must contain exactly one PresetVersion record")
        if linked_ids:
            record_id = linked_ids[0]
            try:
                version = self.client.get_record(self.client.version_table_id, record_id)
            except RuntimeError as exc:
                raise RuntimeError(
                    f"Unable to retrieve PresetVersion referenced by base_version_id {record_id}: {exc}"
                ) from exc
            if not version:
                raise RuntimeError(f"Submission.base_version_id references nonexistent PresetVersion record: {record_id}")
            returned_id = version.get("record_id") or version.get("id")
            if returned_id and returned_id != record_id:
                raise RuntimeError(f"Submission.base_version_id resolved to a different PresetVersion record: {record_id}")
        else:
            base_version_id = _lookup_text(base_reference)
            if not base_version_id:
                raise CandidateFailure("UPDATE Submission is missing base_version_id; provide the linked PresetVersion record")
            find_version = getattr(self.client, "find_version_by_id", None)
            if callable(find_version):
                matches = list(find_version(base_version_id))
            else:
                escaped = base_version_id.replace(chr(34), chr(92) + chr(34))
                matches = list(self.client.list_records(
                    self.client.version_table_id,
                    filter_expression=f'CurrentValue.[version_id]="{escaped}"',
                ))
            if len(matches) > 1:
                raise RuntimeError(f"Multiple PresetVersion records match base_version_id: {base_version_id}")
            if not matches:
                raise RuntimeError(f"No PresetVersion exists for base_version_id: {base_version_id}")
            version = matches[0]
        fields = version.get("fields", {})
        base_version_id = _lookup_text(fields.get("version_id"))
        if not base_version_id:
            raise RuntimeError("Referenced PresetVersion is missing version_id")
        base_version_no_text = _version_no(version)
        attachments = _attachment_list(fields.get("canonical_json"))
        if not attachments:
            raise RuntimeError(f"base version has no canonical_json: {base_version_id}")
        attachment = attachments[0]
        # A PresetVersion may reuse the Submission attachment reference without
        # receiving downloadable attachment metadata in the record response.
        # Resolve the original reference through source_submission in that case.
        if not _attachment_url(attachment):
            source_ids = _link_record_ids(fields.get("source_submission"))
            if len(source_ids) == 1:
                source_submission = self.client.get_record(
                    self.client.submission_table_id,
                    source_ids[0],
                )
                source_attachments = _attachment_list(
                    source_submission.get("fields", {}).get("canonical_json")
                )
                if source_attachments:
                    attachment = source_attachments[0]
        content = _timed_download(self.client, attachment, "base_attachment_download")
        filename = str(attachment.get("name") or attachment.get("file_name") or f"{base_version_id}.artifact")
        media_type = attachment.get("type") or attachment.get("mime_type")
        return base_version_id, version.get("record_id") or version.get("id"), base_version_no_text, Artifact(
            content=content,
            filename=filename,
            media_type=media_type,
        )

    def _base_artifact_from_preset_legacy(self, preset: dict[str, Any]) -> tuple[str, str | None, str, Artifact]:
        preset_fields = preset.get("fields", {})
        base_version_id = _lookup_text(preset_fields.get("current_version_id"))
        if not base_version_id:
            base_version_id = _lookup_text(preset_fields.get("current_version"))
        if not base_version_id:
            raise CandidateFailure("匹配的 Preset 缺少 current_version")
        versions = self.client.list_records(self.client.version_table_id)
        version = next(
            (item for item in versions if _lookup_text(item.get("fields", {}).get("version_id")) == base_version_id),
            None,
        )
        if not version:
            raise RuntimeError(f"找不到 base version: {base_version_id}")
        base_version_no_text = _version_no(version)
        attachments = _attachment_list(version.get("fields", {}).get("canonical_json"))
        if not attachments:
            raise RuntimeError(f"base version 没有 canonical_json: {base_version_id}")
        attachment = attachments[0]
        content = _timed_download(self.client, attachment, "base_attachment_download")
        filename = str(attachment.get("name") or attachment.get("file_name") or f"{base_version_id}.artifact")
        media_type = attachment.get("type") or attachment.get("mime_type")
        return base_version_id, version.get("record_id") or version.get("id"), base_version_no_text, Artifact(
            content=content,
            filename=filename,
            media_type=media_type,
        )

    def _frozen_result(self, record: dict[str, Any]) -> EnrichmentResult:
        fields = record.get("fields", {})
        return EnrichmentResult(
            operation=str(fields.get("operation", "")),
            preset_key=str(fields.get("preset_key", "")),
            base_version_id=str(fields.get("base_version_id", "")),
            base_version_record_id=None,
            base_version_no_text=str(fields.get(BASE_VERSION_NO_TEXT_FIELD, "")),
            source_artifact=Artifact(b"", "", None),
            canonical_artifact=Artifact(b"", "", None),
            diff=deserialize_unified_diff(fields.get("diff", "{}")),
            validation=_json_field(fields.get("validation"), {}),
            status=str(fields.get("status", "READY_FOR_REVIEW")),
        )

    def process_candidate(self, record: dict[str, Any], submission_id: str) -> CandidateResult:
        """Compute a candidate without changing Submission or publication tables."""
        fields = record.get("fields", {})
        try:
            pi_code = _lookup_text(fields.get("pi_code"))
            printer = _lookup_text(fields.get("printer") or fields.get("machine"))
            slicer = canonical_slicer_id(_lookup_text(fields.get("slicer")))
            # preset_key is a Bitable formula field and is authoritative.
            preset_key = _lookup_text(fields.get("preset_key"))
            pm_method_version = _submission_method_version(fields)
            if not pi_code or not printer or not slicer or not preset_key:
                raise ValueError("Submission 缺少 pi_code、machine/printer、slicer 或公式 preset_key")
            if not pm_method_version:
                raise ValueError("Submission 缺少 pm_method_version（当前表字段为 method_version）")
        except ValueError as exc:
            raise ValidationFailure({"valid": False, "errors": [str(exc)], "warnings": []}) from exc

        attachments = _preset_data_attachments(fields)
        if not attachments:
            raise ValidationFailure({"valid": False, "errors": ["Submission 缺少 uploaded_json 附件"], "warnings": []})
        uploaded_attachment = attachments[0]
        artifact = Artifact(
            content=_timed_download(self.client, uploaded_attachment, "uploaded_attachment_download"),
            filename=str(uploaded_attachment.get("name") or uploaded_attachment.get("file_name") or f"{submission_id}.artifact"),
            media_type=uploaded_attachment.get("type") or uploaded_attachment.get("mime_type"),
        )
        processor = self.processor_registry.get(slicer)
        if processor is None:
            # Keep the historical exception/API while making the failure
            # machine-readable through UnsupportedSlicerError.validation.
            raise UnsupportedSlicerError(slicer)
        context = ProcessingContext(
            pi_code=pi_code,
            printer=printer,
            slicer=slicer,
            pm_method_version=pm_method_version,
        )
        timing = current_timing()
        try:
            if timing:
                with timing.stage("processor", summary_key="processor_ms"):
                    processed = process_artifact(processor, artifact, context)
            else:
                processed = process_artifact(processor, artifact, context)
        except ValueError as exc:
            validation = getattr(exc, "validation", None)
            if validation is not None:
                raise ValidationFailure(validation.as_dict()) from exc
            raise
        validation = processed.validation_result.as_dict()
        if not processed.validation_result.valid:
            raise ValidationFailure(validation)
        from ..table_parameter_projection import inject_table_parameters, nozzle_temperature_warnings

        validation["warnings"].extend(nozzle_temperature_warnings(
            processed.canonical_artifact.content,
            slicer,
            fields,
        ))

        projected_content, projected_fields = inject_table_parameters(
            processed.canonical_artifact.content,
            slicer,
            fields,
        )
        canonical_artifact = processed.canonical_artifact
        if projected_fields:
            canonical_artifact = Artifact(
                content=projected_content,
                filename=processed.canonical_artifact.filename,
                media_type=processed.canonical_artifact.media_type,
            )
        if timing:
            with timing.stage("preset_lookup", summary_key="feishu_read_ms"):
                preset = self._find_preset(preset_key)
        else:
            preset = self._find_preset(preset_key)
        operation = "UPDATE" if preset else "CREATE"
        if not preset and (
            _has_base_version_reference(fields.get("base_version_id"))
            or _lookup_text(fields.get(BASE_VERSION_NO_TEXT_FIELD))
        ):
            raise CandidateFailure(
                "Submission contains a base version but no matching Preset; cannot safely classify UPDATE as CREATE"
            )
        if preset:
            if timing:
                with timing.stage("base_version_lookup", summary_key="feishu_read_ms"):
                    base_version_id, base_version_record_id, base_version_no_text, base_artifact = (
                        self._base_artifact(fields.get("base_version_id"))
                    )
            else:
                base_version_id, base_version_record_id, base_version_no_text, base_artifact = (
                    self._base_artifact(fields.get("base_version_id"))
                )
        else:
            base_version_id, base_version_record_id, base_version_no_text, base_artifact = ("", None, "", None)
        return CandidateResult(
            operation=operation,
            preset_key=preset_key,
            base_version_id=base_version_id,
            base_version_record_id=base_version_record_id,
            base_version_no_text=base_version_no_text,
            source_artifact=artifact,
            canonical_artifact=canonical_artifact,
            diff=(
                _timed_diff(processor, base_artifact, canonical_artifact, context, operation="diff_update")
                if operation == "UPDATE"
                else _timed_diff(processor, None, canonical_artifact, context, operation="diff_create")
            ),
            validation=validation,
        )

    def _canonical_attachment(self, record: dict[str, Any], submission_id: str, canonical_artifact: Artifact) -> str:
        fields = record.get("fields", {})
        existing_canonical = _attachment_list(fields.get("canonical_json"))
        if existing_canonical:
            existing = _timed_download(self.client, existing_canonical[0], "existing_canonical_download")
            if existing == canonical_artifact.content:
                file_token = existing_canonical[0].get("file_token") or existing_canonical[0].get("token")
                if file_token:
                    return file_token
        filename = canonical_artifact.filename or f"{submission_id}.artifact"
        timing = current_timing()
        if timing:
            with timing.stage("canonical_attachment_upload", summary_key="attachment_upload_ms"):
                uploaded_file = self.client.upload_attachment(filename, canonical_artifact.content)
        else:
            uploaded_file = self.client.upload_attachment(filename, canonical_artifact.content)
        file_token = uploaded_file.get("file_token") or uploaded_file.get("token")
        if not file_token:
            raise RuntimeError("上传 canonical_json 后没有返回 file_token")
        return file_token

    def enrich_submission(
        self,
        submission_id: str,
        *,
        record: dict[str, Any] | None = None,
        preserve_status: bool = False,
        normalize_json_only: bool = False,
    ) -> EnrichmentResult:
        with lifecycle_timing(submission_id, "enrich"):
            return self._enrich_submission_timed(
                submission_id,
                record=record,
                preserve_status=preserve_status,
                normalize_json_only=normalize_json_only,
            )

    def _enrich_submission_timed(
        self,
        submission_id: str,
        *,
        record: dict[str, Any] | None = None,
        preserve_status: bool = False,
        normalize_json_only: bool = False,
    ) -> EnrichmentResult:
        timing = current_timing()
        if record is None:
            if timing:
                with timing.stage("get_submission", summary_key="feishu_read_ms"):
                    record = self.client.get_submission(submission_id)
            else:
                record = self.client.get_submission(submission_id)
        elif timing:
            with timing.stage("reuse_discovered_submission"):
                record = record
        fields = record.get("fields", {})
        original_status = fields.get("status")
        if normalize_json_only:
            return self._normalize_json_only(record, submission_id)
        if original_status == "READY_FOR_REVIEW" and not preserve_status:
            return self._frozen_result(record)
        if not preserve_status and original_status != FORMAL_ENRICHMENT_STATUS:
            raise RuntimeError(
                f"Submission is {original_status or 'unknown'} and is not eligible for formal enrichment."
            )
        # Manual normalization may intentionally target records in any lifecycle
        # state. Keep the original status in every write, including failures.
        write_status = original_status if preserve_status else None
        try:
            if timing:
                with timing.stage("candidate_processing"):
                    candidate = self.process_candidate(record, submission_id)
            else:
                candidate = self.process_candidate(record, submission_id)
        except ValidationFailure as exc:
            failure_fields = {"validation": json.dumps(exc.validation, ensure_ascii=False), "consistency_report": ""}
            failure_fields["status"] = write_status or "VALIDATION_FAILED"
            self.client.update_submission(record["record_id"], failure_fields)
            raise
        except CandidateFailure as exc:
            validation = {"valid": False, "errors": [str(exc)], "warnings": []}
            failure_fields = {"validation": json.dumps(validation, ensure_ascii=False), "consistency_report": ""}
            failure_fields["status"] = write_status or "VALIDATION_FAILED"
            self.client.update_submission(record["record_id"], failure_fields)
            raise ValidationFailure(validation) from exc
        except UnsupportedSlicerError as exc:
            validation = {"valid": False, "errors": [str(exc)], "warnings": []}
            failure_fields = {"validation": json.dumps(validation, ensure_ascii=False), "consistency_report": ""}
            failure_fields["status"] = write_status or "VALIDATION_FAILED"
            self.client.update_submission(record["record_id"], failure_fields)
            raise
        # This import stays local because consistency_preview reuses the
        # enrichment attachment helpers.
        from .consistency_preview import (
            CONSISTENCY_REPORT_FIELD,
            build_consistency_report,
            update_submission_with_consistency_report,
        )

        consistency_report = build_consistency_report(self.client, record, candidate)
        if timing:
            with timing.stage("canonical_attachment"):
                file_token = self._canonical_attachment(record, submission_id, candidate.canonical_artifact)
        else:
            file_token = self._canonical_attachment(record, submission_id, candidate.canonical_artifact)
        result = EnrichmentResult(
            **candidate.__dict__,
            status=original_status if preserve_status else "READY_FOR_REVIEW",
        )
        result_fields = {
                "operation": result.operation,
                "base_version_id": [candidate.base_version_record_id]
                if candidate.base_version_record_id
                else [],
                BASE_VERSION_NO_TEXT_FIELD: candidate.base_version_no_text,
                "canonical_json": [{"file_token": file_token}],
                "diff": serialize_unified_diff(result.diff),
                "validation": json.dumps(result.validation, ensure_ascii=False),
                "status": result.status,
                CONSISTENCY_REPORT_FIELD: consistency_report,
        }
        # Important Submission parameters are derived from the canonical
        # artifact already in memory.  Keep this enrichment write additive:
        # manually corrected values in the table are never overwritten.
        try:
            from ..backfill_submission_parameters import extract_parameters, parse_attachment

            projection_slicer = _lookup_text(fields.get("slicer"))
            if canonical_slicer_id(projection_slicer) in {
                "BambuStudio", "OrcaSlicer", "SnapmakerOrcaSlicer", "CrealityPrint",
                "ElegooSlicer", "FlashStudio", "PrusaSlicer",
            }:
                parameter_values, _parameter_evidence = extract_parameters(
                    parse_attachment(candidate.canonical_artifact.content, projection_slicer),
                    projection_slicer,
                )
                for field, value in parameter_values.items():
                    if fields.get(field) in (None, "", []):
                        result_fields[field] = value
        except Exception as exc:
            # Parameter columns are a convenience projection.  A slicer
            # artifact that cannot supply them must not make enrichment fail.
            logger.warning("important parameter projection skipped submission=%s: %s", submission_id, exc)
        if timing:
            with timing.stage("write_enrichment_result", summary_key="feishu_write_ms"):
                update_submission_with_consistency_report(self.client, record["record_id"], result_fields)
        else:
            update_submission_with_consistency_report(self.client, record["record_id"], result_fields)
        return result

    def _normalize_json_only(self, record: dict[str, Any], submission_id: str) -> dict[str, Any]:
        """Canonicalize uploaded JSON without touching lifecycle or operation fields."""
        fields = record.get("fields", {})
        try:
            pi_code = _lookup_text(fields.get("pi_code"))
            printer = _lookup_text(fields.get("printer") or fields.get("machine"))
            slicer = canonical_slicer_id(_lookup_text(fields.get("slicer")))
            pm_method_version = _submission_method_version(fields)
            if not pi_code or not printer or not slicer:
                raise ValueError("Submission 缺少 pi_code、machine/printer 或 slicer")
            if not pm_method_version:
                raise ValueError("Submission 缺少 pm_method_version（当前表字段为 method_version）")
        except ValueError as exc:
            raise ValidationFailure({"valid": False, "errors": [str(exc)], "warnings": []}) from exc

        attachments = _preset_data_attachments(fields)
        if not attachments:
            raise ValidationFailure({"valid": False, "errors": ["Submission 缺少 uploaded_json 附件"], "warnings": []})
        uploaded_attachment = attachments[0]
        artifact = Artifact(
            content=_timed_download(self.client, uploaded_attachment, "uploaded_attachment_download"),
            filename=str(uploaded_attachment.get("name") or uploaded_attachment.get("file_name") or f"{submission_id}.artifact"),
            media_type=uploaded_attachment.get("type") or uploaded_attachment.get("mime_type"),
        )
        processor = self.processor_registry.get(slicer)
        if processor is None:
            raise UnsupportedSlicerError(slicer)
        context = ProcessingContext(
            pi_code=pi_code,
            printer=printer,
            slicer=slicer,
            pm_method_version=pm_method_version,
        )
        try:
            processed = process_artifact(processor, artifact, context)
        except ValueError as exc:
            validation = getattr(exc, "validation", None)
            if validation is not None:
                raise ValidationFailure(validation.as_dict()) from exc
            raise
        if not processed.validation_result.valid:
            raise ValidationFailure(processed.validation_result.as_dict())

        file_token = self._canonical_attachment(record, submission_id, processed.canonical_artifact)
        self.client.update_submission(record["record_id"], {"canonical_json": [{"file_token": file_token}]})
        return {"canonical_json": file_token, "normalized": True}

    def normalize_json_batch(self, *, slicer: str = "BambuStudio", limit: int | None = None) -> dict[str, Any]:
        """Normalize matching Submissions without changing lifecycle fields."""
        target_slicer = canonical_slicer_id(slicer)
        records = self.client.list_records(self.client.submission_table_id, limit=limit)
        matched = 0
        normalized = 0
        failures: list[dict[str, str]] = []
        for record in records:
            fields = record.get("fields", {})
            if canonical_slicer_id(_lookup_text(fields.get("slicer"))) != target_slicer:
                continue
            matched += 1
            submission_id = _lookup_text(fields.get("submission_id")) or str(record.get("record_id") or record.get("id") or "")
            try:
                self.enrich_submission(record=record, submission_id=submission_id, normalize_json_only=True)
                normalized += 1
            except Exception as exc:
                failures.append({"submission_id": submission_id, "error": str(exc)})
        return {"slicer": target_slicer, "matched": matched, "normalized": normalized, "failed": len(failures), "failures": failures}

    def backfill_base_version_no_text(self, *, limit: int | None = None) -> dict[str, int]:
        """Repair historical UPDATE submissions from their linked base version.

        This deliberately never consults Preset.current_version and only sends
        the derived text field in each update request.
        """
        records = self.client.list_records(self.client.submission_table_id)
        scanned = repaired = skipped = 0
        versions = self.client.list_records(self.client.version_table_id)
        for record in records:
            if limit is not None and repaired >= limit:
                break
            scanned += 1
            fields = record.get("fields", {})
            base_value = fields.get("base_version_id") or fields.get("base_version")
            if not _link_record_ids(base_value) or _lookup_text(fields.get(BASE_VERSION_NO_TEXT_FIELD)):
                skipped += 1
                continue
            linked_ids = set(_link_record_ids(base_value))
            version = next(
                (
                    item for item in versions
                    if str(item.get("record_id") or item.get("id") or "") in linked_ids
                ),
                None,
            )
            if version is None:
                raise RuntimeError(f"Submission {record.get('record_id', '')} 的 base_version 关联记录不存在")
            value = _version_no(version)
            self.client.update_submission(record["record_id"], {BASE_VERSION_NO_TEXT_FIELD: value})
            repaired += 1
        return {"scanned": scanned, "repaired": repaired, "skipped": skipped}


class ValidationFailure(ValueError):
    def __init__(self, validation: dict[str, Any]):
        super().__init__("Submission validation failed")
        self.validation = validation


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Enrich one Feishu Submission")
    parser.add_argument("submission_id")
    parser.add_argument("--env", type=Path, default=Path(".env"))
    args = parser.parse_args()
    try:
        result = SubmissionEnrichment(FeishuClient(load_env(args.env))).enrich_submission(args.submission_id)
    except ValidationFailure as exc:
        print(json.dumps(exc.validation, ensure_ascii=False, indent=2))
        return 2
    except (LookupError, RuntimeError, ValueError) as exc:
        print(f"错误: {exc}", file=__import__("sys").stderr)
        return 1
    print(json.dumps(result.__dict__, ensure_ascii=False, indent=2, default=_json_default))
    return 0


def _json_default(value: object) -> object:
    if isinstance(value, Artifact):
        return {
            "filename": value.filename,
            "media_type": value.media_type,
            "size": len(value.content),
        }
    if isinstance(value, UnifiedDiff):
        return value.to_dict()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


if __name__ == "__main__":
    raise SystemExit(main())
