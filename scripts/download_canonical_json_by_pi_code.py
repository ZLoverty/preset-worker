"""Download current PresetVersion canonical_json attachments grouped by PI Code."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


AUTH_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
BITABLE_API = "https://open.feishu.cn/open-apis/bitable/v1"
MEDIA_URL = "https://open.feishu.cn/open-apis/drive/v1/medias/{}/download"


def load_env(path: Path) -> dict[str, str]:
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


def api_json(url: str, *, token: str | None = None, payload: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers=headers,
        method="POST" if payload is not None else "GET",
    )
    for attempt in range(5):
        try:
            with urlopen(request, timeout=60) as response:
                result = json.loads(response.read().decode("utf-8"))
            break
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            if "1254607" in detail and attempt < 4:
                time.sleep(3)
                continue
            raise RuntimeError(f"Feishu request failed: HTTP {exc.code}: {detail or exc.reason}") from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Feishu request failed: {exc}") from exc
    if result.get("code", 0) != 0:
        raise RuntimeError(f"Feishu API error {result.get('code')}: {result.get('msg')}")
    return result


def records(app: str, table: str, token: str, field_names: list[str] | None = None) -> list[dict]:
    result: list[dict] = []
    page_token = ""
    while True:
        query = {"page_size": "100"}
        if field_names:
            query["field_names"] = json.dumps(field_names, ensure_ascii=False)
        if page_token:
            query["page_token"] = page_token
        data = api_json(
            f"{BITABLE_API}/apps/{app}/tables/{table}/records?{urlencode(query)}",
            token=token,
        ).get("data", {})
        result.extend(data.get("items", []))
        if not data.get("has_more"):
            return result
        page_token = data.get("page_token", "")
        if not page_token:
            raise RuntimeError("Feishu pagination response has no page_token")


def get_record(app: str, table: str, record_id: str, token: str, field_names: list[str] | None = None) -> dict:
    query = ""
    if field_names:
        query = "?" + urlencode({"field_names": json.dumps(field_names, ensure_ascii=False)})
    return api_json(
        f"{BITABLE_API}/apps/{app}/tables/{table}/records/{record_id}{query}",
        token=token,
    ).get("data", {}).get("record", {})


def cell_text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value).strip()
    if isinstance(value, list):
        for item in value:
            text = cell_text(item)
            if text:
                return text
        return ""
    if isinstance(value, dict):
        return str(value.get("text") or value.get("value") or value.get("name") or "").strip()
    return ""


def record_ids(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item["record_ids"][0]) for item in value if isinstance(item, dict) and item.get("record_ids")]


def attachment_token(value: object) -> tuple[str, str]:
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            token = item.get("attachmentToken") or item.get("file_token") or item.get("token") or item.get("id")
            if token:
                return str(token), str(item.get("name") or "canonical.json")
    return "", "canonical.json"


def safe_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return cleaned or "unknown"


def download(token: str, auth_token: str, destination: Path) -> None:
    request = Request(MEDIA_URL.format(token), headers={"Authorization": f"Bearer {auth_token}"})
    try:
        with urlopen(request, timeout=120) as response, destination.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"Download failed: {exc}") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, default=Path(r"C:\Users\zhengyang\Documents\GitHub\preset-worker\.env"))
    parser.add_argument("--output", type=Path, default=Path("downloads/canonical_json_by_pi_code_latest_redownload"))
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    env = load_env(args.env)
    required = ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_APP_TOKEN", "FEISHU_TABLE_ID", "FEISHU_VERSION_TABLE_ID")
    missing = [key for key in required if not env.get(key)]
    if missing:
        raise RuntimeError(f"Missing .env values: {', '.join(missing)}")
    auth = api_json(AUTH_URL, payload={"app_id": env["FEISHU_APP_ID"], "app_secret": env["FEISHU_APP_SECRET"]})
    auth_token = auth["tenant_access_token"]
    print("Authenticated with Feishu", flush=True)
    # Fetch the complete preset rows.  Some Feishu base views intermittently
    # stall or return "Data not ready" when field_names is used on relation fields.
    preset_records = records(env["FEISHU_APP_TOKEN"], env["FEISHU_TABLE_ID"], auth_token)
    print(f"Fetched presets: {len(preset_records)}", flush=True)
    current_version_ids = {
        version_id
        for preset in preset_records
        for version_id in record_ids((preset.get("fields", {}) or {}).get("current_version") or (preset.get("fields", {}) or {}).get("PresetVersion"))
    }
    print(f"Current version links: {len(current_version_ids)}", flush=True)
    version_records = {}
    for index, version_id in enumerate(sorted(current_version_ids), start=1):
        version_records[version_id] = get_record(env["FEISHU_APP_TOKEN"], env["FEISHU_VERSION_TABLE_ID"], version_id, auth_token, ["canonical_json", "preset_key", "version_id", "version_no"])
        if index % 20 == 0:
            print(f"Fetched current versions: {index}/{len(current_version_ids)}", flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    manifest: list[dict] = []
    summary = {"preset_records": len(preset_records), "downloaded": 0, "skipped": 0, "missing_current_version": 0, "missing_canonical_json": 0, "missing_pi_code": 0}
    for preset in preset_records:
        fields = preset.get("fields", {})
        pi_code = cell_text(fields.get("pi_code") or fields.get("pi_code_legacy"))
        current_ids = record_ids(fields.get("current_version") or fields.get("PresetVersion"))
        if not pi_code:
            summary["missing_pi_code"] += 1
            continue
        if not current_ids:
            summary["missing_current_version"] += 1
            continue
        version_id = current_ids[0]
        version = version_records.get(version_id)
        if not version:
            summary["missing_current_version"] += 1
            continue
        version_fields = version.get("fields", {})
        token, attachment_name = attachment_token(version_fields.get("canonical_json"))
        if not token:
            summary["missing_canonical_json"] += 1
            continue
        preset_key = cell_text(fields.get("preset_key") or version_fields.get("preset_key"))
        printer = cell_text(fields.get("printer"))
        slicer = cell_text(fields.get("slicer"))
        filename = safe_name(f"{version_id}_{preset_key or attachment_name}")
        if not filename.lower().endswith(".json"):
            filename += ".json"
        destination = args.output / safe_name(pi_code) / filename
        destination.parent.mkdir(parents=True, exist_ok=True)
        item = {"pi_code": pi_code, "preset_record_id": preset.get("record_id"), "version_record_id": version_id, "preset_key": preset_key, "printer": printer, "slicer": slicer, "source_attachment": attachment_name, "path": str(destination)}
        if destination.exists() and not args.force:
            summary["skipped"] += 1
            item["status"] = "skipped_existing"
        else:
            download(token, auth_token, destination)
            summary["downloaded"] += 1
            item["status"] = "downloaded"
        manifest.append(item)

    (args.output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({**summary, "output": str(args.output)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
