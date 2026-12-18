# preset-worker

Install the package in development mode:

```powershell
pip install -e .
```

Preview and apply the PI Code x Printer CoverageTarget synchronization:

```powershell
coverage-sync --dry-run
coverage-sync --apply
```

The synchronization reads `FEISHU_PI_CODE_TABLE_ID`,
`FEISHU_PRINTER_TABLE_ID`, and `FEISHU_COVERAGE_TARGET_TABLE_ID`. It stops
without writes when source data or the CoverageTarget schema fails validation.
Writes are limited to the `pi_code` and `printer` fields; formula-based `active`,
lookup, key, importance, owner, target-date, and notes fields are left alone.
CoverageTarget records outside the current enabled PI Code x Printer matrix are
deleted when using `--apply`; `--dry-run` reports them as `records_to_delete`.

Run a single Submission operation:

```powershell
preset-worker enrich <submission_id>
preset-worker publish <submission_id>
preset-worker backfill-base-version-no-text

Run the polling Worker:

```powershell
preset-worker run
```

Runtime configuration is read from `.env`:

```env
PRESET_WORKER_POLL_INTERVAL=10
PRESET_WORKER_BATCH_SIZE=20
```

The Worker processes `PREVIEW_REQUESTED` preview candidates, `VALIDATING`
enrichment candidates, and `APPROVING` publication candidates serially. P6
assumes only one production Worker
instance operates on the same Bitable workflow.
```

The commands read the existing `.env` configuration. Use `--env path\to\.env`
to select another configuration file.

`backfill-base-version-no-text` repairs only empty historical UPDATE snapshots
from the linked PresetVersion and is safe to run repeatedly. Use `--limit` to
bound one run.

Backfill historical slicer versions (the default command writes only the
`slicer_version` field; use `--dry-run` to preview):

```powershell
python scripts/backfill_slicer_version.py --dry-run --limit 10
python scripts/backfill_slicer_version.py --limit 10
python scripts/backfill_slicer_version.py --overwrite --slicer PrusaSlicer
python scripts/backfill_slicer_version.py --refresh-cache --dry-run --limit 10
python scripts/backfill_slicer_version.py --refresh-repository SoftFever/OrcaSlicer --dry-run --slicer OrcaSlicer
```

The script compares each Submission `created_at` with official GitHub release
publication times, falling back to annotated-tag or commit times. Supported
repository mappings can be replaced with a JSON object in
`SLICER_REPOSITORIES_JSON`; GitHub authentication uses `GITHUB_TOKEN` or the
existing `GIT_ACCESS_TOKEN` environment variable.

GitHub metadata is cached locally in `.cache/slicer-version-github.json` for
24 hours by default. Use `--cache-ttl-hours 168` to change the TTL,
`--refresh-cache` to reload it, or `--no-cache` to disable local caching.
Use `--refresh-repository owner/repo` to refresh only one repository while
preserving the other cached repositories.

Analyze and backfill the important parameter columns in the Submission table
(dry-run by default):

```powershell
python scripts/backfill_submission_parameters.py --report reports/submission_parameter_backfill.json
python scripts/backfill_submission_parameters.py --apply --report reports/submission_parameter_backfill.json
```

The script reads `canonical_json` first and falls back to `preset data`. It
maps `fan_cooling`, `fan_max`, `slow_down`, `fan_min`, `nozzle_temp`,
`bed_temp`, `chamber_temp`, `MVS`, and `flow_ratio` using the slicer-specific
names documented in the generated report. Multi-slot arrays use slot 0 by
default; use `--slot-index N` for another slot. Existing non-empty fields are
preserved unless `--overwrite` is supplied. Records without an attachment or
without a particular source parameter are reported and are not fabricated.

Install a Linux systemd service from the repository root (the script must run
as root and expects an existing `.env` file):

```bash
sudo bash scripts/install_systemd_service.sh
sudo systemctl enable --now preset-worker.service
sudo journalctl -u preset-worker.service -f
```

The installer also creates `preset-worker-coverage.service` and
`preset-worker-coverage.timer`. The timer runs `coverage-sync --apply` once
after boot and then every 10 minutes by default, independently from the
Submission worker. Customize the interval with `--coverage-interval`, for
example `--coverage-interval 30min`.

When run through `sudo`, the installer runs the service as the original
invoking user, so a project under that user's home directory is accessible.
It creates or reuses `.venv`, installs the package in editable mode, and writes
`/etc/systemd/system/preset-worker.service`. Use `--user`, `--env-file`, or
`--venv-dir` to customize the deployment; use `--start` to enable and restart
the service as part of installation.

The service user must be able to traverse the project directory and read the
`.env` file. For a project under a private home directory, either deploy it
under `/opt/preset-worker` or install with an existing account that has access:

```bash
sudo bash scripts/install_systemd_service.sh --project-dir /opt/preset-worker
# or, if the project remains in /home/deploy/preset-worker:
sudo bash scripts/install_systemd_service.sh --user deploy --group deploy
```
