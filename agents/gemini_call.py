"""Every Gemini request of the workflow goes through here (I16).

Why: google-genai retried silently (the Backend client sent up to 3 requests per
visible call, even on a daily-quota 429), the Orchestrator retried every error 3
times, and nobody set a timeout. On the free tier (20 requests per day) each
hidden request costs quota, and the run log could not show what happened.

Rules:
- The library never retries; a request waits at most TIMEOUT_SECONDS.
- 503 / 500 / 504 / timeout / connection error: ONE visible retry after
  RETRY_WAIT_SECONDS, with a printed line.
- 429 (quota): never retried. A clear message says which quota and when it resets.
- Every call, also a failed one, gets an LlmUsage with attempts, duration and wait.
- Ctrl+C (KeyboardInterrupt) is never caught here, also not during the wait.
"""

import re
import time
from datetime import datetime, timedelta

import httpx
from google import genai
from google.genai import errors, types

from agents.agent_contracts import LlmUsage, llm_usage_from_response

TIMEOUT_SECONDS = 300
RETRY_WAIT_SECONDS = 30
RETRY_CODES = (500, 503, 504)

# Replaced in the tests, so no test ever waits.
wait = time.sleep
clock = time.monotonic


def make_client(api_key):
    """A Gemini client without library retries and with a timeout (in milliseconds)."""
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=TIMEOUT_SECONDS * 1000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


class GeminiCallError(RuntimeError):
    """A Gemini request failed for an external reason, not because of the agent."""

    def __init__(self, message, usage, kind):
        super().__init__(message)
        self.usage = usage
        self.kind = kind


def failure_kind(error):
    """'429', '503', '500', '504', 'timeout' or 'connection'; None for other errors."""
    if isinstance(error, errors.APIError):
        return str(error.code) if error.code == 429 or error.code in RETRY_CODES else None
    if isinstance(error, httpx.TimeoutException):
        return "timeout"
    if isinstance(error, httpx.ConnectError):
        return "connection"
    return None


def parse_duration(text):
    """Seconds from '67658s' or '18h47m38.88s'; None if there is no duration."""
    match = re.fullmatch(r"\s*(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?\s*", text or "")
    if not match or not any(match.groups()):
        return None
    hours, minutes, seconds = (float(value) if value else 0.0 for value in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def quota_details(error):
    """(quota text, seconds until reset or None), read from a 429 answer."""
    body = error.details if isinstance(error.details, dict) else {}
    details = (body.get("error") or {}).get("details") or []
    quota_id, limit, delay = "", None, None
    for item in details if isinstance(details, list) else []:
        if not isinstance(item, dict):
            continue
        for violation in item.get("violations") or []:
            quota_id = violation.get("quotaId", quota_id)
            limit = violation.get("quotaValue", limit)
        if "retryDelay" in item:
            delay = parse_duration(item["retryDelay"])
    if delay is None:
        match = re.search(r"retry in ([\dhms.]+?)s?\.", error.message or "")
        delay = parse_duration(match.group(1) + "s") if match else None

    words = [
        "daily" if "PerDay" in quota_id else "per-minute" if "PerMinute" in quota_id else "",
        "free-tier" if "FreeTier" in quota_id else "",
        "quota",
        f"({limit} requests)" if limit else "",
    ]
    return " ".join(word for word in words if word), delay


def reset_text(delay):
    if delay is None:
        return "The reset time was not given."
    minutes = round(delay / 60)
    at = (datetime.now() + timedelta(seconds=delay)).strftime("%H:%M")
    return f"It resets in about {minutes // 60} h {minutes % 60} min (about {at})."


def failure_message(kind, error, usage):
    label = f"external: Gemini {kind} (not an agent failure)"
    tries = f"{usage.attempts} attempt{'s' if usage.attempts != 1 else ''} in {usage.duration_seconds:.0f} s"
    if kind == "429":
        quota, delay = quota_details(error)
        return f"{label}: the {quota} is used up. {reset_text(delay)} No retry was sent ({tries})."
    reason = {
        "timeout": f"no answer within {TIMEOUT_SECONDS} s",
        "connection": "Gemini could not be reached",
    }.get(kind, "the model is overloaded or unavailable")
    return f"{label}: {reason} ({tries}, waited {usage.waited_seconds:.0f} s). Try again later. Details: {error}"


def call_gemini(client, **request):
    """One Gemini request (plus at most one visible retry). Returns (response, LlmUsage).

    Raises GeminiCallError for 429/5xx/timeout/connection; other errors are raised unchanged.
    """
    start, waited, attempt = clock(), 0.0, 0
    while True:
        attempt += 1
        try:
            response = client.models.generate_content(**request)
        except Exception as error:  # KeyboardInterrupt is not an Exception: Ctrl+C still stops the run
            kind = failure_kind(error)
            if kind is None:
                raise
            if kind != "429" and attempt == 1:
                print(
                    f"Gemini failed ({kind}, external, not an agent failure). "
                    f"Waiting {RETRY_WAIT_SECONDS} s, then one retry (attempt 2 of 2)..."
                )
                wait(RETRY_WAIT_SECONDS)
                waited += RETRY_WAIT_SECONDS
                continue
            usage = LlmUsage(
                requests=attempt, prompt_tokens=None, output_tokens=None, total_tokens=None,
                attempts=attempt, duration_seconds=round(clock() - start, 1), waited_seconds=waited, error=kind,
            )
            raise GeminiCallError(failure_message(kind, error, usage), usage, kind) from error

        usage = llm_usage_from_response(response).model_copy(update={
            "requests": attempt,
            "attempts": attempt,
            "duration_seconds": round(clock() - start, 1),
            "waited_seconds": waited,
        })
        print(f"Gemini answered in {usage.duration_seconds:.1f} s ({attempt} attempt{'s' if attempt != 1 else ''}).")
        return response, usage


def call_gemini_for(agent, **request):
    """call_gemini, and keep the usage on agent.last_llm_usage, also when the call failed."""
    try:
        response, agent.last_llm_usage = call_gemini(agent.client, **request)
    except GeminiCallError as error:
        agent.last_llm_usage = error.usage
        raise
    return response
