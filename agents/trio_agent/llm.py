"""Free-tier LLM access with automatic failover and a per-day quota ledger.

Two wire formats cover every provider we care about:

* ``gemini``  - Google Generative Language API
* ``openai``  - any OpenAI-compatible /chat/completions endpoint
               (Groq, OpenRouter, Cerebras, Mistral, local llama.cpp ...)

No SDK, no async, no streaming: one request in, one string out.  A provider
that returns 429/5xx or has burned its daily budget is skipped, so exhausting
one free tier degrades the agent instead of breaking it.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

UA = "trio-agent/1.0"


class LLMError(RuntimeError):
    pass


class LLM:
    def __init__(self, providers: List[Dict[str, Any]], store, day_fn) -> None:
        self.providers = providers
        self.store = store
        self._day = day_fn
        self.last_provider = ""

    @property
    def available(self) -> bool:
        return bool(self.providers)

    def chat(self, messages: List[Dict[str, str]], *, max_tokens: int = 700,
             temperature: float = 0.2) -> str:
        if not self.providers:
            raise LLMError("no LLM provider configured")
        errors: List[str] = []
        for prov in self.providers:
            name = prov["name"]
            budget = int(prov.get("daily", 1000))
            used = self.store.quota_used(self._day(), name)
            if used >= budget:
                errors.append(f"{name}: daily budget {used}/{budget} spent")
                continue
            try:
                text = self._one(prov, messages, max_tokens, temperature)
            except _ModelGone as exc:
                errors.append(f"{name}: {exc}")
                continue
            except Exception as exc:
                errors.append(f"{name}: {_short(exc)}")
                continue
            self.store.quota_bump(self._day(), name)
            self.last_provider = name
            if text.strip():
                return text.strip()
            errors.append(f"{name}: empty reply")
        raise LLMError("; ".join(errors) or "all providers failed")

    # ---------------------------------------------------------------- single
    def _one(self, prov: Dict[str, Any], messages: List[Dict[str, str]],
             max_tokens: int, temperature: float) -> str:
        kind = prov.get("kind", "openai")
        if kind == "gemini":
            return self._gemini(prov, messages, max_tokens, temperature)
        return self._openai(prov, messages, max_tokens, temperature)

    def _gemini(self, prov, messages, max_tokens, temperature) -> str:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        contents = [
            {"role": "model" if m["role"] == "assistant" else "user",
             "parts": [{"text": m["content"]}]}
            for m in messages if m["role"] != "system"
        ]
        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature,
                                 "maxOutputTokens": max_tokens},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}

        models = _dedupe([prov.get("model", "")] + list(prov.get("fallback_models", [])))
        last: Optional[Exception] = None
        for model in [m for m in models if m]:
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{model}:generateContent?key={prov['api_key']}")
            try:
                body = _post_json(url, payload, headers={}, timeout=60)
            except urllib.error.HTTPError as exc:
                detail = _read_err(exc)
                if exc.code in (404, 400) and "model" in detail.lower():
                    last = _ModelGone(f"model {model} unavailable")
                    continue
                raise LLMError(f"HTTP {exc.code}: {detail}")
            try:
                parts = body["candidates"][0]["content"]["parts"]
                return "".join(p.get("text", "") for p in parts)
            except (KeyError, IndexError):
                blocked = body.get("promptFeedback", {})
                raise LLMError(f"no candidates ({blocked})")
        raise last or _ModelGone("no usable gemini model")

    def _openai(self, prov, messages, max_tokens, temperature) -> str:
        base = prov["base"].rstrip("/")
        url = f"{base}/chat/completions"
        payload: Dict[str, Any] = {
            "model": prov["model"],
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        # Reasoning models spend the token budget thinking before they write
        # the answer, so a 700-token cap can return content=null with the
        # whole reply inside reasoning_content.  Give them room.
        if prov.get("reasoning"):
            payload["max_tokens"] = max(max_tokens * 4, 900)
        payload.update(prov.get("extra_payload") or {})
        headers = {"Authorization": f"Bearer {prov['api_key']}"}
        if "openrouter" in base:
            headers["HTTP-Referer"] = "https://trio.local"
            headers["X-Title"] = "TRIO agent"
        try:
            body = _post_json(url, payload, headers=headers, timeout=90)
        except urllib.error.HTTPError as exc:
            detail = _read_err(exc)
            if exc.code == 404:
                raise _ModelGone(f"model {prov.get('model')} unavailable")
            raise LLMError(f"HTTP {exc.code}: {detail}")
        try:
            message = body["choices"][0]["message"]
        except (KeyError, IndexError):
            raise LLMError(f"unexpected reply: {str(body)[:200]}")
        text = (message.get("content") or "").strip()
        if not text:
            # Nemotron/DeepSeek-style reasoners put the only text here when
            # they hit the cap mid-thought.  Better a messy answer than none.
            text = (message.get("reasoning_content")
                    or message.get("reasoning") or "").strip()
        return text


class _ModelGone(LLMError):
    """Model name no longer exists - try the next candidate, not the next key."""


def _post_json(url: str, payload: Dict[str, Any], *, headers: Dict[str, str],
               timeout: int, want_headers: bool = False):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "User-Agent": UA, **headers},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8", "replace"))
        if want_headers:
            return body, dict(resp.headers)
        return body


def _read_err(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", "replace")[:300]
    except Exception:
        return str(exc)


def _short(exc: Exception) -> str:
    text = str(exc).replace("\n", " ")
    return text[:200]


def _dedupe(items: List[str]) -> List[str]:
    seen, out = set(), []
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


def limits(providers: List[Dict[str, Any]]) -> None:
    """Print the provider's own rate-limit headers where it publishes them.

    Groq/Cerebras/OpenRouter return x-ratelimit-*; NVIDIA and Pollinations
    return none, so "no headers" is information too, not a failure.
    """
    if not providers:
        print("no providers configured (set an API key in agent.env)")
        return
    for prov in providers:
        name = prov["name"]
        if prov.get("kind", "openai") == "gemini":
            payload = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                       "generationConfig": {"maxOutputTokens": 1}}
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
                   f"{prov.get('model')}:generateContent?key={prov['api_key']}")
            headers = {}
        else:
            payload = {"model": prov.get("model"),
                       "messages": [{"role": "user", "content": "hi"}],
                       "max_tokens": 1}
            url = f"{prov['base'].rstrip('/')}/chat/completions"
            headers = {"Authorization": f"Bearer {prov['api_key']}"}
        try:
            _, hdrs = _post_json(url, payload, headers=headers, timeout=30,
                                 want_headers=True)
            print(f"{name:<12} ok       {_rl(hdrs)}")
        except urllib.error.HTTPError as exc:
            print(f"{name:<12} HTTP {exc.code} {_rl(dict(exc.headers or {}))}")
        except Exception as exc:
            print(f"{name:<12} FAIL     {exc}")


def _rl(headers: Dict[str, str]) -> str:
    wanted = {k: v for k, v in headers.items()
              if k.lower().startswith("x-ratelimit") or k.lower() == "retry-after"}
    if not wanted:
        return "(no rate-limit headers returned)"
    return " ".join(f"{k}={v}" for k, v in sorted(wanted.items()))


def probe(providers: List[Dict[str, Any]]) -> None:
    """CLI helper: try one tiny completion per provider and report."""
    class _NullStore:
        @staticmethod
        def quota_used(*_a):
            return 0

        @staticmethod
        def quota_bump(*_a):
            return None

    llm = LLM(providers, _NullStore(), lambda: "probe")
    if not providers:
        print("no providers configured (set an API key in agent.env)")
        return
    for prov in providers:
        try:
            started = time.time()
            out = llm._one(prov, [{"role": "user", "content": "Reply with: OK"}], 20, 0.0)
            print(f"{prov['name']:<12} ok  {time.time()-started:5.1f}s  {out.strip()[:60]!r}")
        except Exception as exc:
            print(f"{prov['name']:<12} FAIL {exc}", file=sys.stderr)
