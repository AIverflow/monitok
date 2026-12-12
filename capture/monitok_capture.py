"""
mitmproxy addon: capture LLM API traffic transparently.

Runs under mitmdump, as a regular proxy or with `--mode transparent` (nftables
redirect scoped to LLM provider IPs, see monitok-nft.sh), or under mitmweb. For every
request/response to a known LLM provider host that names a model (request body,
query string or response) it writes one JSONL line to
  ~/.local/share/monitok/logs/<YYYY-MM-DD>.jsonl
Calls to those hosts with no model anywhere (telemetry, /models probes, pages)
write no line: they are only counted per host in skipped-<YYYY-MM-DD>.json,
next to the log (never read as a request: not a *.jsonl file).

Each line:
   ts, host, method, path, status, latency_s,
   model, provider, request_msgs,
   prompt_tokens, completion_tokens, total_tokens, cached_tokens,
   reasoning_tokens, cache_read_input_tokens, cache_creation_input_tokens,
   key_fp (SHA-256/16 hex fingerprint of the auth credential, never the secret)
plus limits (subscription windows: percent used, reset time), only when the
provider sent them with that response.

Cost is deliberately NOT computed here. Pricing is the application's job
(Monitok), which keeps a dated price history and applies
the rate effective at each record's timestamp — capture stays honest and
only records what the provider actually returned: token counts.
"""

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode

LOG_DIR = os.environ.get(
    "MONITOK_LOG_DIR",
    os.path.join(os.path.expanduser("~"), ".local", "share", "monitok", "logs"),
)

# Host substrings that identify LLM API endpoints.
LLM_HOSTS = (
    "openai.com",
    "chatgpt.com",     # ChatGPT subscription backend (backend-api/codex, OAuth)
    "anthropic.com",
    "openrouter.ai",
    "deepseek.com",
    "nousresearch.com",
    "together.xyz",
    "api.groq.com",
    "perplexity.ai",
    "api.mistral.ai",
    "cohere.ai",
    "fireworks.ai",
    "x.ai",
    "googleapis.com",   # generativelanguage / vertex / cloudcode-pa (Antigravity)
    "opencode.ai",      # opencode-go relay (https://opencode.ai/zen/go/v1)
    "githubcopilot.com",
    "githubusercontent.com",  # copilot-proxy
    "cursor.sh",
    "huggingface.co",
    "cerebras.ai",
    "deepinfra.com",
    "nebius.com",
    "siliconflow.cn",
    "moonshot.ai",
    "codeium.com",
    "supermaven.com",
    "openai.azure.com",
    "ai21.com",
    "cohere.com",
    "anyscale.com",
    "replicate.com",
    # Added 2026-10-05: hosts declared by Hermes model-provider plugins.
    "vercel.sh",        # ai-gateway
    "arcee.ai",
    "fireworks.ai",
    "gmi-serving.com",
    "kilo.ai",
    "minimax",
    "novita.ai",
    "stepfun.ai",
    "upstage.ai",
    "xiaomimimo.com",
    "z.ai",
    "bedrock-runtime",  # AWS Bedrock runtime (SigV4)
    "aliyuncs.com",     # dashscope / qwen coding plans
    "qwen.ai",          # portal.qwen.ai (qwen-oauth)
    "nvidia.com",
    "ollama.com",
)

# Host substring -> provider name, checked before the generic suffix list below
# (for hosts whose domain does not contain the provider's own name).
HOST_PROVIDER_ALIASES = (
    ("chatgpt.com", "openai"),     # ChatGPT subscription rides OpenAI's backend
    ("arcee.ai", "arcee"),
    ("aliyuncs.com", "qwen"),      # dashscope = Qwen models
    ("portal.qwen.ai", "qwen"),
    ("z.ai", "zai"),
    ("minimax", "minimax"),
    ("novita.ai", "novita"),
    ("stepfun.ai", "stepfun"),
    ("upstage.ai", "upstage"),
    ("xiaomimimo.com", "xiaomi"),
    ("ollama.com", "ollama"),
    ("nvidia.com", "nvidia"),
    ("vercel.sh", "vercel"),
    ("gmi-serving.com", "gmi"),
    ("kilo.ai", "kilo"),
    ("bedrock-runtime", "bedrock"),
)


# Connection-local limits. On exhaustion stop capturing this connection rather
# than evict dedup IDs and silently count a replay twice. Reconnect resets state.
_WS_MAX_ACTIVE = 128
_WS_MAX_COMPLETED = 4096
_WS_ACTIVE_TTL = 3600.0
_WS_MAX_MESSAGE_BYTES = 4 * 1024 * 1024
# Server event types after which waiting subscription limits are stale.
_WS_END_EVENTS = ("response.completed", "response.failed", "response.incomplete",
                  "response.cancelled", "error")
_WS_ENDPOINTS = {
    ("api.openai.com", "/v1/responses"),
    ("chatgpt.com", "/backend-api/codex/responses"),
}


def _ws_host(flow):
    host = flow.request.headers.get("Host", "") or ""
    sni = (flow.server_conn.sni or "") if flow.server_conn else ""
    return (host or sni or flow.request.host or "").lower().removesuffix(":443")


def _ws_endpoint(flow):
    return (_ws_host(flow), (flow.request.path or "").split("?")[0]) in _WS_ENDPOINTS


def _ws_label(value):
    return value if isinstance(value, str) and 0 < len(value) <= 256 else None


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _ws_usage(value):
    """Keep numeric usage facts only; never persist arbitrary event fields."""
    if not isinstance(value, dict):
        return {}
    usage = {}
    for key in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens",
                "total_tokens", "cached_tokens", "reasoning_tokens",
                "cache_read_input_tokens", "cache_creation_input_tokens"):
        count = value.get(key)
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            usage[key] = count
    for key, field in (("input_tokens_details", "cached_tokens"),
                       ("prompt_tokens_details", "cached_tokens"),
                       ("output_tokens_details", "reasoning_tokens"),
                       ("completion_tokens_details", "reasoning_tokens")):
        details = value.get(key)
        count = details.get(field) if isinstance(details, dict) else None
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            usage[key] = {field: count}
    return usage


def _provider_for(host):
    h = host.lower()
    for sub, name in HOST_PROVIDER_ALIASES:
        if sub in h:
            return name
    for name in ("openai", "anthropic", "openrouter", "deepseek", "nous",
                 "together", "groq", "perplexity", "mistral", "cohere",
                 "fireworks", "x.ai", "google", "azure", "opencode",
                 "copilot", "cursor", "huggingface", "cerebras",
                 "deepinfra", "nebius", "siliconflow", "moonshot",
                 "codeium", "supermaven"):
        if name in h:
            return name
    return h


def _is_llm_host(host):
    h = (host or "").lower()
    return any(s in h for s in LLM_HOSTS)


def _extract_model(req_body, query_string=""):
    """(model, n_msgs) from the request body, query-param model fallback.

    Prompt text is deliberately NOT extracted: the capture records counts,
    never content (prompt_preview removed 2026-10-04).
    """
    try:
        data = json.loads(req_body)
    except Exception:
        data = None
    model = None
    n_msgs = None
    if isinstance(data, dict):
        model = data.get("model")
        raw_input = data.get("input", None)
        if isinstance(raw_input, str):
            # Responses API with plain-string input: one logical message.
            n_msgs = 1
        else:
            messages = data.get("messages") or raw_input or []
            try:
                n_msgs = len(messages)
            except Exception:
                n_msgs = 0
    if not model and query_string:
        try:
            qs = query_string[1:] if query_string.startswith("?") else query_string
            for k, v in parse_qsl(qs, keep_blank_values=True):
                if k in ("model", "modelId", "deployment"):
                    model = v or None
                    if model:
                        break
        except Exception:
            pass
    return model, n_msgs


def _usage_from_event(c):
    """Usage object from one decoded SSE/JSON event dict, or None.

    Covers three shapes: OpenAI-style top-level ``usage`` (chat/completions),
    Responses API ``response.usage`` (``response.completed`` event), and
    Anthropic ``message.usage`` (``message_start`` event).
    """
    if not isinstance(c, dict):
        return None
    u = c.get("usage")
    if isinstance(u, dict):
        return u
    for key in ("response", "message"):
        nested = c.get(key)
        if isinstance(nested, dict):
            u = nested.get("usage")
            if isinstance(u, dict):
                return u
    return None


def _reported_cost_from_usage(usage):
    """OpenRouter's explicit total request charge, expressed in USD."""
    if not isinstance(usage, dict):
        return None
    value = usage.get("cost")
    if not _finite_number(value) or value < 0:
        return None
    return value


def _extract_reported_cost(resp_body):
    """Extract explicit usage.cost from JSON or SSE; return USD or None."""
    try:
        data = json.loads(resp_body)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        return _reported_cost_from_usage(_usage_from_event(data))
    if isinstance(resp_body, str) and "cost" in resp_body:
        found = None
        for line in resp_body.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[len("data:"):].strip()
            if chunk in ("[DONE]", ""):
                continue
            try:
                event = json.loads(chunk)
            except (TypeError, ValueError):
                continue
            cost = _reported_cost_from_usage(_usage_from_event(event))
            if cost is not None:
                found = cost
        return found
    return None


def _usage_tuple(u):
    if "prompt_tokens" in u or "completion_tokens" in u:
        return (
            u.get("prompt_tokens"),
            u.get("completion_tokens"),
            u.get("total_tokens"),
            _extract_cached(u),
        )
    if "input_tokens" in u or "output_tokens" in u:
        return (
            u.get("input_tokens"),
            u.get("output_tokens"),
            u.get("total_tokens"),
            _extract_cached(u),
        )
    return None


def _extract_usage(resp_body):
    """Return (prompt_tokens, completion_tokens, total_tokens, cached_tokens)
    or Nones."""
    # OpenAI-style
    try:
        data = json.loads(resp_body)
    except Exception:
        data = None
    if isinstance(data, dict):
        u = _usage_from_event(data)
        if u is not None:
            t = _usage_tuple(u)
            if t is not None:
                return t
    # Streaming SSE: scan for a usage chunk
    if isinstance(resp_body, str) and "usage" in resp_body:
        first = None
        for line in resp_body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                chunk = line[len("data:"):].strip()
                if chunk in ("[DONE]", ""):
                    continue
                try:
                    c = json.loads(chunk)
                except Exception:
                    continue
                u = _usage_from_event(c)
                if u is not None:
                    t = _usage_tuple(u)
                    if t is not None:
                        # Anthropic message_start carries only input_tokens;
                        # keep scanning for the final message_delta usage,
                        # then merge its input_tokens in.
                        if c.get("type") == "message_start":
                            first = t
                            continue
                        if first is not None:
                            # Anthropic delta usage carries completion tokens
                            # but its input_tokens may be None OR 0 — either
                            # way the start's prompt count wins. Cached counts
                            # from both events sum (no clobbering).
                            t = (
                                t[0] or first[0],
                                t[1] or first[1],
                                t[2] or first[2],
                                _merge_cached(first[3], t[3]),
                            )
                        return t
        # Fallback: only a message_start usage was seen (input tokens).
        if first is not None:
            return first
    return None, None, None, None


def _merge_cached(a, b):
    """Merge cached-token counts from Anthropic start + delta usages.

    Either side may be None (absent). message_delta usage is CUMULATIVE
    (Anthropic streaming docs) and may repeat the start's cache counts, so
    summing double-counted them (~2.3x vs ccusage). Counts only grow within
    a stream, so max() is right and also survives a delta that reports 0.
    """
    if a is None and b is None:
        return None
    return max(a or 0, b or 0)


def _extract_cached(usage: dict):
    """Cached input tokens from a usage object, or None.

    OpenAI-style endpoints report ``prompt_tokens_details.cached_tokens``;
    Responses/Anthropic shapes use ``input_tokens_details.cached_tokens``;
    some report ``usage.cached_tokens`` directly. Anthropic natively splits
    ``cache_read_input_tokens`` (hits) / ``cache_creation_input_tokens``
    (writes): reads are the hit-rate numerator, creations fall back only
    when no read count is reported (proper split lands in metrics 02).
    """
    if not isinstance(usage, dict):
        return None
    for key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            cached = details.get("cached_tokens")
            if cached is not None:
                return cached
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        cached = usage.get(key)
        if cached is not None:
            return cached
    return usage.get("cached_tokens")


def _extract_reasoning(usage: dict):
    """Reasoning tokens from a usage object, or None.

    Responses API reports ``output_tokens_details.reasoning_tokens``;
    OpenAI-style chat reports ``completion_tokens_details.reasoning_tokens``;
    some endpoints report top-level ``usage.reasoning_tokens``. Facts only —
    no pricing here.
    """
    if not isinstance(usage, dict):
        return None
    direct = usage.get("reasoning_tokens")
    if direct is not None:
        return direct
    for key in ("output_tokens_details", "completion_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            r = details.get("reasoning_tokens")
            if r is not None:
                return r
    return None


def _extract_reasoning_tokens(resp_body):
    """Reasoning-token count from a response body (plain JSON or SSE).

    Returns an int, or None when no usage object reports reasoning tokens.
    For SSE the last non-None value wins (the final chunk carries the total).
    """
    try:
        data = json.loads(resp_body)
    except Exception:
        data = None
    if isinstance(data, dict):
        u = _usage_from_event(data)
        if u is not None:
            return _extract_reasoning(u)
        return None
    if isinstance(resp_body, str) and "reasoning_tokens" in resp_body:
        found = None
        for line in resp_body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                chunk = line[len("data:"):].strip()
                if chunk in ("[DONE]", ""):
                    continue
                try:
                    c = json.loads(chunk)
                except Exception:
                    continue
                u = _usage_from_event(c)
                if u is not None:
                    r = _extract_reasoning(u)
                    if r is not None:
                        found = r
        return found
    return None


def _extract_cache_split(usage: dict):
    """(cache_read, cache_write) from an Anthropic-style usage object.

    ``cache_read_input_tokens`` (hits) and ``cache_creation_input_tokens``
    (writes) are returned as-is; either side is None when absent. The legacy
    single ``cached_tokens`` roll-up is untouched (see _extract_cached).
    """
    if not isinstance(usage, dict):
        return None, None
    return usage.get("cache_read_input_tokens"), usage.get("cache_creation_input_tokens")


def _extract_cache_split_body(resp_body):
    """(cache_read, cache_write) across plain-JSON or SSE usage events.

    Each side is None when no event reports it; when several events report
    the same side the largest wins (usage is cumulative, see _merge_cached).
    Never sum: that double-counted start + delta. Facts only — no pricing.
    """
    try:
        data = json.loads(resp_body)
    except Exception:
        data = None
    if isinstance(data, dict):
        u = _usage_from_event(data)
        if u is not None:
            return _extract_cache_split(u)
        return None, None
    if isinstance(resp_body, str) and "cache_" in resp_body:
        read_total = None
        write_total = None
        for line in resp_body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                chunk = line[len("data:"):].strip()
                if chunk in ("[DONE]", ""):
                    continue
                try:
                    c = json.loads(chunk)
                except Exception:
                    continue
                u = _usage_from_event(c)
                if u is not None:
                    r, w = _extract_cache_split(u)
                    if r is not None:
                        read_total = max(read_total or 0, r)
                    if w is not None:
                        write_total = max(write_total or 0, w)
        if read_total is not None or write_total is not None:
            return read_total, write_total
        return None, None
    return None, None


def _fingerprint_key(headers) -> str | None:
    """Non-reversible fingerprint of the request auth credential.

    Looks at the ``Authorization`` header (``Bearer <token>`` → the token
    part; any other scheme → the whole value), then ``x-api-key`` / ``api-key``,
    case-insensitively. Returns ``SHA-256(secret)`` hex truncated to 16 chars —
    the raw secret is NEVER stored. Missing/empty auth → None.
    """
    if not headers:
        return None
    try:
        items = list(headers.items())
    except Exception:
        return None
    lowered: dict[str, str] = {}
    for k, v in items:
        try:
            lowered[str(k).lower()] = v if isinstance(v, str) else str(v)
        except Exception:
            continue
    auth = (lowered.get("authorization") or "").strip()
    secret = ""
    if auth:
        if auth.lower().startswith("bearer "):
            secret = auth[7:].strip()
        elif auth.lower() == "bearer":
            secret = ""  # scheme with no credential — treat as missing
        else:
            secret = auth
    if not secret:
        secret = (lowered.get("x-api-key") or lowered.get("api-key") or "").strip()
    if not secret:
        return None
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]


# --- App attribution via source-port -> process (transparent mode) ---
# Transparent mode gives no pid, so we map the client's source port
# to the owning process by parsing `ss -tnp` (netlink sock_diag). LLM calls
# are long-lived, so the connection is still ESTABLISHED at request time.
_SS_CACHE = {"ts": 0.0, "ports": {}}
_SS_TTL = 2.0  # seconds


_PROC_ROOT = "/proc"
_VERSION_COMM_RE = re.compile(r"^v?\d+(?:\.\d+)+$")


def _resolve_versioned_comm(comm, pid):
    """Map a version-shaped process name to the app that owns it.

    Claude Code is installed as ~/.local/share/claude/versions/<version>, so
    the kernel process name is the version ("2.1.322"), a new "app" after
    every update. For such names read /proc/<pid>/exe and return the folder
    above `versions` ("claude"). Anything else (not a version, unreadable
    link, other path shape) keeps the original name; never raises. Cost: one
    readlink per version-named caller per ss refresh, none for other apps.
    """
    try:
        if not _VERSION_COMM_RE.match(comm):
            return comm
        target = os.readlink(f"{_PROC_ROOT}/{int(pid)}/exe")
        # An updated-away binary reads as "<path> (deleted)".
        if target.endswith(" (deleted)"):
            target = target[: -len(" (deleted)")]
        parts = [x for x in target.split("/") if x]
        if len(parts) >= 3 and parts[-2] == "versions" and parts[-3]:
            return parts[-3]
    except Exception:
        pass
    return comm


def _parse_ss_ports(out, own_pid):
    """Parse `ss -tHnp` output into {source_port: comm_name}.

    The same client port shows up TWICE: once for the caller and once for
    the proxy's own accepted socket. The proxy's socket is never the caller
    — skip it by pid, otherwise the first match wins and attribution is
    wrong. First caller match wins per port.
    """
    ports = {}
    for line in out.splitlines():
        # e.g. "ESTAB 0 0 127.0.0.1:45678 8.8.8.8:443 users:(("python3",pid=1234,fd=7))"
        # NOTE: with a state filter, newer iproute2 OMITS the ESTAB column:
        #   "0 0 127.0.0.1:45678 8.8.8.8:443 users:..."  — so index from the
        #   END (users is always last): local = parts[-3], peer = parts[-2].
        m = re.search(r'users:\(\s*\("([^"]+)",pid=(\d+)', line)
        if not m:
            continue
        try:
            if int(m.group(2)) == int(own_pid):
                continue
        except (ValueError, TypeError):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[-3]  # client-side addr:port (NOT parts[3] — peer!)
        try:
            port = int(local.rsplit(":", 1)[-1].rstrip("]"))
        except ValueError:
            continue
        if port in ports:
            continue  # first comm wins
        ports[port] = _resolve_versioned_comm(m.group(1), m.group(2))
    return ports


def _refresh_ss_cache(force=False):
    now = time.time()
    if not force and now - _SS_CACHE["ts"] < _SS_TTL:
        return
    own_pid = os.getpid()
    try:
        out = subprocess.run(
            ["ss", "-tHnp", "state", "established"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        fresh = _parse_ss_ports(out, own_pid)
    except Exception:
        return
    # Replace, never merge: a port absent from the fresh snapshot belongs to
    # a closed connection. Keeping it let a reused ephemeral port inherit the
    # previous owner's app (bench calls logged as Discord/Signal). Unknown
    # beats a wrong app.
    _SS_CACHE["ports"] = {p: {"app": a, "ts": now} for p, a in fresh.items()}
    _SS_CACHE["ts"] = now


def _app_for_port(port):
    entry = _SS_CACHE["ports"].get(port)
    if isinstance(entry, dict):
        # Known ports stay cached for their own TTL window.
        if time.time() - entry.get("ts", 0.0) < _SS_TTL:
            return entry.get("app")
    elif entry:
        # Back-compat: plain-string entries (no timestamp).
        return entry
    _refresh_ss_cache()
    entry = _SS_CACHE["ports"].get(port)
    if isinstance(entry, dict):
        app = entry.get("app")
    else:
        app = entry
    if not app:
        # Connection may be younger than the cache (short-lived LLM calls
        # open+close in <2s). Force one fresh snapshot before giving up.
        _refresh_ss_cache(force=True)
        entry = _SS_CACHE["ports"].get(port)
        app = entry.get("app") if isinstance(entry, dict) else entry
    return app


_MODEL_QUERY_KEYS = ("model", "modelId", "deployment")


def _clean_path(path):
    """Strip query string except model-identifying params."""
    if not path or "?" not in path:
        return (path or "").split("?")[0] if path else ""
    base, _, qs = path.partition("?")
    try:
        kept = [(k, v) for k, v in parse_qsl(qs, keep_blank_values=True)
                if k in _MODEL_QUERY_KEYS and v]
    except Exception:
        return base
    if not kept:
        return base
    return base + "?" + urlencode(kept)


def _extract_resp_model(resp_body):
    """Response-body model for relayed calls, or None.

    Covers plain-JSON ``{"model": ...}`` and SSE ``response.completed``
    events (``{"type": "response.completed", "response": {"model": ...}}``).
    """
    if not resp_body:
        return None
    try:
        data = json.loads(resp_body)
    except Exception:
        data = None
    if isinstance(data, dict):
        m = data.get("model")
        if isinstance(m, str) and m:
            return m
        return None
    if isinstance(resp_body, str) and "response.completed" in resp_body:
        for line in resp_body.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[len("data:"):].strip()
            if chunk in ("[DONE]", ""):
                continue
            try:
                c = json.loads(chunk)
            except Exception:
                continue
            if isinstance(c, dict) and c.get("type") == "response.completed":
                resp = c.get("response")
                if isinstance(resp, dict):
                    m = resp.get("model")
                    if isinstance(m, str) and m:
                        return m
    return None


# --- Native Gemini API (generativelanguage.googleapis.com) ---------------
# Unlike the OpenAI-compatible mirror (``/v1beta/openai/chat/completions``,
# which carries the model in the body and ``usage`` like OpenAI and is read by
# the generic helpers above), the native API names the model in the PATH:
#   POST /v1beta/models/{model}:generateContent        (JSON)
#   POST /v1beta/models/{model}:streamGenerateContent  (SSE)
# and reports usage in ``usageMetadata``. The other calls under ``/models``
# are not generations and stay ignored (no line, counted as skipped):
# ``models.list`` (``GET /v1beta/models``), ``models.countTokens``
# (``:countTokens``) and ``models.embedContent`` (``:embedContent``).
_GEMINI_GENERATE_RE = re.compile(
    r"/models/([^/:?]+):(?:streamGenerateContent|generateContent)$")


def _gemini_model_from_path(path):
    """Model named by a native Gemini generation path, or None.

    Query string first, then ``/models/{model}:generateContent`` or
    ``:streamGenerateContent``; Vertex's longer
    ``/projects/.../publishers/google/models/{model}:...`` matches too. The
    OpenAI-compatible mirror and the non-generation calls (``models.list``,
    ``:countTokens``, ``:embedContent``) never match.
    """
    if not path:
        return None
    m = _GEMINI_GENERATE_RE.search(path.split("?", 1)[0])
    return m.group(1) if m else None


def _gemini_events(resp_body):
    """Response objects of one plain-JSON or SSE body, in order. Never raises."""
    try:
        data = json.loads(resp_body)
    except Exception:
        data = None
    if isinstance(data, dict):
        return [data]
    events = []
    if isinstance(resp_body, str) and "data:" in resp_body:
        for line in resp_body.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[len("data:"):].strip()
            if chunk in ("[DONE]", ""):
                continue
            try:
                c = json.loads(chunk)
            except Exception:
                continue
            if isinstance(c, dict):
                events.append(c)
    return events


def _gemini_count(value):
    """A token count from usageMetadata: non-negative int, else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _gemini_usage(resp_body):
    """(prompt, completion, total, cached, reasoning) from ``usageMetadata``.

    Field mapping, per https://ai.google.dev/api/generate-content#UsageMetadata:
      promptTokenCount        -> tokens_in, the total effective prompt size:
                                 it INCLUDES the cached part
      cachedContentTokenCount -> the cached part of promptTokenCount
      candidatesTokenCount    -> the visible part of the output
      thoughtsTokenCount      -> reasoning tokens (thinking models); part of
                                 totalTokenCount but not of candidatesTokenCount,
                                 so it is added to the completion (billed output
                                 everywhere else on this machine) and reported as the
                                 reasoning count
      totalTokenCount         -> prompt + tool-use prompt + thoughts + candidates
    ``prompt_tokens`` therefore keeps the whole prompt and ``cached_tokens``
    carries the cached part on its own (the Anthropic cache fields stay empty for
    this shape, so the prompt is never counted twice); the parser subtracts the
    cached part for ``tokens_in``, so ``tokens_in`` = prompt - cached and
    ``tokens_cache_read`` = cached, counted once.
    Streaming: the last chunk carrying ``usageMetadata`` holds the totals.
    Returns None when the body carries no usageMetadata at all.
    """
    found = None
    for event in _gemini_events(resp_body):
        u = event.get("usageMetadata")
        if not isinstance(u, dict):
            continue
        candidates = _gemini_count(u.get("candidatesTokenCount"))
        thoughts = _gemini_count(u.get("thoughtsTokenCount"))
        if candidates is None and thoughts is None:
            completion = None
        else:
            completion = (candidates or 0) + (thoughts or 0)
        found = (
            _gemini_count(u.get("promptTokenCount")),
            completion,
            _gemini_count(u.get("totalTokenCount")),
            _gemini_count(u.get("cachedContentTokenCount")),
            thoughts,
        )
    return found


def _gemini_resp_model(resp_body):
    """``modelVersion`` of a Gemini response (the served build), or None."""
    found = None
    for event in _gemini_events(resp_body):
        version = event.get("modelVersion")
        if isinstance(version, str) and version:
            found = version
    return found


# --- SSE passthrough ---------------------------------------------------
# Without flow.response.stream mitmproxy reads the whole response before
# forwarding it: the client sees nothing until the last event. For SSE on an
# LLM host the addon turns streaming on (responseheaders hook) and keeps a
# BOUNDED copy of the forwarded bytes, used only to read the usage block:
# the first _SSE_HEAD_BYTES (Anthropic message_start: input and cache counts)
# and the last _SSE_TAIL_BYTES (message_delta, the last chat chunk, the
# Responses response.completed event, which echoes the whole output). The
# middle of a long stream is dropped, never the whole body kept. The copy is
# raw bytes: mitmproxy does not decode a streamed body, so a response with a
# Content-Encoding other than identity is left on the buffered path.
_SSE_HEAD_BYTES = 64 * 1024
_SSE_TAIL_BYTES = 512 * 1024
_SSE_MAX_LIVE = 64          # streams tapped at once; beyond this, buffered path
_SSE_STALE_S = 3600.0       # a copy never claimed by response/error is purged


class _SseCopy:
    """First and last bytes of one forwarded SSE body. Never raises."""

    def __init__(self):
        self.head = bytearray()
        self.tail = deque()
        self.tail_size = 0
        self.dropped = False   # bytes between head and tail were discarded
        self.dead = False      # the copy failed: usage will read as absent
        self.created = time.monotonic()
        self.first_ts = None   # epoch seconds of the first non-empty chunk (time to first token)

    def add(self, chunk):
        if self.dead or not chunk:
            return
        if self.first_ts is None:
            self.first_ts = time.time()
        room = _SSE_HEAD_BYTES - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
            if not chunk:
                return
        if len(chunk) >= _SSE_TAIL_BYTES:
            if self.tail or len(chunk) > _SSE_TAIL_BYTES:
                self.dropped = True
            self.tail.clear()
            chunk = chunk[-_SSE_TAIL_BYTES:]
            self.tail_size = 0
        self.tail.append(chunk)
        self.tail_size += len(chunk)
        while len(self.tail) > 1 and self.tail_size - len(self.tail[0]) >= _SSE_TAIL_BYTES:
            self.tail_size -= len(self.tail.popleft())
            self.dropped = True

    def kill(self):
        self.dead = True
        self.head = bytearray()
        self.tail.clear()
        self.tail_size = 0

    def text(self):
        """The kept bytes as text; "" when the copy failed.

        When the middle was dropped, the head ends at its last newline and the
        tail starts after its first one, so a cut event never parses.
        """
        if self.dead:
            return ""
        head = bytes(self.head)
        tail = b"".join(self.tail)
        if self.dropped:
            head = head[: head.rfind(b"\n") + 1]
            tail = tail[tail.find(b"\n") + 1:] if b"\n" in tail else b""
        return (head + tail).decode("utf-8", errors="replace")


def _sse_tap(copy):
    """Stream function: every chunk is returned unchanged, whatever happens.

    mitmproxy calls it with each body chunk, then once with b"" at the end.
    A failure in the copy abandons the copy; the forwarded bytes stay intact.
    """
    def tap(data):
        try:
            copy.add(data)
        except Exception:
            try:
                copy.kill()
            except Exception:
                pass
        return data
    return tap


# ---------------------------------------------------------------------------
# Request and response facts (docs/capture-reference.md, "Request and response facts").
# Every key is absent when unknown, no extractor raises, and none keeps content
# (no text, no key, no prompt): only short raw labels, counters and ids.
# ---------------------------------------------------------------------------

_FACT_MAX = 128        # cap of every raw string fact

_SESSION_HEADERS = (
    ("x-claude-code-session-id", "claude-code"),
    ("x-opencode-session", "opencode"),
    ("x-grok-conv-id", "grok"),
)


def _short(value, limit=_FACT_MAX):
    """A stripped string of at most *limit* chars from a str/int/float, else None."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _count(value):
    """A non-negative int (0 kept) from an int/float, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        n = int(value)
    except (ValueError, OverflowError):
        return None
    return n if n >= 0 else None


def _json_dict(text):
    try:
        data = json.loads(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _events(body):
    """Decoded dict events of a plain-JSON or SSE body (empty list when unreadable)."""
    data = _json_dict(body)
    if data is not None:
        return [data]
    out = []
    if isinstance(body, str):
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                chunk = line[len("data:"):].strip()
                if chunk and chunk != "[DONE]":
                    c = _json_dict(chunk)
                    if c is not None:
                        out.append(c)
    return out


def _header(headers, name):
    """Header value by lowercase *name* (any case in *headers*), short, or None."""
    try:
        return _short(_lower_headers(headers).get(name))
    except Exception:
        return None


def _extract_session(headers, req):
    """(session_id, session_src): first of the client headers, then body ``session_id``
    (OpenRouter), then body ``prompt_cache_key``. (None, None) when none is sent."""
    for name, src in _SESSION_HEADERS:
        value = _header(headers, name)
        if value:
            return value, src
    if isinstance(req, dict):
        for key, src in (("session_id", "body"), ("prompt_cache_key", "prompt_cache_key")):
            value = _short(req.get(key))
            if value:
                return value, src
    return None, None


def _extract_cache_write_split(events):
    """(5m, 1h) cache-write tokens from ``usage.cache_creation``; None per side when no event
    reports it, 0 kept. The largest value wins (usage is cumulative across SSE events)."""
    five = hour = None
    for ev in events:
        u = _usage_from_event(ev)
        cc = u.get("cache_creation") if isinstance(u, dict) else None
        if not isinstance(cc, dict):
            continue
        a, b = _count(cc.get("ephemeral_5m_input_tokens")), _count(cc.get("ephemeral_1h_input_tokens"))
        if a is not None:
            five = max(five or 0, a)
        if b is not None:
            hour = max(hour or 0, b)
    return five, hour


def _extract_reasoning_request(req):
    """Short raw label of the requested reasoning level, or None: an effort word
    (``reasoning_effort``, ``reasoning.effort``, ``output_config.effort``), else
    ``budget:<n>`` for a token budget, else the ``thinking`` type (``adaptive``,
    ``enabled``, ``disabled``) or an OpenRouter ``reasoning.enabled`` false (``none``)."""
    if not isinstance(req, dict):
        return None
    reasoning = req.get("reasoning")
    oc = req.get("output_config")
    for value in (req.get("reasoning_effort"),
                  reasoning.get("effort") if isinstance(reasoning, dict) else None,
                  oc.get("effort") if isinstance(oc, dict) else None):
        label = _short(value, 32)
        if label:
            return label
    for obj in (req.get("thinking"), reasoning):
        if not isinstance(obj, dict):
            continue
        budget = _count(obj.get("budget_tokens"))
        if budget is None:
            budget = _count(obj.get("max_tokens"))
        if budget:
            return f"budget:{budget}"
        if obj.get("enabled") is False:
            return "none"
        label = _short(obj.get("type"), 32)
        if label:
            return label
    return _short(reasoning, 32) if isinstance(reasoning, str) else None


def _extract_stop_reason(events):
    """Last ``stop_reason`` (Anthropic, also in the SSE ``message_delta``) or ``finish_reason``
    (OpenAI-like, OpenRouter) of the body, raw, or None."""
    found = None
    for ev in events:
        cands = [ev.get("stop_reason"), ev.get("finish_reason")]
        for key in ("delta", "message"):
            sub = ev.get(key)
            if isinstance(sub, dict):
                cands.append(sub.get("stop_reason"))
        choices = ev.get("choices")
        if isinstance(choices, list):
            for ch in choices:
                if isinstance(ch, dict):
                    cands.append(ch.get("finish_reason"))
        for value in cands:
            label = _short(value, 48)
            if label:
                found = label
    return found


def _extract_error_type(events):
    """``error.type`` (else ``error.code``) of an error body or SSE error event, raw, or None."""
    for ev in events:
        err = ev.get("error")
        if isinstance(err, dict):
            label = _short(err.get("type"), 64) or _short(err.get("code"), 64)
            if label:
                return label
        elif isinstance(err, str):
            label = _short(err, 64)
            if label:
                return label
    return None


def _extract_resp_id(events):
    for ev in events:
        for obj in (ev, ev.get("message"), ev.get("response")):
            if isinstance(obj, dict):
                label = _short(obj.get("id"))
                if label:
                    return label
    return None


def _extract_or_upstream(events):
    for ev in events:
        label = _short(ev.get("provider"), 64)
        if label:
            return label
    return None


def _extract_server_tools(events):
    """Counters of ``usage.server_tool_use`` (largest per name), or None."""
    out = {}
    for ev in events:
        u = _usage_from_event(ev)
        st = u.get("server_tool_use") if isinstance(u, dict) else None
        if isinstance(st, dict):
            for name, value in st.items():
                n = _count(value)
                if n is not None and isinstance(name, str):
                    out[name[:48]] = max(out.get(name[:48], 0), n)
    return out or None


def _extract_service_tier(req, events):
    """``{"req": ..., "resp": ...}`` with the sides that exist, or None."""
    out = {}
    label = _short(req.get("service_tier"), 32) if isinstance(req, dict) else None
    if label:
        out["req"] = label
    for ev in events:
        u = _usage_from_event(ev)
        label = _short(u.get("service_tier"), 32) if isinstance(u, dict) else None
        label = label or _short(ev.get("service_tier"), 32)
        if label:
            out["resp"] = label
    return out or None


def _request_facts(req_headers, resp_headers, req_text, resp_text, status, provider,
                   first_ts=None, start=None):
    """The request/response facts of one call (see the section header), absent keys omitted.

    Indexed: session_id, session_src, cache_write_5m, cache_write_1h, reasoning, stop_reason,
    error_type. Capture only: ttft_s, n_tools, resp_id, request_id, or_upstream, server_tools,
    service_tier, retry_after. Never raises: an unreadable field is a missing key."""
    facts = {}
    req = _json_dict(req_text) if req_text else None
    try:
        events = _events(resp_text) if resp_text else []
    except Exception:
        events = []

    def put(key, fn, *args):
        try:
            value = fn(*args)
        except Exception:
            return
        if value is not None:
            facts[key] = value

    try:
        sid, src = _extract_session(req_headers, req)
        if sid:
            facts["session_id"], facts["session_src"] = sid, src
    except Exception:
        pass
    try:
        five, hour = _extract_cache_write_split(events)
        if five is not None:
            facts["cache_write_5m"] = five
        if hour is not None:
            facts["cache_write_1h"] = hour
    except Exception:
        pass
    put("reasoning", _extract_reasoning_request, req)
    put("stop_reason", _extract_stop_reason, events)
    failed = isinstance(status, int) and status >= 400
    if failed:
        put("error_type", _extract_error_type, events)
        put("retry_after", _header, resp_headers, "retry-after")
    try:
        if first_ts is not None and start is not None:
            ttft = first_ts - start
            if ttft >= 0:
                facts["ttft_s"] = round(ttft, 3)
    except Exception:
        pass
    if isinstance(req, dict) and isinstance(req.get("tools"), list):
        facts["n_tools"] = len(req["tools"])
    put("resp_id", _extract_resp_id, events)
    request_id = _header(resp_headers, "request-id") or _header(resp_headers, "x-request-id")
    if request_id:
        facts["request_id"] = request_id
    if provider == "openrouter":
        put("or_upstream", _extract_or_upstream, events)
    put("server_tools", _extract_server_tools, events)
    put("service_tier", _extract_service_tier, req, events)
    return facts


def _flow_host(flow):
    """Hostname of a flow: Host header, then TLS SNI, then the request host.

    flow.request.host can be a raw IP in local-capture mode.
    """
    host_hdr = flow.request.headers.get("Host", "") or ""
    sni = (flow.server_conn.sni or "") if flow.server_conn else ""
    return host_hdr or sni or (flow.request.host or "")


def _flow_is_llm(flow, host):
    return _is_llm_host(host) or _is_llm_host(flow.request.host or "")


# --- Subscription limits --------------------------------------------------
# Percent used and reset time of each subscription window, read from the
# response (Anthropic and Codex HTTP headers, the Codex WebSocket event
# codex.rate_limits). Closed list of names, nothing else is read. What is not
# in the response is not written: no window, no "limits" key. The names are not
# a documented contract, so on the subscription hosts the addon also counts
# chat lines with and without limits and the limit-looking names it could not
# read (limits_watch in skipped-<day>.json: names and counts, never values).
_ANTHROPIC_LIMIT_RE = re.compile(
    r"anthropic-ratelimit-unified-([0-9]+[hd](?:_[0-9a-z_]+)?)-(utilization|reset|status)")
_CODEX_WINDOWS = ("primary", "secondary")
_CODEX_WINDOW_NAMES = {300: "5h", 10080: "7d"}
_LIMIT_MAX_PCT = 1000.0
_LIMIT_MIN_RESET = 1_600_000_000   # unix seconds, 2020 to 2100
_LIMIT_MAX_RESET = 4_102_444_800
_LIMIT_MAX_WINDOW_MIN = 10_000_000
_LIMIT_STATUS_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")

_LIMIT_NEAR_MISS = ("ratelimit", "rate-limit", "used-percent", "reset")
# Known headers that carry no per-window fact.
_LIMIT_IGNORED = frozenset(
    {f"anthropic-ratelimit-unified-{name}" for name in (
        "status", "reset", "representative-claim", "fallback-percentage",
        "overage-status", "overage-disabled-reason")}
    | {f"x-codex-{w}-reset-after-seconds" for w in _CODEX_WINDOWS}
)
# Documented API-key families: normal on every API-key call.
_LIMIT_IGNORED_PREFIXES = tuple(
    f"anthropic-ratelimit-{name}-"
    for name in ("requests", "tokens", "input-tokens", "output-tokens")
) + ("anthropic-priority-",)

# Subscription host -> path of its chat calls.
_LIMIT_WATCH_HOSTS = {
    "api.anthropic.com": "/v1/messages",
    "chatgpt.com": "/backend-api/codex/responses",
}
_LIMIT_WATCH_MAX_NAMES = 100   # distinct names per host and day; the rest fall into "other"
_LIMIT_WATCH_MAX_NAME_LEN = 128


def _limit_number(value) -> float | None:
    """A finite number from a header string or a JSON number, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _limit_pct(value, scale: int = 1) -> float | None:
    """Percent used (*value* times *scale*) inside the sanity range, else None."""
    number = _limit_number(value)
    if number is None or not 0 <= number * scale <= _LIMIT_MAX_PCT:
        return None
    return round(number * scale, 2)


def _limit_int(value, low: int, high: int) -> int | None:
    """A whole number between *low* and *high*, else None."""
    number = _limit_number(value)
    if number is None or not number.is_integer() or not low <= number <= high:
        return None
    return int(number)


def _codex_window(used, minutes, reset) -> tuple[dict | None, bool]:
    """(window or None, reset accepted) from one Codex primary/secondary slot.

    The window is named after its length, so without valid minutes it is
    dropped, as it is without a valid percent.
    """
    pct = _limit_pct(used)
    length = _limit_int(minutes, 1, _LIMIT_MAX_WINDOW_MIN)
    if pct is None or length is None:
        return None, False
    window = {"window": _CODEX_WINDOW_NAMES.get(length, f"{length}m"),
              "window_min": length, "used_pct": pct}
    resets_at = _limit_int(reset, _LIMIT_MIN_RESET, _LIMIT_MAX_RESET)
    if resets_at is not None:
        window["resets_at"] = resets_at
    return window, resets_at is not None


def _lower_headers(headers) -> dict:
    """Headers as {lowercase name: value}; {} when they cannot be read."""
    try:
        return {str(k).lower(): v for k, v in headers.items()}
    except Exception:
        return {}


def _parse_limit_headers(provider, headers: dict) -> tuple[list, set]:
    """(windows, header names used to build them) from lowercased headers."""
    windows, used = [], set()
    if provider == "anthropic":
        found: dict[str, dict] = {}
        for name, value in headers.items():
            match = _ANTHROPIC_LIMIT_RE.fullmatch(name)
            if match:
                found.setdefault(match.group(1), {})[match.group(2)] = (name, value)
        for label, fields in sorted(found.items()):
            if "utilization" not in fields:
                continue
            name, value = fields["utilization"]
            pct = _limit_pct(value, scale=100)  # sent as a fraction
            if pct is None:
                continue
            window = {"window": label, "used_pct": pct}
            used.add(name)
            if "reset" in fields:
                name, value = fields["reset"]
                resets_at = _limit_int(value, _LIMIT_MIN_RESET, _LIMIT_MAX_RESET)
                if resets_at is not None:
                    window["resets_at"] = resets_at
                    used.add(name)
            if "status" in fields:
                name, value = fields["status"]
                if isinstance(value, str) and _LIMIT_STATUS_RE.fullmatch(value):
                    window["status"] = value
                    used.add(name)
            windows.append(window)
    elif provider == "openai":
        for slot in _CODEX_WINDOWS:
            pct_name, min_name, reset_name = (
                f"x-codex-{slot}-{field}"
                for field in ("used-percent", "window-minutes", "reset-at"))
            window, has_reset = _codex_window(
                headers.get(pct_name), headers.get(min_name), headers.get(reset_name))
            if window is None:
                continue
            used.update((pct_name, min_name))
            if has_reset:
                used.add(reset_name)
            windows.append(window)
    return windows, used


def _extract_limits(provider, headers) -> list | None:
    """Subscription windows named by response headers, or None. Never raises."""
    try:
        return _parse_limit_headers(provider, _lower_headers(headers))[0] or None
    except Exception:
        return None


def _unparsed_limit_headers(provider, headers) -> list:
    """Names of limit-looking headers that gave no fact. Never raises."""
    try:
        lowered = _lower_headers(headers)
        used = _parse_limit_headers(provider, lowered)[1]
        return sorted(
            name for name in lowered
            if any(part in name for part in _LIMIT_NEAR_MISS)
            and name not in used and name not in _LIMIT_IGNORED
            and not name.startswith(_LIMIT_IGNORED_PREFIXES)
        )
    except Exception:
        return []


def _parse_codex_limit_event(event: dict) -> tuple[list | None, bool, bool]:
    """(windows or None, names another limit, fully read) of codex.rate_limits.

    An event naming another limit than "codex" gives no window: its windows
    would pass for the subscription's. Never raises.
    """
    try:
        for key in ("metered_limit_name", "limit_name"):
            name = event.get(key)
            if name is not None and (
                    not isinstance(name, str) or name.lower().replace("-", "_") != "codex"):
                return None, True, False
        limits = event.get("rate_limits")
        if not isinstance(limits, dict):
            return None, False, False
        windows, complete = [], True
        for slot in _CODEX_WINDOWS:
            raw = limits.get(slot)
            if raw is None:
                continue
            if not isinstance(raw, dict):
                complete = False
                continue
            # JSON numbers only: a string here means the format changed.
            values = [None if isinstance(v, str) else v for v in
                      (raw.get(k) for k in ("used_percent", "window_minutes", "reset_at"))]
            window, has_reset = _codex_window(*values)
            if window is None or (raw.get("reset_at") is not None and not has_reset):
                complete = False
            if window is not None:
                windows.append(window)
        return windows or None, False, complete and bool(windows)
    except Exception:
        return None, False, False


# --- Optional OTLP export (OpenTelemetry GenAI semantic conventions) ---
# Set MONITOK_OTLP_ENDPOINT (e.g. http://localhost:4318) and every record is
# ALSO sent as one OTLP/JSON span to <endpoint>/v1/traces, so any OTel backend
# (Grafana, SigNoz, Jaeger…) can read it. The JSONL stays the source of truth;
# export is best-effort, batched off the proxy thread, and never blocks or
# fails a flow. GenAI semconv is "Development" stability: names may change.

OTLP_ENDPOINT = os.environ.get("MONITOK_OTLP_ENDPOINT", "").rstrip("/")

# Our provider → semconv gen_ai.provider.name well-known value. Unlisted
# providers (openrouter, nous, opencode…) keep our name, as the spec allows.
_SEMCONV_PROVIDER = {
    "openai": "openai", "anthropic": "anthropic", "deepseek": "deepseek",
    "groq": "groq", "mistral": "mistral_ai", "x.ai": "x_ai",
    "perplexity": "perplexity", "cohere": "cohere", "azure": "azure.ai.openai",
}


def _semconv_provider(provider, host):
    if provider == "google":
        h = (host or "").lower()
        if "aiplatform" in h:
            return "gcp.vertex_ai"
        if "generativelanguage" in h:
            return "gcp.gemini"
        return "gcp.gen_ai"
    return _SEMCONV_PROVIDER.get(provider, provider)


def _semconv_operation(path):
    p = (path or "").split("?")[0]
    if "embeddings" in p:
        return "embeddings"
    if p.endswith(("/chat/completions", "/messages", "/responses")) or ":generateContent" in p \
            or ":streamGenerateContent" in p:
        return "chat"
    if p.endswith("/completions"):
        return "text_completion"
    return None


def _otlp_attr(key, value):
    if isinstance(value, bool):
        v = {"boolValue": value}
    elif isinstance(value, int):
        v = {"intValue": str(value)}  # OTLP/JSON encodes int64 as a string
    elif isinstance(value, float):
        v = {"doubleValue": value}
    else:
        v = {"stringValue": str(value)}
    return {"key": key, "value": v}


def _to_otlp_span(record, start_ns, end_ns):
    """One capture record → one OTLP/JSON span (GenAI client inference span).

    gen_ai.usage.input_tokens must INCLUDE cached tokens (semconv). OpenAI-style
    prompt_tokens already do; Anthropic-style input_tokens exclude them and
    report cache_read/cache_creation_input_tokens beside — add those back.
    Fields with no semconv equivalent go under the `mitm.` namespace.
    """
    read = record.get("cache_read_input_tokens")
    write = record.get("cache_creation_input_tokens")
    prompt = record.get("prompt_tokens")
    if read is not None or write is not None:          # Anthropic shape
        input_total = None if prompt is None else prompt + (read or 0) + (write or 0)
        cache_read = read
    else:                                              # OpenAI shape
        input_total = prompt
        cache_read = record.get("cached_tokens")
    op = _semconv_operation(record.get("path"))
    model = record.get("model")
    status = record.get("status")
    attrs = {
        "gen_ai.operation.name": op,
        "gen_ai.provider.name": _semconv_provider(record.get("provider"), record.get("host")),
        "gen_ai.request.model": model,
        "gen_ai.response.model": record.get("resp_model") or model,
        "gen_ai.usage.input_tokens": input_total,
        "gen_ai.usage.output_tokens": record.get("completion_tokens"),
        "gen_ai.usage.cache_read.input_tokens": cache_read,
        "gen_ai.usage.cache_creation.input_tokens": write,
        "gen_ai.usage.reasoning.output_tokens": record.get("reasoning_tokens"),
        "server.address": record.get("host"),
        "server.port": 443,
        "url.path": record.get("path"),
        "http.request.method": record.get("method"),
        "http.response.status_code": status,
        "error.type": str(status) if isinstance(status, int) and status >= 400 else None,
        "process.executable.name": record.get("app"),
        "mitm.request_msgs": record.get("request_msgs"),
        "mitm.key_fp": record.get("key_fp"),
    }
    name = f"{op} {model}" if op and model else (op or f"{record.get('method')} {record.get('host')}")
    return {
        "traceId": os.urandom(16).hex(),
        "spanId": os.urandom(8).hex(),
        "name": name,
        "kind": 3,  # SPAN_KIND_CLIENT
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": [_otlp_attr(k, v) for k, v in attrs.items() if v is not None],
        "status": {"code": 2} if attrs["error.type"] else {},
    }


class _OtlpExporter:
    """Batch spans on a daemon thread; POST OTLP/JSON to <endpoint>/v1/traces."""

    def __init__(self, endpoint, interval=5.0, max_batch=100):
        import queue
        import threading
        self.url = endpoint + "/v1/traces"
        self.interval = interval
        self.max_batch = max_batch
        self._q = queue.Queue(maxsize=10000)
        self._warned = False
        threading.Thread(target=self._run, daemon=True).start()

    def submit(self, span):
        try:
            self._q.put_nowait(span)
        except Exception:
            pass  # queue full (backend down for long): drop, JSONL has it

    def _drain(self):
        spans = []
        while len(spans) < self.max_batch:
            try:
                spans.append(self._q.get_nowait())
            except Exception:
                break
        return spans

    def flush(self):
        spans = self._drain()
        while spans:
            self._post(spans)
            spans = self._drain()

    def _post(self, spans):
        import urllib.request
        body = {"resourceSpans": [{
            "resource": {"attributes": [_otlp_attr("service.name", "monitok-capture")]},
            "scopeSpans": [{"scope": {"name": "monitok_capture"}, "spans": spans}],
        }]}
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=5).read()
            self._warned = False
        except Exception as e:
            if not self._warned:  # one line per outage, not per batch
                print(f"monitok_capture: OTLP export to {self.url} failed: {e}", file=sys.stderr)
                self._warned = True

    def _run(self):
        while True:
            time.sleep(self.interval)
            self.flush()


# Calls to an LLM host with no model anywhere are not logged; they are counted per
# host per UTC day in skipped-<day>.json (rewritten atomically, so the JSONL is
# never touched and the dashboard, which reads *.jsonl only, cannot count it).
# The same file holds limits_watch for the subscription hosts.
_SKIPPED_FLUSH_S = 30.0     # at most one rewrite this often while calls are skipped
_SKIPPED_MAX_HOSTS = 200    # distinct hosts per day; the rest fall into "other"


class LLMCapture:
    def __init__(self):
        self._fh = None
        self._log_date = None
        self._skipped = {}
        self._limits_watch = {}
        self._skipped_day = None
        self._skipped_dirty = False
        self._skipped_flushed = float("-inf")
        self._otlp = _OtlpExporter(OTLP_ENDPOINT) if OTLP_ENDPOINT else None
        self._sse = {}  # flow id -> _SseCopy of a streamed response in flight
        os.makedirs(LOG_DIR, exist_ok=True)

    def _log(self, record):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self._log_date:
            if self._fh:
                self._fh.close()
            path = os.path.join(LOG_DIR, f"{today}.jsonl")
            if os.geteuid() == 0:
                # Transparent mode (root): keep daily logs writable by both
                # modes. chmod fails when the file belongs to another uid; it
                # is already 0o666 then, never let that drop the record.
                self._fh = open(path, "a")
                try:
                    os.chmod(path, 0o666)
                except OSError:
                    pass
            else:
                # Proxy mode (the user): private from the first byte. The mode
                # only applies to a new file; an existing one keeps its own.
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    self._fh = os.fdopen(fd, "a")
                except BaseException:
                    os.close(fd)
                    raise
            self._log_date = today
        try:
            self._fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._fh.flush()
        except OSError as e:
            print(f"monitok_capture: log write failed: {e}", file=sys.stderr)
            try:
                if self._fh:
                    self._fh.close()
            except Exception:
                pass
            self._fh = None
            self._log_date = None

    def _skipped_path(self, day):
        return os.path.join(LOG_DIR, f"skipped-{day}.json")

    def _load_day_file(self, day):
        """The saved counter file of *day* as a dict, else {}."""
        try:
            with open(self._skipped_path(day), "r") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _saved_counts(raw):
        """The valid name -> count pairs of a saved object, else {}."""
        if not isinstance(raw, dict):
            return {}
        return {
            str(h): n for h, n in raw.items()
            if isinstance(n, int) and not isinstance(n, bool) and n >= 0
        }

    def _load_skipped(self, day):
        """Counts already saved for *day* (the addon restarted mid-day), else {}."""
        return self._saved_counts(self._load_day_file(day).get("skipped"))

    def _load_limits_watch(self, day):
        """limits_watch already saved for *day*, else {}."""
        raw = self._load_day_file(day).get("limits_watch")
        if not isinstance(raw, dict):
            return {}
        watch = {}
        for host, entry in raw.items():
            if host not in _LIMIT_WATCH_HOSTS or not isinstance(entry, dict):
                continue
            counts = self._saved_counts({k: entry.get(k) for k in ("seen", "missing")})
            watch[host] = {
                "seen": counts.get("seen", 0),
                "missing": counts.get("missing", 0),
                "unparsed": self._saved_counts(entry.get("unparsed")),
            }
        return watch

    def _flush_skipped(self):
        """Rewrite today's counter file atomically. Never raises."""
        self._skipped_flushed = time.monotonic()
        if not self._skipped_dirty or not self._skipped_day:
            return
        path = self._skipped_path(self._skipped_day)
        tmp = path + ".tmp"
        try:
            payload = {
                "day": self._skipped_day,
                "updated": datetime.now(timezone.utc).isoformat(),
                "skipped": dict(sorted(self._skipped.items())),
            }
            if self._limits_watch:
                payload["limits_watch"] = dict(sorted(self._limits_watch.items()))
            root = os.geteuid() == 0
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666 if root else 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f, ensure_ascii=False)
                f.write("\n")
            if root:
                try:
                    os.chmod(tmp, 0o666)  # readable by both modes, like the logs
                except OSError:
                    pass
            os.replace(tmp, path)
            self._skipped_dirty = False
        except Exception as e:
            print(f"monitok_capture: skipped-count write failed: {e}", file=sys.stderr)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _roll_day(self):
        """Point the counters at today's file (UTC), saving the previous day."""
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if day != self._skipped_day:
            self._flush_skipped()  # close the previous day
            self._skipped_day = day
            self._skipped = self._load_skipped(day)
            self._limits_watch = self._load_limits_watch(day)
            self._skipped_dirty = False

    def _counted(self):
        """Mark the counters changed; save them if the last save is old enough."""
        self._skipped_dirty = True
        if time.monotonic() - self._skipped_flushed >= _SKIPPED_FLUSH_S:
            self._flush_skipped()

    def _count_skipped(self, host):
        """Count one LLM-host call that names no model. Never raises."""
        try:
            self._roll_day()
            key = host or "unknown"
            if key not in self._skipped and len(self._skipped) >= _SKIPPED_MAX_HOSTS:
                key = "other"
            self._skipped[key] = self._skipped.get(key, 0) + 1
            self._counted()
        except Exception as e:
            print(f"monitok_capture: skipped count failed: {e}", file=sys.stderr)

    def _watch_entry(self, host):
        """Today's limits_watch entry of a subscription host."""
        self._roll_day()
        return self._limits_watch.setdefault(host, {"seen": 0, "missing": 0, "unparsed": {}})

    def _watch_unparsed(self, host, names):
        """Count limit-looking names that were not read. Never raises."""
        try:
            if host not in _LIMIT_WATCH_HOSTS or not names:
                return
            unparsed = self._watch_entry(host)["unparsed"]
            for name in names:
                # A lone surrogate in a name would make every later save fail.
                key = name.encode("utf-8", "backslashreplace").decode()[:_LIMIT_WATCH_MAX_NAME_LEN]
                if key not in unparsed and len(unparsed) >= _LIMIT_WATCH_MAX_NAMES:
                    key = "other"
                unparsed[key] = unparsed.get(key, 0) + 1
            self._counted()
        except Exception as e:
            print(f"monitok_capture: limits watch failed: {e}", file=sys.stderr)

    def _watch_chat(self, host, path, has_limits):
        """Count one successful chat line with or without limits. Never raises."""
        try:
            if _LIMIT_WATCH_HOSTS.get(host) != path:
                return
            self._watch_entry(host)["seen" if has_limits else "missing"] += 1
            self._counted()
        except Exception as e:
            print(f"monitok_capture: limits watch failed: {e}", file=sys.stderr)

    def _websocket_limits(self, state, host, kind, event):
        """Handle one server event whose type speaks of rate limits.

        The windows of codex.rate_limits wait in the connection state for the
        next response.created: the event carries no response id.
        """
        if kind != "codex.rate_limits":
            self._watch_unparsed(host, [kind])
            return
        limits, other_limit, complete = _parse_codex_limit_event(event)
        names = [] if complete else [kind]
        if event.get("additional_rate_limits") is not None:
            names.append("additional_rate_limits")
        self._watch_unparsed(host, names)
        if other_limit:
            return  # says nothing about the subscription's own windows
        state.pop("pending_limits", None)  # superseded, even when unreadable
        if limits:
            state["pending_limits"] = limits

    def done(self):
        # mitmproxy shutdown: save the counts not yet written.
        self._flush_skipped()

    def request(self, flow):
        # Resolve app attribution HERE, while the client connection is
        # guaranteed ESTABLISHED (the response hook may run after the
        # client already closed a short-lived connection, and ss would
        # no longer show the port). Use process_name if the mitmproxy
        # mode provides one; otherwise map source port -> comm via ss. "mitmdump" = the proxy's own accepted socket, never
        # the caller — fall through to port mapping.
        app = getattr(flow.client_conn, "process_name", None)
        if not app or app == "mitmdump":
            try:
                app = _app_for_port(flow.client_conn.peername[1])
            except Exception:
                app = None
        flow.metadata["app"] = app or "unknown"
        # Keep the peer address for forensics on unattributed rows.
        try:
            peer = flow.client_conn.peername
            flow.metadata["peer"] = f"{peer[0]}:{peer[1]}" if peer else None
        except Exception:
            flow.metadata["peer"] = None

    def websocket_start(self, flow):
        if _ws_endpoint(flow):
            flow.metadata["llm_ws"] = {"active": {}, "completed": {}, "disabled": False}

    def websocket_end(self, flow):
        flow.metadata.pop("llm_ws", None)

    def websocket_message(self, flow):
        state = flow.metadata.get("llm_ws")
        if not state or state["disabled"] or not flow.websocket or not flow.websocket.messages:
            return
        message = flow.websocket.messages[-1]
        if message.from_client:
            return
        event = None
        if message.is_text and len(message.content) <= _WS_MAX_MESSAGE_BYTES:
            try:
                event = json.loads(message.content)
            except (TypeError, ValueError, UnicodeDecodeError, RecursionError):
                pass
        if not isinstance(event, dict):
            # It may be the creation or the end of a response.
            state.pop("pending_limits", None)
            return
        kind = event.get("type")
        if isinstance(kind, str) and "rate_limit" in kind:
            # Before the filter below: these events have no response object.
            self._websocket_limits(state, _ws_host(flow), kind, event)
            return
        if kind in _WS_END_EVENTS:
            # A response ended, with or without a line: limits still waiting
            # may be its own, so the next response must not get them.
            state.pop("pending_limits", None)
        if kind not in ("response.created", "response.completed", "response.failed", "response.incomplete"):
            return
        response = event.get("response")
        rid = _ws_label(response.get("id")) if isinstance(response, dict) else None
        if not rid:
            state.pop("pending_limits", None)  # unusable response: never hand its limits on
            return
        if rid in state["completed"]:
            return
        end = message.timestamp
        if not _finite_number(end):
            return
        try:
            timestamp = datetime.fromtimestamp(end, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return
        active = state["active"]
        for old_id, item in list(active.items()):
            if end - item["start"] > _WS_ACTIVE_TTL:
                del active[old_id]
        if kind == "response.created":
            if rid in active:
                return  # repeated creation must not reset the clock
            if len(active) >= _WS_MAX_ACTIVE:
                state["disabled"] = True
                active.clear()
                return
            active[rid] = {"start": end, "model": _ws_label(response.get("model"))}
            limits = state.pop("pending_limits", None)
            if limits:
                active[rid]["limits"] = limits
            return
        if len(state["completed"]) >= _WS_MAX_COMPLETED:
            state["disabled"] = True
            active.clear()
            return
        state["completed"][rid] = True
        observed = active.pop(rid, None)
        if kind != "response.completed":
            return
        start = observed["start"] if observed else None
        valid_timing = start is not None and end >= start
        usage = _ws_usage(response.get("usage"))
        p, c, total, cached = _usage_tuple(usage) or (None, None, None, None)
        cache_read, cache_write = _extract_cache_split(usage)
        host = _ws_host(flow)
        record = {
            "ts": timestamp,
            "host": host,
            "provider": _provider_for(host),
            "app": flow.metadata.get("app") or "unknown",
            "peer": flow.metadata.get("peer"),
            "method": flow.request.method,
            "path": (flow.request.path or "").split("?")[0],
            "status": None,  # HTTP 101 is not a model-response status
            "transport": "websocket",
            "response_id": rid,
            "response_status": "completed",
            "latency_s": round(end - start, 3) if valid_timing else None,
            "latency_basis": "response.created_to_completed" if valid_timing else None,
            "model": _ws_label(response.get("model")) or (observed["model"] if observed else None),
            "request_msgs": None,  # no verified request/response correlation contract
            "prompt_tokens": p,
            "completion_tokens": c,
            "total_tokens": total,
            "cached_tokens": cached,
            "reasoning_tokens": _extract_reasoning(usage),
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
            "key_fp": _fingerprint_key(flow.request.headers),
        }
        # Neither allowed provider documents usage.cost as a USD charge.
        # OpenRouter monetary extraction remains on its supported HTTP path.
        limits = observed.get("limits") if observed else None
        if limits:
            record["limits"] = limits
        self._log(record)
        self._watch_chat(host, record["path"], bool(limits))

    def responseheaders(self, flow):
        """Let an SSE response pass live; keep a bounded copy for the usage.

        Only LLM hosts, only text/event-stream, only an uncompressed body
        (a streamed body is not decoded by mitmproxy). Everything else keeps
        the buffered path. Never raises: on any doubt the flow stays buffered.
        """
        try:
            resp = flow.response
            if not resp:
                return
            ctype = (resp.headers.get("Content-Type", "") or "").strip().lower()
            if not ctype.startswith("text/event-stream"):
                return
            encoding = (resp.headers.get("Content-Encoding", "") or "").strip().lower()
            if encoding and encoding != "identity":
                return
            if not _flow_is_llm(flow, _flow_host(flow)):
                return
            if len(self._sse) >= _SSE_MAX_LIVE:
                now = time.monotonic()
                for fid in [k for k, v in self._sse.items() if now - v.created > _SSE_STALE_S]:
                    del self._sse[fid]
                if len(self._sse) >= _SSE_MAX_LIVE:
                    return
            copy = _SseCopy()
            self._sse[flow.id] = copy
            try:
                resp.stream = _sse_tap(copy)
            except Exception:
                self._sse.pop(flow.id, None)
                raise
        except Exception as e:
            print(f"monitok_capture: sse passthrough skipped: {e}", file=sys.stderr)

    def error(self, flow):
        # Cut stream (client or upstream gone): no response hook will run.
        self._sse.pop(getattr(flow, "id", None), None)

    def response(self, flow):
        copy = self._sse.pop(getattr(flow, "id", None), None)
        if flow.response and flow.response.status_code == 101:
            return  # a WebSocket handshake is never a generation
        # Hostname lives in the Host header (or TLS SNI); flow.request.host is
        # a raw IP in local-capture mode. Prefer hostname for readable logs.
        host = _flow_host(flow)
        if not _flow_is_llm(flow, host):
            return
        provider = _provider_for(host)
        watch_host = host.lower().removesuffix(":443")
        headers = getattr(flow.response, "headers", None)
        if watch_host in _LIMIT_WATCH_HOSTS:
            self._watch_unparsed(watch_host, _unparsed_limit_headers(provider, headers))
        # App attribution resolved in request() while the connection was alive.
        app = flow.metadata.get("app") or "unknown"
        start = flow.request.timestamp_start or time.time()
        end = (flow.response.timestamp_end or time.time()) if flow.response else time.time()
        latency = max(0.0, end - start)
        req_text = flow.request.get_text() or ""
        raw_path = flow.request.path or ""
        _, _, req_qs = raw_path.partition("?")
        model, n_msgs = _extract_model(req_text, req_qs)
        # Native Gemini names the model in the path only; the OpenAI-compatible
        # mirror keeps its body model, which already won above.
        native_gemini = _gemini_model_from_path(raw_path)
        if not model:
            model = native_gemini
        if copy is not None:
            # Streamed live: the body was never stored, read the bounded copy.
            try:
                resp_text = copy.text()
            except Exception:
                resp_text = ""
        else:
            resp_text = flow.response.get_text() if flow.response else ""
        resp_model = _extract_resp_model(resp_text)
        if not resp_model and native_gemini:
            # Gemini echoes the served build in modelVersion, not model.
            resp_model = _gemini_resp_model(resp_text)
        if not model and not resp_model:
            # Telemetry, /models probes, pages: no model in the request, the
            # query or the response. Counted per host, not logged.
            self._count_skipped(host)
            return
        gemini_usage = _gemini_usage(resp_text) if native_gemini else None
        if gemini_usage is not None:
            p, c, t, cached, reasoning = gemini_usage
            # promptTokenCount already includes the cached part, like an OpenAI
            # prompt: cached_tokens carries it for the parser and the Anthropic
            # fields stay empty, so the OTel span keeps prompt as input_tokens
            # instead of adding the cache on top (see _to_otlp_span).
            cache_read, cache_write = None, None
        else:
            p, c, t, cached = _extract_usage(resp_text)
            reasoning = _extract_reasoning_tokens(resp_text)
            cache_read, cache_write = _extract_cache_split_body(resp_text)
        reported_cost = (
            _extract_reported_cost(resp_text) if provider == "openrouter" else None
        )
        try:
            key_fp = _fingerprint_key(flow.request.headers)
        except Exception:
            key_fp = None

        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "host": host,
            "provider": provider,
            "app": app,
            "peer": flow.metadata.get("peer"),
            "method": flow.request.method,
            "path": _clean_path(raw_path),
            "status": flow.response.status_code if flow.response else None,
            "latency_s": round(latency, 3),
            "model": model,
            "request_msgs": n_msgs,
            "prompt_tokens": p,
            "completion_tokens": c,
            "cached_tokens": cached,
            "total_tokens": t,
            "reasoning_tokens": reasoning,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
            "key_fp": key_fp,
        }
        if reported_cost is not None:
            record["reported_cost_usd"] = reported_cost
            record["reported_cost_source"] = "openrouter.usage.cost"
        if resp_model and resp_model != model:
            record["resp_model"] = resp_model
        try:
            record.update(_request_facts(
                flow.request.headers, headers, req_text, resp_text, record["status"], provider,
                getattr(copy, "first_ts", None), flow.request.timestamp_start))
        except Exception:
            pass
        limits = _extract_limits(provider, headers)
        if limits:
            record["limits"] = limits
        self._log(record)
        if record["status"] == 200:
            self._watch_chat(watch_host, record["path"].split("?")[0], bool(limits))
        if self._otlp:
            try:
                self._otlp.submit(_to_otlp_span(record, int(start * 1e9), int(end * 1e9)))
            except Exception as e:
                print(f"monitok_capture: OTLP span build failed: {e}", file=sys.stderr)


addons = [LLMCapture()]
