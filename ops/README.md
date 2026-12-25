# Diagnostics

Run `node ops/probe.mjs http://127.0.0.1:8000 20 /health` for API liveness.
Pass the frontend origin without a path for the frontend check. The probe exits
nonzero on timeout, redirect, non-OK status or an invalid health response.
API logs include the rolling p95 over up to 256 requests per route per process.
Stream durations include the entire response. Health latency alone does not
measure model or database performance.

For optional tracing install backend/requirements-tracing.txt in the API environment,
set OTEL_SERVICE_NAME, OTEL_EXPORTER_OTLP_ENDPOINT to a trusted collector,
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf and OTEL_METRICS_EXPORTER=none.
Prefix the existing uvicorn command with `opentelemetry-instrument`.
Keep header capture disabled. Review query strings and redact sensitive attributes
at the collector before exporting. Use a local collector for private workloads.

## Online SQLite backups

Run `python ops/backup.py /private/backups backend/auth.db backend/sample.db --daily` under a supervisor
with access to the live SQLite files and a separate protected backup volume.
Replace the example paths with the configured paths. Omit --daily for a single run.
The script refuses missing sources and verifies each snapshot before publishing.
It never deletes backups. Monitor available disk and set an appropriate retention policy.
Each file is consistent on its own. Use provider snapshots for external databases.
