"""LLM gateway: ONE place that talks to models.

Extracted from: pd `llm.py` (provider fallback chain, too-similar retry, summary)
+ savoury `ordering_llm.py` (strict JSON action contract, tolerant JSON parsing).

Changes:
  * Providers are pluggable objects; Gemini / Groq imported lazily.
  * Everything is `async` and time-boxed. (savoury calls the *sync* Gemini client
    inside `async def` in its hot path — the same blocking-event-loop bug as pd's
    audit C2. There is no sync path here to get wrong.)
  * Every call is metered per tenant (`usage`), which is what makes the
    product billable.
  * No prompts live here. Prompts are assembled by the runtime from
    persona + playbook + capability context.
"""
from __future__ import annotations
import asyncio, json, re, time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Protocol

import httpx

from hooze.runtime.models import Interpretation


class LLMUnavailable(Exception):
    """Every provider failed. The pipeline turns this into a human handoff, never a silent drop."""


class LLMProvider(Protocol):
    name: str
    async def generate(self, *, system: str, prompt: str, json_mode: bool, max_tokens: int, temperature: float) -> str: ...
    async def embed(self, text: str, dims: int, kind: str = "query") -> list[float]: ...


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, model: str, embedding_model: str):
        self.api_key, self.model, self.embedding_model, self._client = api_key, model, embedding_model, None

    def _c(self):
        if self._client is None:
            from google import genai
            self._client = genai.Client(api_key=self.api_key)
        return self._client

    async def generate(self, *, system, prompt, json_mode, max_tokens, temperature) -> str:
        from google.genai import types
        cfg = types.GenerateContentConfig(system_instruction=system, max_output_tokens=max_tokens, temperature=temperature,
                                          response_mime_type="application/json" if json_mode else None)
        resp = await self._c().aio.models.generate_content(model=self.model, contents=prompt, config=cfg)
        text = (resp.text or "").strip()
        if not text:
            raise ValueError("gemini returned empty response")
        return text

    @staticmethod
    def _prompt_tasks(model: str) -> bool:
        """gemini-embedding-2 and later REJECT the task_type parameter: the task is written into the text instead. gemini-embedding-001 still uses task_type."""
        m = (model or "").lower().replace("models/", "")
        return m.startswith("gemini-embedding-") and not m.startswith("gemini-embedding-001") and not m.startswith("gemini-embedding-exp")

    async def embed(self, text: str, dims: int, kind: str = "query") -> list[float]:
        """kind="document" for text being INDEXED, "query" for the customer's question. The two are embedded differently on purpose:
          * gemini-embedding-2:   no task_type; query -> `task: search result | query: …`, document -> `title: … | text: …` (Google's documented format)
          * gemini-embedding-001: task_type RETRIEVAL_DOCUMENT / RETRIEVAL_QUERY
        The two models' vectors are NOT comparable, so changing EMBEDDING_MODEL means every stored document must be re-embedded
        (activation does this automatically because the model name is part of each document's hash)."""
        from google.genai import types
        if self._prompt_tasks(self.embedding_model):
            if kind == "document":
                title, _, body = text.partition("\n")
                content = f"title: {title.strip() or 'none'} | text: {body.strip() or title.strip()}" if body else f"title: none | text: {text}"
            else:
                content = f"task: search result | query: {text}"
            cfg = types.EmbedContentConfig(output_dimensionality=dims)
        else:
            content = text
            cfg = types.EmbedContentConfig(task_type="RETRIEVAL_DOCUMENT" if kind == "document" else "RETRIEVAL_QUERY", output_dimensionality=dims)
        r = await self._c().aio.models.embed_content(model=self.embedding_model, contents=content, config=cfg)
        return _unit(list(r.embeddings[0].values))


def _unit(v: list[float]) -> list[float]:
    """Vectors shortened below the model's full size are not unit length; normalise so similarity scores mean the same everywhere."""
    n = sum(x * x for x in v) ** 0.5
    return v if n == 0 or abs(n - 1.0) < 1e-3 else [x / n for x in v]


class OpenAICompatProvider:
    """Groq / OpenRouter / any OpenAI-compatible endpoint."""
    def __init__(self, name: str, base_url: str, api_key: str, model: str, reasoning_effort: str = "", http_factory: Optional[Callable[..., Any]] = None):
        self.name, self.base_url, self.api_key, self.model = name, base_url.rstrip("/"), api_key, model
        self.reasoning_effort = reasoning_effort                     # "low" => gpt-oss thinks briefly: faster, and never spends the whole budget before answering
        self._http = http_factory or (lambda timeout=30.0: httpx.AsyncClient(timeout=timeout))

    async def generate(self, *, system, prompt, json_mode, max_tokens, temperature) -> str:
        body: dict[str, Any] = {"model": self.model, "max_tokens": max_tokens, "temperature": temperature,
                                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        async with self._http(30.0) as c:
            r = await c.post(f"{self.base_url}/chat/completions", json=body, headers={"Authorization": f"Bearer {self.api_key}"})
        if r.status_code != 200:
            raise RuntimeError(f"{self.name} {r.status_code}: {r.text[:200]}")
        choice = r.json()["choices"][0]
        text = (choice["message"]["content"] or "").strip()
        if not text:
            raise ValueError(f"{self.name} returned empty response (finish_reason={choice.get('finish_reason')}). A reasoning model can spend its whole "
                             f"token budget thinking before it answers: set GROQ_REASONING_EFFORT=low (or raise the token limit).")
        return text

    async def embed(self, text: str, dims: int, kind: str = "query") -> list[float]:
        raise NotImplementedError(f"{self.name} does not provide embeddings")


def parse_interpretation(raw: str) -> Optional[Interpretation]:
    """Tolerant parse: strips ``` fences, falls back to the first {...} block. None if unusable."""
    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    block = re.search(r"\{.*\}", cleaned, re.DOTALL)
    for candidate in (cleaned, block.group(0) if block else None):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict) and isinstance(data.get("reply"), str):
            actions = []
            for a in data.get("actions") or []:
                if isinstance(a, dict) and a.get("function"):
                    fn = a["function"]
                    actions.append({"function": fn, "args": {k: v for k, v in a.items() if k != "function"}})
            try:
                return Interpretation(actions=actions, reply=data["reply"], intent=data.get("intent"))
            except Exception:
                return None
    return None


@dataclass
class InterpretResult:
    interpretation: Interpretation
    provider: str
    degraded: bool = False   # True => model answered but not in the contract; we fell back to a safe reply


UsageRecorder = Callable[[str, str, float, dict], Awaitable[None]]

REPAIR_SUFFIX = "\n\nIMPORTANT: your previous answer was not valid JSON. Reply with ONLY the JSON object described above: no commentary, no code fences."


INTERPRET_TOKENS = 900
INTERPRET_RETRY_TOKENS = 1800     # the retry exists mostly for models that ran out of budget (a reasoning model "thinking" through it): same budget again fails the same way


class LLMGateway:
    """Provider chain with a per-provider COOLDOWN (a small circuit breaker).

    Without it, every turn re-tried a dead/slow primary and paid its full timeout before reaching the fallback (the real
    24s turn in the first live test), and the knowledge lookup (embed) paid it AGAIN before interpretation. Now a provider that
    just failed is skipped for `provider_cooldown` seconds. Policy differs by purpose, on purpose:
      * generate: if EVERY provider is cooling we still try them all. Failing closed here escalates customers to a human and
        PAUSES the AI for them, which is far worse than one slow turn.
      * embed (live knowledge lookup, `fail_fast=True`): fail fast; the pipeline already degrades to "lookup unavailable".
    """
    def __init__(self, providers: list[LLMProvider], *, timeout: float = 20.0, embedding_dims: int = 768,
                 usage: Optional[UsageRecorder] = None, events=None, provider_cooldown: float = 30.0,
                 now: Callable[[], float] = time.monotonic, hedge_after: float = 0.0):
        self.providers, self.timeout, self.dims, self._usage, self.events = providers, timeout, embedding_dims, usage, events
        self.hedge_after = hedge_after
        self.cooldown, self._now, self._cool = provider_cooldown, now, {}
        self._last_embed_error: dict[str, str] = {}

    def embedding_recipe(self) -> str:
        """Identifies HOW stored vectors were made (provider + model + size). Part of each knowledge document's hash, so switching the
        embedding model re-embeds everything on the next activation instead of leaving vectors that no longer match the questions."""
        return "|".join(f"{p.name}:{p.embedding_model}:{self.dims}" for p in self.providers if getattr(p, "embedding_model", None))

    def status(self) -> list[dict]:
        """For the operator health panel: which providers are configured and whether any is being skipped right now."""
        t = self._now()
        left = lambda p, k: max(0, round(self._cool.get((p.name, k), 0.0) - t))
        return [{"name": p.name, "model": getattr(p, "model", None), "cooling_generate_s": left(p, "gen"), "cooling_embed_s": left(p, "embed")} for p in self.providers]

    def _cooling(self, p, kind: str) -> bool:
        return self._cool.get((p.name, kind), 0.0) > self._now()

    def _trip(self, p, kind: str) -> None:
        if self.cooldown > 0:
            self._cool[(p.name, kind)] = self._now() + self.cooldown

    def _clear(self, p, kind: str) -> None:
        self._cool.pop((p.name, kind), None)

    async def _meter(self, tenant_id: str, kind: str, provider: str, purpose: str, ms: float) -> None:
        if self._usage:
            try:
                await self._usage(tenant_id, kind, 1.0, {"provider": provider, "purpose": purpose, "latency_ms": round(ms)})
            except Exception:
                pass

    async def generate(self, tenant_id: str, *, system: str, prompt: str, json_mode: bool = False, max_tokens: int = 600,
                       temperature: float = 0.6, purpose: str = "reply", exclude: frozenset = frozenset()) -> tuple[str, str]:
        """Try providers in order. HEDGE (audit HZ-005): if the current one has not answered within `hedge_after` seconds, the next one
        is started alongside it and the first good answer wins (the other is cancelled). A slow primary used to cost the customer its
        whole timeout (p90 turn 11.9 s in production) before the fallback was even asked."""
        failed: list[str] = []
        slow: list[str] = []
        loop = asyncio.get_event_loop()
        pool = [p for p in self.providers if p.name not in exclude] or list(self.providers)      # `exclude` is a preference, never a reason to fail
        queue = [p for p in pool if not self._cooling(p, "gen")] or list(pool)                  # all cooling => still try
        running: dict[asyncio.Task, tuple] = {}

        def start(p) -> None:
            call = p.generate(system=system, prompt=prompt, json_mode=json_mode, max_tokens=max_tokens, temperature=temperature)
            running[asyncio.ensure_future(asyncio.wait_for(call, self.timeout))] = (p, loop.time())

        try:
            while queue or running:
                if not running:
                    start(queue.pop(0))
                hedge = self.hedge_after if (queue and self.hedge_after > 0) else None
                done, _ = await asyncio.wait(list(running), timeout=hedge, return_when=asyncio.FIRST_COMPLETED)
                if not done:                                               # still waiting after the hedge delay: ask the next one too
                    slow.extend(p.name for p, _ in running.values() if p.name not in slow)
                    start(queue.pop(0))
                    continue
                for task in done:
                    p, t0 = running.pop(task)
                    try:
                        text = task.result()
                    except Exception as e:
                        failed.append(p.name)
                        self._trip(p, "gen")
                        if self.events:
                            await self.events.warn("LLM_PROVIDER_FAILED", tenant_id=tenant_id, provider=p.name, error=(str(e) or type(e).__name__)[:160],
                                                   cooldown_s=self.cooldown)
                        continue
                    self._clear(p, "gen")
                    await self._meter(tenant_id, "llm_call", p.name, purpose, (loop.time() - t0) * 1000)
                    if (failed or slow) and self.events:
                        await self.events.warn("LLM_FALLBACK_USED", tenant_id=tenant_id, provider=p.name, failed=failed,
                                               slow=[n for n in slow if n != p.name])
                    return text, p.name
        finally:
            for task in running:                                           # the losing call is abandoned, never left running
                task.cancel()
        raise LLMUnavailable(f"all providers failed: {failed}")

    async def interpret(self, tenant_id: str, *, system: str, prompt: str) -> InterpretResult:
        """Strict-JSON turn interpretation. A parse failure is NEVER turned into an action.

        If the first answer is not usable JSON (a reasoning model that ran out of tokens, a model that chatted instead of answering in the
        contract), ask once more, preferring a DIFFERENT provider, with a stricter instruction. The fallback below used to go straight to
        the customer as "could you rephrase that?" - which blames the customer for a model fault ("Yes i would" was never unclear).
        """
        text, provider = await self.generate(tenant_id, system=system, prompt=prompt, json_mode=True, max_tokens=INTERPRET_TOKENS, purpose="interpret")
        parsed = parse_interpretation(text)
        if parsed is None:
            if self.events:
                await self.events.warn("LLM_UNPARSEABLE_RESPONSE", tenant_id=tenant_id, provider=provider, raw=text[:300])
            try:
                text2, provider2 = await self.generate(tenant_id, system=system, prompt=prompt + REPAIR_SUFFIX, json_mode=True, max_tokens=INTERPRET_RETRY_TOKENS,
                                                       temperature=0.2, purpose="interpret_retry", exclude=frozenset({provider}))
                parsed = parse_interpretation(text2)
                if parsed is not None:
                    return InterpretResult(parsed, provider2)
                if self.events:
                    await self.events.warn("LLM_UNPARSEABLE_RESPONSE", tenant_id=tenant_id, provider=provider2, raw=text2[:300], retry=True)
            except LLMUnavailable:
                pass
            return InterpretResult(Interpretation(reply="Sorry, I didn't catch that properly. Could you send it once more?"), provider, degraded=True)
        return InterpretResult(parsed, provider)

    async def summarize(self, tenant_id: str, transcript: str) -> str:
        try:
            text, _ = await self.generate(tenant_id, system="You compress conversations. Be factual; keep names, numbers, preferences, decisions.",
                                          prompt=f"Update the running summary (3-6 sentences).\n\n{transcript}\n\nSummary:", max_tokens=300, temperature=0.2, purpose="summary")
            return text
        except LLMUnavailable:
            return ""

    async def embed(self, tenant_id: str, text: str, *, fail_fast: bool = False, kind: str = "query") -> list[float]:
        """`fail_fast=True` (live turns) skips providers whose embedding just failed. Activation leaves it False: seeding must try
        every document rather than abort a whole sync because one call blipped."""
        last: Exception | None = None
        for p in self.providers:
            if fail_fast and self._cooling(p, "embed"):
                if self._last_embed_error.get(p.name):                      # keep the REAL reason visible while the provider is being skipped
                    last = last or RuntimeError(f"{p.name} skipped after failing: {self._last_embed_error[p.name]}")
                else:
                    last = last or RuntimeError(f"{p.name} embedding cooling down")
                continue
            try:
                v = await asyncio.wait_for(p.embed(text, self.dims, kind), self.timeout)
                self._clear(p, "embed")
                self._last_embed_error.pop(p.name, None)
                await self._meter(tenant_id, "embedding", p.name, "embed", 0)
                return v
            except NotImplementedError:
                continue
            except Exception as e:
                last = e
                self._last_embed_error[p.name] = str(e)[:200]
                self._trip(p, "embed")
        hint = ""
        if last is not None and any(k in str(last).lower() for k in ("not_found", "404", "not found", "no longer", "deprecated", "shut down")):
            hint = " — the embedding model may have been retired by Google: set EMBEDDING_MODEL=gemini-embedding-2, redeploy, then re-index"
        raise LLMUnavailable(f"no embedding provider available: {last}{hint}")


def build_default_gateway(settings, usage: Optional[UsageRecorder] = None, events=None) -> LLMGateway:
    available: dict[str, LLMProvider] = {}
    if settings.gemini_api_key:
        available["gemini"] = GeminiProvider(settings.gemini_api_key, settings.gemini_model, settings.embedding_model)
    if settings.groq_api_key:
        available["groq"] = OpenAICompatProvider("groq", "https://api.groq.com/openai/v1", settings.groq_api_key, settings.groq_model,
                                                 reasoning_effort=settings.groq_reasoning_effort.strip())
    wanted = [n.strip().lower() for n in settings.llm_provider_order.split(",") if n.strip()]
    ordered = [available[n] for n in dict.fromkeys(wanted) if n in available]
    ordered += [p for n, p in available.items() if n not in {x.name for x in ordered}]       # never drop a configured provider just because the list forgot it
    return LLMGateway(ordered, timeout=settings.llm_timeout_seconds, embedding_dims=settings.embedding_dims, usage=usage, events=events,
                      provider_cooldown=settings.llm_provider_cooldown_seconds, hedge_after=settings.llm_hedge_after_seconds)
