"""LLM provider interface. Ollama first (existing client, retries, cache), OpenAI-compatible second."""
from __future__ import annotations
import json
import logging
from abc import ABC, abstractmethod

import os
import threading

import requests

from app.adapters.vendor.ollama_client import OllamaClient
from app.config import Settings

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


class LLMProvider(ABC):
    name = "base"

    @abstractmethod
    def complete(self, prompt: str, *, json_mode: bool = False, num_predict: int | None = None) -> str: ...

    def available(self) -> bool:
        return True


class OllamaProvider(LLMProvider):
    name = "ollama"

    def __init__(self, url: str, model: str, client: OllamaClient | None = None, hard_timeout_s: float | None = None):
        # The client retries and backs off inside one call (up to ~6 minutes when the host is down). A hard wall-clock cap
        # keeps one dead call from holding a worker, so a stop or a delete never waits minutes on it.
        self.hard_timeout_s = float(os.environ.get("LLM_HARD_TIMEOUT_S", "300")) if hard_timeout_s is None else hard_timeout_s
        # The HTTP read timeout must not be shorter than the hard cap: a cold model load takes minutes, and a fixed 120 s read
        # timeout made requests fail with a 500 long before LLM_HARD_TIMEOUT_S, whatever it was set to.
        read_s = int(self.hard_timeout_s) + 5 if self.hard_timeout_s > 0 else 600
        self.client = client or OllamaClient(model=model, url=url, max_retries=2, timeout=max(120, read_s))

    def complete(self, prompt: str, *, json_mode: bool = False, num_predict: int | None = None) -> str:
        box: dict = {}
        # num_predict caps the generated tokens. Without it a small model can ramble for minutes on a 100-token answer.
        options = {"num_predict": int(num_predict)} if num_predict else None
        # OLLAMA_THINK=false sends think:false so a thinking model (gemma4, qwen3...) does not burn its token budget on hidden
        # reasoning and return an empty answer. Off by default: only sent when the host has confirmed it behaves.
        think = os.environ.get("OLLAMA_THINK", "").strip().lower()
        extra = {"think": think in ("1", "true", "yes", "on")} if think in ("0", "false", "no", "off", "1", "true", "yes", "on") else None

        def call() -> None:
            try:
                box["r"] = self.client.post(prompt, fmt="json" if json_mode else None, **({"options": options} if options else {}), **({"extra": extra} if extra else {}))
            except Exception as exc:  # noqa: BLE001 - surfaced below as an LLMError
                box["e"] = exc
        t = threading.Thread(target=call, daemon=True, name="ollama-call")
        t.start()
        t.join(self.hard_timeout_s if self.hard_timeout_s > 0 else None)
        if t.is_alive():
            raise LLMError(f"Ollama did not answer within {self.hard_timeout_s:.0f}s")
        if "e" in box:
            raise LLMError(f"Ollama call failed: {box['e']}")
        r = box.get("r")
        if not r or "response" not in r:
            raise LLMError("Ollama returned no response")
        return str(r["response"])


class OpenAICompatProvider(LLMProvider):
    name = "openai"

    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url, self.api_key, self.model = base_url.rstrip("/"), api_key, model

    def available(self) -> bool:
        return bool(self.base_url and self.model)

    def complete(self, prompt: str, *, json_mode: bool = False, num_predict: int | None = None) -> str:
        body = {"model": self.model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.4}
        if num_predict is not None:
            body["max_tokens"] = num_predict
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        r = requests.post(f"{self.base_url}/chat/completions", json=body, timeout=120,
                          headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})
        if r.status_code >= 400:
            raise LLMError(f"OpenAI-compatible provider error {r.status_code}")
        return r.json()["choices"][0]["message"]["content"]


class FallbackChain(LLMProvider):
    """Tries providers in order; raises LLMError only when all fail."""
    name = "chain"

    def __init__(self, providers: list[LLMProvider]):
        self.providers = providers

    def complete(self, prompt: str, *, json_mode: bool = False, num_predict: int | None = None) -> str:
        errs = []
        for p in self.providers:
            try:
                return p.complete(prompt, json_mode=json_mode, **({"num_predict": num_predict} if num_predict else {}))
            except Exception as exc:  # noqa: BLE001
                log.warning("LLM provider %s failed: %s", p.name, exc)
                errs.append(f"{p.name}: {exc}")
        raise LLMError("; ".join(errs) or "no LLM providers")


def build_llm(s: Settings) -> LLMProvider | None:
    chain: list[LLMProvider] = []
    if s.ollama_api_url:
        chain.append(OllamaProvider(s.ollama_api_url, s.ollama_model))
    oa = OpenAICompatProvider(s.openai_base_url, s.openai_api_key, s.openai_model)
    if oa.available():
        chain.append(oa)
    return FallbackChain(chain) if chain else None


def parse_json_block(text: str) -> dict:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("{"):]
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b < 0:
        raise LLMError("no JSON object in LLM output")
    return json.loads(t[a:b + 1])


def ask(llm, prompt: str, *, json_mode: bool = False, num_predict: int | None = None) -> str:
    """Call llm.complete with an output-token cap. A provider (or test double) whose complete() predates num_predict is
    called without it, so the cap is an optimisation and never a new way to fail. A thinking model can spend the whole
    budget on hidden reasoning and answer 200 with an EMPTY response: that is retried once with a 4x cap (max 2000), then
    once with no cap, so an empty answer never reaches the user as an error."""
    if not num_predict:
        return llm.complete(prompt, json_mode=json_mode)
    caps = [num_predict, min(2000, num_predict * 4), None]
    out = ""
    for cap in caps:
        try:
            out = llm.complete(prompt, json_mode=json_mode, num_predict=cap) if cap else llm.complete(prompt, json_mode=json_mode)
        except TypeError:
            out = llm.complete(prompt, json_mode=json_mode)   # a double that predates num_predict
        if (out or "").strip():
            return out
        log.warning("LLM returned an empty answer at num_predict=%s; retrying with a larger budget", cap)
    return out
