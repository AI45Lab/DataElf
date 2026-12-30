"""OpenAI-compatible LLM client for Trace2Exp ACE RSI (powered by httpx, zero secret logging)."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", flags=re.S | re.I)


@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    latency_ms: float = 0.0
    calls: int = 0

    def add(self, other: TokenUsage) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.cached_tokens += other.cached_tokens
        self.latency_ms += other.latency_ms
        self.calls += other.calls

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "latency_ms": round(self.latency_ms, 1),
            "calls": self.calls,
        }


class LLMClientProtocol(Protocol):
    def complete_json(self, system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], TokenUsage]: ...
    def complete_text(self, system_prompt: str, user_prompt: str) -> tuple[str, TokenUsage]: ...


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from LLM text, tolerating code fences or surrounding prose."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty LLM response")

    # 1. Direct parse
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 2. Markdown fenced block
    for match in _FENCE_RE.finditer(text):
        candidate = match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # 3. Balanced top-level braces scan
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        snippet = text[start : idx + 1]
                        try:
                            parsed = json.loads(snippet)
                            if isinstance(parsed, dict):
                                return parsed
                        except json.JSONDecodeError:
                            break
        start = text.find("{", start + 1)

    raise ValueError(f"Could not extract a valid JSON object from LLM output (len={len(text)})")


@dataclass
class OpenAICompatibleClient:
    """Minimal resilient OpenAI-compatible chat completions client."""

    api_base_url: str
    model: str
    api_key_env: str = "OPENAI_API_KEY"
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout_s: float = 180.0
    stream: bool = True
    reasoning_effort: str | None = None
    disable_thinking: bool = False
    max_retries: int = 3
    _local: threading.local = field(default_factory=threading.local, init=False, repr=False)
    _clients_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _all_clients: list[httpx.Client] = field(default_factory=list, init=False, repr=False)
    _congestion_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _congestion_events: int = field(default=0, init=False, repr=False)

    def _record_congestion(self) -> None:
        with self._congestion_lock:
            self._congestion_events += 1

    def pop_congestion_events(self) -> int:
        """Return and reset congestion events (429/5xx/timeouts) observed since last check."""
        with self._congestion_lock:
            count = self._congestion_events
            self._congestion_events = 0
            return count

    def _client(self) -> httpx.Client:
        client = getattr(self._local, "http", None)
        if client is None:
            client = httpx.Client(timeout=httpx.Timeout(self.timeout_s))
            self._local.http = client
            with self._clients_lock:
                self._all_clients.append(client)
        return client

    def close(self) -> None:
        with self._clients_lock:
            for client in self._all_clients:
                try:
                    client.close()
                except Exception:
                    pass
            self._all_clients.clear()
        if hasattr(self._local, "http"):
            self._local.http = None

    def _endpoint(self) -> str:
        base = self.api_base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _api_key(self) -> str:
        key = os.environ.get(self.api_key_env, "").strip()
        if not key:
            raise RuntimeError(f"Missing required API key environment variable: {self.api_key_env}")
        return key

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        expect_json: bool,
    ) -> tuple[str, TokenUsage]:
        url = self._endpoint()
        headers = {
            "Authorization": f"Bearer {self._api_key()}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        elif self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        if expect_json:
            payload["response_format"] = {"type": "json_object"}
        if self.stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}

        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            t0 = time.perf_counter()
            try:
                if self.stream:
                    content, finish_reason, usage_raw = self._post_stream(url, headers, payload, deadline=t0 + self.timeout_s)
                else:
                    content, finish_reason, usage_raw = self._post_once(url, headers, payload)

                latency_ms = (time.perf_counter() - t0) * 1000.0
                if not str(content).strip() and finish_reason == "length" and payload["max_tokens"] < 32768:
                    payload["max_tokens"] = min(32768, int(payload["max_tokens"]) * 2)
                    raise ValueError("Empty content due to max_tokens exhaustion during reasoning")
                details = usage_raw.get("prompt_tokens_details") or {}
                cached = int(details.get("cached_tokens") or usage_raw.get("prompt_cache_hit_tokens") or 0)
                usage = TokenUsage(
                    prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
                    completion_tokens=int(usage_raw.get("completion_tokens") or 0),
                    cached_tokens=cached,
                    latency_ms=latency_ms,
                    calls=1,
                )
                return str(content), usage
            except (httpx.HTTPError, ValueError) as exc:
                last_err = exc
                if isinstance(exc, httpx.HTTPError):
                    self._record_congestion()
                if attempt >= self.max_retries:
                    break
                time.sleep(min(15.0, 2.0 * (2**attempt)))

        raise RuntimeError(f"LLM request failed after {self.max_retries + 1} attempts: {type(last_err).__name__}")

    def _post_once(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> tuple[str, str | None, dict[str, Any]]:
        resp = self._client().post(url, headers=headers, json=payload)
        if resp.status_code == 400 and "response_format" in payload:
            payload.pop("response_format", None)
            resp = self._client().post(url, headers=headers, json=payload)
        if resp.status_code in (429, 500, 502, 503, 504):
            raise httpx.HTTPStatusError(
                f"Retryable status {resp.status_code}",
                request=resp.request,
                response=resp,
            )
        if 400 <= resp.status_code < 500:
            detail = resp.text[:300].replace("\n", " ")
            raise RuntimeError(f"Non-retryable HTTP {resp.status_code}: {detail}")
        resp.raise_for_status()
        body = resp.json()
        choices = body.get("choices") or []
        if not choices:
            raise ValueError("LLM response contained no choices")
        choice0 = choices[0]
        content = (choice0.get("message") or {}).get("content") or ""
        return str(content), choice0.get("finish_reason"), body.get("usage") or {}

    def _post_stream(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> tuple[str, str | None, dict[str, Any]]:
        content_parts: list[str] = []
        finish_reason: str | None = None
        usage_raw: dict[str, Any] = {}
        with self._client().stream("POST", url, headers=headers, json=payload) as resp:
            if resp.status_code == 400 and ("response_format" in payload or "stream_options" in payload):
                payload.pop("response_format", None)
                payload.pop("stream_options", None)
                return self._post_stream(url, headers, payload, deadline=deadline)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(
                    f"Retryable status {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            if 400 <= resp.status_code < 500:
                detail = resp.read().decode("utf-8", errors="replace")[:300].replace("\n", " ")
                raise RuntimeError(f"Non-retryable HTTP {resp.status_code}: {detail}")
            resp.raise_for_status()
            for raw_line in resp.iter_lines():
                if deadline is not None and time.perf_counter() > deadline:
                    raise httpx.ReadTimeout("Streaming response exceeded total wall-clock timeout")
                if not raw_line or not raw_line.startswith("data:"):
                    continue
                data = raw_line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                    usage_raw = chunk["usage"]
                choices = chunk.get("choices") or []
                if choices:
                    c0 = choices[0]
                    if c0.get("finish_reason") is not None:
                        finish_reason = str(c0["finish_reason"])
                    delta = c0.get("delta") or {}
                    piece = delta.get("content")
                    if isinstance(piece, str) and piece:
                        content_parts.append(piece)
        return "".join(content_parts), finish_reason, usage_raw

    def complete_text(self, system_prompt: str, user_prompt: str) -> tuple[str, TokenUsage]:
        return self._call(system_prompt, user_prompt, expect_json=False)

    def complete_json(self, system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], TokenUsage]:
        total_usage = TokenUsage()
        last_err: Exception | None = None
        for attempt in range(2):
            prompt = user_prompt
            if attempt == 1:
                prompt += "\n\nIMPORTANT: Your previous output was not valid JSON. Return ONLY a single valid JSON object."
            text, usage = self._call(system_prompt, prompt, expect_json=True)
            total_usage.add(usage)
            try:
                return extract_json_object(text), total_usage
            except ValueError as exc:
                last_err = exc
        raise RuntimeError(f"Failed to obtain valid JSON from LLM: {last_err}")
