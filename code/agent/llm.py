"""Model client: structured JSON calls with a disk cache and usage accounting.

Provider is chosen by CAMPAIGN_AGENT_PROVIDER: `gemini` (default; google-genai SDK, GEMINI_API_KEY)
or `anthropic` (anthropic SDK, ANTHROPIC_API_KEY). Callers pass provider-neutral content blocks:
    {"type": "text", "text": ...}
    {"type": "image", "media_type": "image/jpeg", "data": <base64>}
    {"type": "video", "media_type": "video/mp4", "path": <file>}      (Gemini only)

- Every call asks for JSON matching a schema, so replies parse directly.
- Replies are cached on disk by a hash of (provider, model, effort, system, content, schema). A rerun
  replays the cached reply; the entry keeps its original token usage for the usage report.
- Each use (fresh or replayed) is appended to `runs/usage.jsonl` with the run ID.
- A blocked or truncated reply returns None and is not cached; callers fall back to deterministic output.
- Without credentials, or with CAMPAIGN_AGENT_OFFLINE=1, `available()` is False.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import config

RUN_ID = os.environ.get("CAMPAIGN_AGENT_RUN_ID") or time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
ANTHROPIC_FALLBACK_BETA = "server-side-fallback-2026-07-01"
GEMINI_THINKING = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH", "xhigh": "HIGH", "max": "HIGH"}

_client = None
_disabled_reason: str | None = None
_client_lock = threading.Lock()
_tls = threading.local()


def last_call() -> dict | None:
    """Model and token usage of this thread's last successful call_json (fresh or replayed)."""
    return getattr(_tls, "last", None)
_log_lock = threading.Lock()


# ------------------------------------------------------------------ availability
def available() -> bool:
    global _disabled_reason
    if config.OFFLINE or os.environ.get("CAMPAIGN_AGENT_OFFLINE") == "1":
        _disabled_reason = "CAMPAIGN_AGENT_OFFLINE=1"
        return False
    if _disabled_reason:
        return False
    try:
        _get_client()
        return True
    except Exception as e:
        _disabled_reason = f"{type(e).__name__}: {e}"
        return False


def disabled_reason() -> str | None:
    return _disabled_reason


def supports_video() -> bool:
    return config.PROVIDER == "gemini"


def _get_client():
    with _client_lock:
        return _make_client()


def _make_client():
    global _client
    if _client is not None:
        return _client
    if config.PROVIDER == "gemini":
        from google import genai
        from google.genai import types
        key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            raise RuntimeError("no Gemini credentials (set GEMINI_API_KEY in .env)")
        _client = genai.Client(api_key=key, http_options=types.HttpOptions(
            timeout=300_000,
            retry_options=types.HttpRetryOptions(attempts=6, initial_delay=2.0, max_delay=60.0,
                                                 http_status_codes=[500, 502, 503, 504])))
    elif config.PROVIDER == "anthropic":
        import anthropic
        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            raise RuntimeError("no Anthropic credentials (set ANTHROPIC_API_KEY in .env)")
        _client = anthropic.Anthropic(max_retries=4)
    else:
        raise RuntimeError(f"unknown provider {config.PROVIDER!r}")
    return _client


# ------------------------------------------------------------------ cache key
def _key(*parts: Any) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(json.dumps(p, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:32]


def _key_content(content: list[dict]) -> list:
    out = []
    for b in content:
        if b["type"] == "image":
            out.append({"image_sha": hashlib.sha256(b["data"].encode()).hexdigest()})
        elif b["type"] == "video":
            out.append({"video_sha": hashlib.sha256(Path(b["path"]).read_bytes()).hexdigest()})
        else:
            out.append(b)
    return out


# ------------------------------------------------------------------ public call
def call_json(purpose: str, system: str, content: list[dict], schema: dict, case_id: str | None = None,
              max_tokens: int = 16000, effort: str | None = None) -> dict | None:
    """One structured call. Returns parsed JSON, or None if blocked, truncated or failed.

    Cached replies from any configured model are reused. With several Gemini models configured, a
    model whose daily quota is used up is skipped and the next one is tried.
    """
    effort = effort or config.EFFORT
    kc = _key_content(content)
    config.LLM_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    def path_for(m):
        return config.LLM_CACHE_DIR / f"{_key(config.PROVIDER, m, effort, system, kc, schema)}.json"

    for m in config.model_names():
        if path_for(m).exists():
            entry = json.loads(path_for(m).read_text(encoding="utf-8"))
            _log_usage(purpose, case_id, entry["model"], entry["usage"], cached=True, ok=True)
            _tls.last = {"model": entry["model"], "usage": entry["usage"]}
            return entry["result"]

    while available():
        model = _next_model()
        if model is None:
            return None
        call = _call_gemini if config.PROVIDER == "gemini" else _call_anthropic
        _throttle()
        started = time.time()
        try:
            result, usage, model_used, error = call(model, system, content, schema, max_tokens, effort)
        except _DailyQuota as q:
            _log_error(purpose, case_id, f"{model}: daily free-tier quota used up ({q}); trying next model")
            _mark_exhausted(model)
            continue
        if usage:
            usage["seconds"] = round(time.time() - started, 1)
        if error:
            _log_error(purpose, case_id, f"{model}: {error}")
        if result is None:
            if usage:
                _log_usage(purpose, case_id, model_used, usage, cached=False, ok=False)
            return None
        path_for(model).write_text(json.dumps({"provider": config.PROVIDER, "model": model_used, "usage": usage,
                                               "result": result, "purpose": purpose, "case_id": case_id},
                                              ensure_ascii=False, indent=1), encoding="utf-8")
        _log_usage(purpose, case_id, model_used, usage, cached=False, ok=True)
        _tls.last = {"model": model_used, "usage": usage}
        return result
    return None


# ------------------------------------------------------------------ pacing and model failover
class _DailyQuota(Exception):
    pass


_exhausted: set[str] = set()
_pace_lock = threading.Lock()
_next_slot = [0.0]


def _next_model() -> str | None:
    global _disabled_reason
    with _pace_lock:
        for m in config.model_names():
            if m not in _exhausted:
                return m
        _disabled_reason = "daily quota used up on every configured model"
        return None


def _mark_exhausted(model: str) -> None:
    with _pace_lock:
        _exhausted.add(model)


def _throttle() -> None:
    """Space request starts so the run stays under CAMPAIGN_AGENT_RPM requests per minute."""
    if config.RPM <= 0:
        return
    with _pace_lock:
        now = time.time()
        wait = max(0.0, _next_slot[0] - now)
        _next_slot[0] = max(now, _next_slot[0]) + 60.0 / config.RPM
    if wait:
        time.sleep(wait)


def _quota_info(e) -> tuple[bool, float]:
    """(is_daily_quota, retry_delay_seconds) from a Gemini 429 error."""
    d = json.dumps(getattr(e, "details", None) or {}, default=str)
    daily = "PerDay" in d
    m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', d)
    return daily, float(m.group(1)) if m else 30.0


# ------------------------------------------------------------------ Gemini
def _call_gemini(model, system, content, schema, max_tokens, effort):
    import httpx
    from google.genai import errors, types
    client = _get_client()
    parts = []
    for b in content:
        if b["type"] == "text":
            parts.append(types.Part.from_text(text=b["text"]))
        elif b["type"] == "image":
            parts.append(types.Part.from_bytes(data=base64.standard_b64decode(b["data"]), mime_type=b["media_type"]))
        elif b["type"] == "video":
            parts.append(types.Part.from_bytes(data=Path(b["path"]).read_bytes(), mime_type=b["media_type"]))
    cfg = types.GenerateContentConfig(
        system_instruction=system,
        response_mime_type="application/json",
        response_json_schema=schema,
        max_output_tokens=max_tokens,
        thinking_config=types.ThinkingConfig(thinking_level=GEMINI_THINKING.get(effort, "MEDIUM")),
    )
    resp = None
    for attempt in range(6):
        try:
            resp = client.models.generate_content(model=model, contents=[types.Content(role="user", parts=parts)],
                                                  config=cfg)
            break
        except errors.ClientError as e:  # 4xx
            if e.code == 429:
                daily, delay = _quota_info(e)
                if daily or delay > 600:
                    raise _DailyQuota(f"retry in {delay:.0f}s")
                if attempt < 5:
                    time.sleep(min(delay + 1, 90))
                    continue
            if e.code in (401, 403):
                global _disabled_reason
                _disabled_reason = f"Gemini {e.code}: {(e.message or '')[:120]}"
            return None, None, model, f"Gemini client error {e.code}: {e.message}"
        except errors.ServerError as e:
            if attempt < 5:
                time.sleep(5 * (attempt + 1))
                continue
            return None, None, model, f"Gemini server error {e.code}: {e.message}"
        except (httpx.TransportError, ConnectionError) as e:  # dropped connection, timeout
            if attempt < 5:
                time.sleep(5 * (attempt + 1))
                continue
            return None, None, model, f"connection error: {type(e).__name__}: {e}"
        except errors.APIError as e:
            return None, None, model, f"Gemini API error {e.code}: {e.message}"
    if resp is None:
        return None, None, model, "Gemini rate limit: retries used up"

    u = resp.usage_metadata
    prompt = (u.prompt_token_count or 0) if u else 0
    cached = (u.cached_content_token_count or 0) if u else 0
    usage = {
        "input_tokens": prompt - cached,
        "output_tokens": ((u.candidates_token_count or 0) + (u.thoughts_token_count or 0)) if u else 0,
        "thinking_tokens": (u.thoughts_token_count or 0) if u else 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": cached,
    }
    model_used = getattr(resp, "model_version", None) or model
    if resp.prompt_feedback and resp.prompt_feedback.block_reason:
        return None, usage, model_used, f"prompt blocked: {resp.prompt_feedback.block_reason}"
    cand = resp.candidates[0] if resp.candidates else None
    reason = cand.finish_reason.name if cand and cand.finish_reason else "UNKNOWN"
    if reason != "STOP":
        return None, usage, model_used, f"finish_reason {reason}"
    try:
        return json.loads(resp.text), usage, model_used, None
    except (json.JSONDecodeError, TypeError, ValueError):
        return None, usage, model_used, "reply was not valid JSON"


# ------------------------------------------------------------------ Anthropic
def _call_anthropic(model, system, content, schema, max_tokens, effort):
    import anthropic
    client = _get_client()
    blocks = []
    for b in content:
        if b["type"] == "text":
            blocks.append({"type": "text", "text": b["text"]})
        elif b["type"] == "image":
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": b["media_type"], "data": b["data"]}})
        else:
            return None, None, model, "video input is not supported by this provider"
    try:
        response = client.beta.messages.create(
            model=model, max_tokens=max_tokens,
            betas=[ANTHROPIC_FALLBACK_BETA], fallbacks="default",
            cache_control={"type": "ephemeral"}, system=system,
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": blocks}],
        )
    except anthropic.BadRequestError as e:
        return None, None, model, f"bad request: {e.message}"
    except anthropic.AuthenticationError as e:
        global _disabled_reason
        _disabled_reason = f"authentication failed: {e.message}"
        return None, None, model, _disabled_reason
    except anthropic.RateLimitError as e:
        return None, None, model, f"rate limited after retries: {e.message}"
    except anthropic.APIStatusError as e:
        return None, None, model, f"API error {e.status_code}: {e.message}"
    except anthropic.APIConnectionError as e:
        return None, None, model, f"connection error: {e}"
    u = response.usage
    usage = {
        "input_tokens": getattr(u, "input_tokens", 0) or 0,
        "output_tokens": getattr(u, "output_tokens", 0) or 0,
        "thinking_tokens": None,
        "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
        "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
    }
    model_used = getattr(response, "model", model)
    if response.stop_reason == "refusal":
        cat = getattr(getattr(response, "stop_details", None), "category", None)
        return None, usage, model_used, f"refusal (category={cat})"
    if response.stop_reason == "max_tokens":
        return None, usage, model_used, "hit max_tokens"
    text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), None)
    try:
        return json.loads(text), usage, model_used, None
    except (json.JSONDecodeError, TypeError):
        return None, usage, model_used, "reply was not valid JSON"


# ------------------------------------------------------------------ usage log
def _append(record: dict) -> None:
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _log_lock, open(config.USAGE_LOG, "a", encoding="utf-8", newline="\n") as f:
        f.write(line)


def log_replay(purpose, case_id, model, usage) -> None:
    """Record a reply reused from another cache (e.g. the creative index) in this run's usage log."""
    _log_usage(purpose, case_id, model, usage, cached=True, ok=True)


def _log_usage(purpose, case_id, model, usage, cached, ok) -> None:
    _append({"run_id": RUN_ID, "provider": config.PROVIDER, "purpose": purpose, "case_id": case_id,
             "model": model, "cached": cached, "ok": ok, **usage})


def _log_error(purpose, case_id, message) -> None:
    _append({"run_id": RUN_ID, "provider": config.PROVIDER, "purpose": purpose, "case_id": case_id,
             "error": message})
