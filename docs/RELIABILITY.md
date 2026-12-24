# Readiness, failures, and retries

Connection indicators describe the broker/worker network. The separate translation
service indicator describes the latest completed or failed request for that language.
Speech AI readiness is shown for the selected source language. Missing credentials
are detected locally; configured credentials are not assumed to work.

Readiness is passive: no paid probe requests are sent. An untested service has no
observed result, and an observation older than five minutes is marked stale. An
available result is evidence of the last request, not a guarantee for the next one.
Translation observations describe the actual backend used, including mock or local
translation when those modes are enabled. Speech observations describe Gemini;
Whisper fallback availability is indicated separately.

Failures distinguish missing/invalid credentials, permissions, unsupported location,
unavailable model, daily quota, rate limits, network problems, and provider overload.
Public messages use fixed explanations and do not echo raw provider responses or keys.
Temporary failures use the existing bounded retry/backoff mechanism; known permanent
failures do not automatically move to another worker. Unknown failures require inspection.

Each failed caption row offers **Retry failed translations**. Fix configuration or
wait for quota recovery first. The server selects only failed targets, reuses the
original caption ID and source text, and preserves completed languages. Requests use
the existing access-token, origin and rate-limit checks. Duplicate clicks are rejected
while the retry is queued. Retries are available for captions retained in the current
room's in-memory chunk table; historical captions restored from disk are not retryable.

After updating code, rebuild the running real-translation stack:

```powershell
docker compose -f compose.yaml -f compose.real.yaml up --build -d
```

Refresh the browser. Existing containers must be rebuilt to include the Python and
JavaScript changes. No API key needs to be copied into source code.
