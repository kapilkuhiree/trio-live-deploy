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

# Profile names for the two NVIDIA Nemotron variants.  Kept here so set_model
# and the auto-router agree on exactly one spelling.
MODEL_ULTRA = "nvidia/nemotron-3-ultra-550b-a55b"
MODEL_FAST = "nvidia/nemotron-3.5-lightning-30b-a3b"


class LLMError(RuntimeError):
    pass


class LLM:
    def __init__(self, providers: List[Dict[str, Any]], store, day_fn) -> None:
        self.providers = providers
        self.store = store
        self._day = day_fn
        self.last_provider = ""
        self.last_tier = ""
        self.last_route = ""
        # Auto-router is the default: every free-text message is classified and
        # sent to the cheapest model that can actually answer it.  A manual
        # /model pin flips this to manual and persists across restarts.
        self.auto_route = self.store.get("router_mode", "auto") != "manual"
        # Snapshot the configured model per provider.  Tier switching mutates
        # the live dicts, so without a baseline a "fast" turn would leak into
        # the "balanced" turn that follows it.
        for _p in self.providers:
            _p.setdefault("_base_model", _p.get("model"))
            _p.setdefault("_base_reasoning", _p.get("reasoning"))
            _p.setdefault("_base_extra", _p.get("extra_payload"))
        saved = self.store.get("active_model", "")
        if saved and not self.auto_route:
            self.set_model(saved, save=False)

    # -------------------------------------------------------------- routing
    def set_router(self, state: str) -> str:
        key = state.lower().strip()
        if key in ("on", "auto", "yes", "1", "true"):
            self.auto_route = True
            self.store.put("router_mode", "auto")
            self.last_tier = ""
            return ("Auto-router ON. Each message is classified and sent to the "
                    "best tier: deep (reasoning) / fast (chat) / vision (charts).")
        if key in ("off", "manual", "pin", "0", "false"):
            self.auto_route = False
            self.store.put("router_mode", "manual")
            pin = (self.store.get("active_model", "")
                   or (self.providers[0]["name"] if self.providers else "none"))
            return f"Auto-router OFF. Pinned to {pin}; use /model to change it."
        return "usage: /router on   or   /router off"

    def route_summary(self) -> str:
        state = "AUTO (per-message)" if self.auto_route else "MANUAL (pinned)"
        head = f"router: {state}"
        if self.auto_route and self.last_route:
            head += f"\nlast: {self.last_route}"
        if not self.providers:
            return head + "\nno providers configured"
        tiers = []
        for tier in ("deep", "fast", "vision", "balanced"):
            name = self._tier_provider(tier)
            tiers.append(f"  {tier:<9} -> {name}")
        return head + "\n" + "\n".join(tiers)

    def _tier_provider(self, tier: str) -> str:
        provs = self._candidates(tier)
        if not provs:
            return "none"
        p = provs[0]
        return f"{p['name']} ({p.get('model')})"

    def _candidates(self, tier: str) -> List[Dict[str, Any]]:
        """Order the provider chain for a tier without losing the fallbacks.

        A tier only changes *priority*: the full chain still follows behind, so
        an exhausted or dead preferred provider degrades instead of failing.
        Every call first restores each provider to its configured baseline, so
        tiers never leak into one another.
        """
        provs = list(self.providers)
        for prov in provs:
            _restore(prov)
        if not tier:
            self.last_tier = "pinned"
            return provs
        self.last_tier = tier
        if tier == "vision":
            provs.sort(key=lambda p: 0 if _is_vision(p) else 1)
            return provs
        idx = next((i for i, p in enumerate(provs) if _is_tierable(p)), None)
        if idx is None:
            return provs
        prov = provs[idx]
        if tier == "deep":
            prov["model"] = MODEL_ULTRA
            prov["reasoning"] = True
            prov.pop("extra_payload", None)
            provs.insert(0, provs.pop(idx))
        elif tier == "fast":
            prov["model"] = MODEL_FAST
            prov["reasoning"] = False
            prov["extra_payload"] = {"chat_template_kwargs":
                                     {"enable_thinking": False}}
            provs.insert(0, provs.pop(idx))
        # "balanced" deliberately leaves the configured order alone.
        return provs

    def set_model(self, name: str, *, save: bool = True) -> str:
        key = name.lower().strip()
        if key in ("ultra", "deep", "smart", "550b"):
            for i, prov in enumerate(self.providers):
                if prov["name"].lower() == "nvidia":
                    prov["model"] = MODEL_ULTRA
                    prov["reasoning"] = True
                    prov.pop("extra_payload", None)
                    _rebase(prov)
                    self.providers.insert(0, self.providers.pop(i))
                    if save:
                        self.store.put("active_model", key)
                        self.store.put("router_mode", "manual")
                        self.auto_route = False
                    return f"nvidia ({MODEL_ULTRA} [deep thinking])"
        elif key in ("fast", "quick", "lightning", "30b"):
            for i, prov in enumerate(self.providers):
                if prov["name"].lower() == "nvidia":
                    prov["model"] = MODEL_FAST
                    prov["reasoning"] = False
                    prov["extra_payload"] = {"chat_template_kwargs":
                                             {"enable_thinking": False}}
                    _rebase(prov)
                    self.providers.insert(0, self.providers.pop(i))
                    if save:
                        self.store.put("active_model", key)
                        self.store.put("router_mode", "manual")
                        self.auto_route = False
                    return f"nvidia ({MODEL_FAST} [fast chat])"
        for i, prov in enumerate(self.providers):
            if prov["name"].lower() == key:
                self.providers.insert(0, self.providers.pop(i))
                if save:
                    self.store.put("active_model", key)
                    self.store.put("router_mode", "manual")
                    self.auto_route = False
                return f"{prov['name']} ({prov.get('model')})"
        return ""

    @property
    def available(self) -> bool:
        return bool(self.providers)

    def transcribe(self, mime: str, data_b64: str) -> str:
        """Speech-to-text for Telegram voice notes.

        Gemini is the only provider here that accepts audio, and its dedicated
        transcribe endpoint is ~20x faster than asking a general model to do it
        (2 s vs 40 s on a 9-second clip).
        """
        geminis = [p for p in self.providers if p.get("kind") == "gemini"]
        if not geminis:
            raise LLMError("voice notes need a Gemini key (set GEMINI_API_KEY)")
        prov = geminis[0]
        models = _dedupe(list(prov.get("transcribe_models") or []) +
                         ["gemini-3.5-transcribe", "gemini-transcribe-1"])
        errors: List[str] = []
        for model in models:
            try:
                text = self._transcribe_one(prov, model, mime, data_b64)
            except _ModelGone as exc:
                errors.append(f"{model}: {exc}")
                continue
            except Exception as exc:
                errors.append(f"{model}: {_short(exc)}")
                continue
            if text:
                self.store.quota_bump(self._day(), prov["name"])
                self.last_provider = prov["name"]
                return text
            errors.append(f"{model}: empty transcription")
        raise LLMError("; ".join(errors) or "transcription failed")

    def _transcribe_one(self, prov, model: str, mime: str, data_b64: str) -> str:
        payload = {
            "contents": [{"role": "user", "parts": [
                {"text": "Transcribe this recording exactly as spoken. "
                         "Preserve numbers and ticker symbols. "
                         "Output only the words, no commentary."},
                {"inlineData": {"mimeType": mime, "data": data_b64}}]}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 800},
        }
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent?key={prov['api_key']}")
        try:
            body = _post_json(url, payload, headers={}, timeout=120)
        except urllib.error.HTTPError as exc:
            detail = _read_err(exc)
            if exc.code in (404, 400) and "model" in detail.lower():
                raise _ModelGone(f"model {model} unavailable")
            raise LLMError(f"HTTP {exc.code}: {detail}")
        try:
            parts = body["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts).strip()
        except (KeyError, IndexError):
            raise LLMError(f"no candidates ({body.get('promptFeedback', {})})")

    def chat(self, messages: List[Dict[str, str]], *, max_tokens: int = 700,
             temperature: float = 0.2, tier: str = "",
             images: Optional[List[Dict[str, str]]] = None) -> str:
        if not self.providers:
            raise LLMError("no LLM provider configured")
        candidates = self._candidates(tier)
        if images:
            # Only a multimodal provider can look at a chart; text-only models
            # would hallucinate instead of admitting they cannot see it.
            candidates = [p for p in candidates if _is_vision(p)]
            if not candidates:
                raise LLMError("no vision-capable provider configured "
                               "(add GEMINI_API_KEY to agent.env)")
            tier = "vision"
        # Reasoning models spend tokens thinking before answering.  Give the
        # deep tier room or the reply comes back truncated mid-analysis.
        if tier == "deep":
            max_tokens = max(max_tokens, 1400)
        errors: List[str] = []
        for prov in candidates:
            name = prov["name"]
            budget = int(prov.get("daily", 1000))
            used = self.store.quota_used(self._day(), name)
            if used >= budget:
                errors.append(f"{name}: daily budget {used}/{budget} spent")
                continue
            try:
                text = self._one(prov, messages, max_tokens, temperature, images)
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
             max_tokens: int, temperature: float,
             images: Optional[List[Dict[str, str]]] = None) -> str:
        kind = prov.get("kind", "openai")
        if kind == "gemini":
            return self._gemini(prov, messages, max_tokens, temperature, images)
        return self._openai(prov, messages, max_tokens, temperature)

    def _gemini(self, prov, messages, max_tokens, temperature,
                images: Optional[List[Dict[str, str]]] = None) -> str:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        contents = [
            {"role": "model" if m["role"] == "assistant" else "user",
             "parts": [{"text": m["content"]}]}
            for m in messages if m["role"] != "system"
        ]
        if images:
            # Attach to the most recent user turn: that is the one asking about
            # the picture the owner just sent.
            for turn in reversed(contents):
                if turn["role"] == "user":
                    turn["parts"] += [{"inlineData": img} for img in images]
                    break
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


def _is_vision(prov: Dict[str, Any]) -> bool:
    """True for providers that accept image content (screenshots)."""
    return bool(prov.get("vision")) or prov.get("kind") == "gemini"


def _is_tierable(prov: Dict[str, Any]) -> bool:
    """True for providers whose model can be swapped between deep and fast."""
    return prov.get("name", "").lower() == "nvidia" or bool(prov.get("tiers"))


def _restore(prov: Dict[str, Any]) -> None:
    """Reset one provider to the model it was configured with."""
    if "_base_model" not in prov:
        return
    prov["model"] = prov["_base_model"]
    if prov.get("_base_reasoning") is None:
        prov.pop("reasoning", None)
    else:
        prov["reasoning"] = prov["_base_reasoning"]
    if prov.get("_base_extra"):
        prov["extra_payload"] = dict(prov["_base_extra"])
    else:
        prov.pop("extra_payload", None)


def _rebase(prov: Dict[str, Any]) -> None:
    """Make the current model the new configured baseline (after a manual pin)."""
    prov["_base_model"] = prov.get("model")
    prov["_base_reasoning"] = prov.get("reasoning")
    prov["_base_extra"] = prov.get("extra_payload")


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
