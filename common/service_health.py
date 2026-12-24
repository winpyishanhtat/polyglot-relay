"""Safe provider errors and passive readiness observations (no probe requests)."""
import threading
import time


def classify(exc):
    text = str(exc).lower()
    code = getattr(exc, "code", None)
    if "location" in text and "not supported" in text:
        kind, message, retry = "unsupported_location", "Provider does not support this network location.", False
    elif "no gemini api key" in text or "set gemini_api_key" in text:
        kind, message, retry = "missing_key", "Gemini API key is missing in this service. Check its container environment.", False
    elif code == 401 or "api_key_invalid" in text or "api key not valid" in text:
        kind, message, retry = "credentials", "Provider rejected the API key. Check the configured key.", False
    elif code == 403 or "permission_denied" in text:
        kind, message, retry = "permission", "Provider denied access. Check project permissions and billing.", False
    elif "perday" in text and "retrydelay" not in text:
        kind, message, retry = "daily_quota", "Daily provider quota exhausted. Wait for the quota reset.", False
    elif code == 429 or "resource_exhausted" in text:
        kind, message, retry = "rate_limit", "Provider rate limit reached. Wait before retrying.", True
    elif code == 404 or "not_found" in text:
        kind, message, retry = "model", "Configured model is unavailable. Check the model name and access.", False
    elif isinstance(exc, (TimeoutError, ConnectionError, OSError)) or any(x in text for x in ("timeout", "timed out", "connection", "disconnected")):
        kind, message, retry = "network", "Provider connection failed or timed out. Check the network and retry.", True
    elif code in (500, 502, 503, 504) or "unavailable" in text:
        kind, message, retry = "overloaded", "Provider is temporarily unavailable. Retry later.", True
    elif code == 400:
        kind, message, retry = "invalid_request", "Provider rejected the request. Check model and input settings.", False
    else:
        kind, message, retry = "unknown", "Service request failed. Inspect server logs for details.", False
    return {"error_code": kind, "detail": message, "retryable": retry}


_lock = threading.Lock()
_observations = {}


def observe(language, error=None):
    with _lock:
        _observations[language] = {"status": "blocked" if error else "available",
            "checked_at": time.time(), **(classify(error) if error else {"detail": "Last transcription request succeeded."})}


def observations():
    with _lock:
        return {key: dict(value) for key, value in _observations.items()}
