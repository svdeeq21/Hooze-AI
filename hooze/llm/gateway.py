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
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Protocol

import httpx

from hooze.runtime.models import Interpretation


class LLMUnavailable(Exception):
    """Every provider failed. The pipeline turns this into a human handoff, never a silent drop."""


class Completion(str):
    """A model's answer plus what it cost (audit HZ-017): `usage` = model, input/output/cached/reasoning tokens, as the provider reported
    them. It IS a `str`, so every caller (and every test fake that returns plain text) keeps working; a plain `str` just has no usage."""
    usage: dict

    def __new__(cls, text: str, usage: Optional[dict] = None):
        obj = super().__new__(cls, text)
        obj.usage = {k: v for k, v in (usage or {}).items() if v is not None}
        return obj


def _int(v) -> Optional[int]:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


class LLMProvider(Protocol):
    name: str
    async def generate(self, *, system: str, prompt: str, json_mode: bool, max_tokens: int, temperature: float) -> str: ...
    async def embed(self, text: str, dims: int, kind: str = "query") -> list[float]: ...


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, model: str, embedding_model: str):
        self.api_key, self.model, self.embedding_model, self._client, self._types = api_key, model, embedding_model, None, None
        self._init_lock = asyncio.Lock()

    @staticmethod
    def _load_sdk():
        from google.genai import types
        return types

    def _make_client(self):
        from google import genai
        return genai.Client(api_key=self.api_key)

    async def _ready(self):
        """Importing google.genai and building its client is slow, synchronous work: 10.6 s + 2.6 s measured on a cold start (Dec 2026).
        It used to run ON the event loop at the first Gemini call (the start-up check, or the first hedge), which froze every customer's
        turn for that long; the other provider's 8 s timeout ran out meanwhile, so the customer was handed to staff. Done once, in a thread."""
        if self._client is None or self._types is None:
            async with self._init_lock:
                if self._types is None:
                    self._types = await asyncio.to_thread(self._load_sdk)
                if self._client is None:
                    self._client = await asyncio.to_thread(self._make_client)
        return self._client, self._types

    async def generate(self, *, system, prompt, json_mode, max_tokens, temperature) -> str:
        client, types = await self._ready()
        cfg = types.GenerateContentConfig(system_instruction=system, max_output_tokens=max_tokens, temperature=temperature,
                                          response_mime_type="application/json" if json_mode else None)
        resp = await client.aio.models.generate_content(model=self.model, contents=prompt, config=cfg)
        text = (resp.text or "").strip()
        if not text:
            raise ValueError("gemini returned empty response")
        um = getattr(resp, "usage_metadata", None)
        return Completion(text, {"model": self.model, "input_tokens": _int(getattr(um, "prompt_token_count", None)),
                                 "output_tokens": _int(getattr(um, "candidates_token_count", None)),
                                 "cached_tokens": _int(getattr(um, "cached_content_token_count", None)),
                                 "reasoning_tokens": _int(getattr(um, "thoughts_token_count", None))})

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
        client, types = await self._ready()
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
        r = await client.aio.models.embed_content(model=self.embedding_model, contents=content, config=cfg)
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
        data = r.json()
        choice = data["choices"][0]
        text = (choice["message"]["content"] or "").strip()
        if not text:
            raise ValueError(f"{self.name} returned empty response (finish_reason={choice.get('finish_reason')}). A reasoning model can spend its whole "
                             f"token budget thinking before it answers: set GROQ_REASONING_EFFORT=low (or raise the token limit).")
        u = data.get("usage") or {}
        return Completion(text, {"model": data.get("model") or self.model, "input_tokens": _int(u.get("prompt_tokens")),
                                 "output_tokens": _int(u.get("completion_tokens")),
                                 "cached_tokens": _int((u.get("prompt_tokens_details") or {}).get("cached_tokens")),
                                 "reasoning_tokens": _int((u.get("completion_tokens_details") or {}).get("reasoning_tokens"))})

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


# The rolling summary replaces older messages in every later prompt, so a wrong or stale line misleads every reply after it (audit HZ-037).
SUMMARY_SYSTEM = ("You keep a short, factual record of a customer's chat with a business, for the business's assistant to read later. "
                  "Write only what the messages say. Never guess, infer or add details.")
SUMMARY_PROMPT = """Update the running summary in 3-6 short sentences.
Keep: the customer's name; what they want (type, size, area, budget, dates, quantities); what they were offered or shown; decisions;
bookings, orders and payments and their status; questions still open.
When a newer message changes a fact (a new budget, another area, a cancelled booking), keep ONLY the newer one.
Leave out greetings, thanks and small talk. If the messages say nothing worth keeping, return the existing summary unchanged.

{transcript}

Summary:"""

INTERPRET_TOKENS = 900
EMBED_CACHE_SIZE, EMBED_CACHE_SECONDS = 1000, 3600.0      # customers' searches repeat (redeliveries, "price?", the same follow-up): embed once an hour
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
        self._embed_cache: "OrderedDict[str, tuple[float, list[float]]]" = OrderedDict()
        self.last_check: Optional[dict] = None              # the start-up model check (probe), for the health panel

    def embedding_recipe(self) -> str:
        """Identifies HOW stored vectors were made (provider + model + size). Part of each knowledge document's hash, so switching the
        embedding model re-embeds everything on the next activation instead of leaving vectors that no longer match the questions."""
        return "|".join(f"{p.name}:{p.embedding_model}:{self.dims}" for p in self.providers if getattr(p, "embedding_model", None))

    def status(self) -> list[dict]:
        """For the operator health panel: which providers are configured and whether any is being skipped right now."""
        t = self._now()
        left = lambda p, k: max(0, round(self._cool.get((p.name, k), 0.0) - t))
        checks = {r["provider"]: r for r in ((self.last_check or {}).get("results") or [])}
        return [{"name": p.name, "model": getattr(p, "model", None), "cooling_generate_s": left(p, "gen"), "cooling_embed_s": left(p, "embed"),
                 "startup_check": checks.get(p.name)} for p in self.providers]

    async def probe(self, *, timeout: float = 15.0, at: Optional[str] = None) -> dict:
        """Start-up model check (audit HZ-038): every configured model answers one tiny request, so a retired or misspelled model id or a
        rejected key shows up at boot as a readable message instead of as 404s on real customers' turns. Never raises."""
        def why(e: Exception) -> str:
            t = (str(e) or type(e).__name__)[:200]
            low = t.lower()
            if any(k in low for k in ("404", "not_found", "not found", "does not exist", "decommissioned", "deprecated", "no longer")):
                return t + " — the model id may be retired or misspelled: check GEMINI_MODEL / GROQ_MODEL / EMBEDDING_MODEL (python -m scripts.llm_check --list-models)"
            if any(k in low for k in ("401", "403", "unauthorized", "permission", "api key", "api_key")):
                return t + " — the API key was rejected: check GEMINI_API_KEY / GROQ_API_KEY"
            return t

        async def one(p) -> dict:
            r: dict = {"provider": p.name, "model": getattr(p, "model", None), "ok": True}
            try:
                await asyncio.wait_for(p.generate(system="Reply with the single word OK.", prompt="OK?", json_mode=False, max_tokens=256, temperature=0.0), timeout)
            except ValueError as e:
                if "empty response" not in str(e):                 # an empty answer means the model exists and answered: not a model fault
                    r.update(ok=False, error=why(e))
            except Exception as e:
                r.update(ok=False, error=why(e))
            if getattr(p, "embedding_model", None):
                r["embedding_model"] = p.embedding_model
                try:
                    v = await asyncio.wait_for(p.embed("start-up check", self.dims, "query"), timeout)
                    if len(v) != self.dims:
                        raise ValueError(f"returned {len(v)} numbers, expected EMBEDDING_DIMS={self.dims}")
                    r["embedding_ok"] = True
                except NotImplementedError:
                    r.pop("embedding_model", None)
                except Exception as e:
                    r.update(embedding_ok=False, embedding_error=why(e))
            return r

        results = list(await asyncio.gather(*[one(p) for p in self.providers]))
        self.last_check = {"at": at, "results": results,
                           "ok": bool(results) and all(r["ok"] and r.get("embedding_ok", True) for r in results)}
        return self.last_check

    def _cooling(self, p, kind: str) -> bool:
        return self._cool.get((p.name, kind), 0.0) > self._now()

    def _trip(self, p, kind: str) -> None:
        if self.cooldown > 0:
            self._cool[(p.name, kind)] = self._now() + self.cooldown

    def _clear(self, p, kind: str) -> None:
        self._cool.pop((p.name, kind), None)

    async def _meter(self, tenant_id: str, kind: str, provider: str, purpose: str, ms: float, usage: Optional[dict] = None) -> None:
        """One usage row per call. Since audit HZ-017 it also carries the model and the tokens the provider reported, so a client's AI cost
        can be worked out (it used to be only provider/purpose/latency)."""
        if self._usage:
            try:
                await self._usage(tenant_id, kind, 1.0, {"provider": provider, "purpose": purpose, "latency_ms": round(ms), **(usage or {})})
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

        first: list[str] = []

        def start(p) -> None:
            first.append(p.name)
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
                    await self._meter(tenant_id, "llm_call", p.name, purpose, (loop.time() - t0) * 1000,
                                      getattr(text, "usage", None) or {"model": getattr(p, "model", None)})
                    if (failed or p.name != first[0]) and self.events:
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
            text, _ = await self.generate(tenant_id, system=SUMMARY_SYSTEM, prompt=SUMMARY_PROMPT.format(transcript=transcript),
                                          max_tokens=300, temperature=0.2, purpose="summary")
            return text
        except LLMUnavailable:
            return ""

    async def embed(self, tenant_id: str, text: str, *, fail_fast: bool = False, kind: str = "query") -> list[float]:
        """`fail_fast=True` (live turns) skips providers whose embedding just failed. Activation leaves it False: seeding must try
        every document rather than abort a whole sync because one call blipped. Search (query) vectors are cached for an hour
        (audit HZ-020); document vectors are not (activation already skips unchanged documents by hash)."""
        if kind == "query":
            hit = self._embed_cache.get(text)
            if hit and self._now() - hit[0] < EMBED_CACHE_SECONDS:
                self._embed_cache.move_to_end(text)
                return hit[1]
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
                if kind == "query":
                    self._embed_cache[text] = (self._now(), v)
                    self._embed_cache.move_to_end(text)
                    while len(self._embed_cache) > EMBED_CACHE_SIZE:
                        self._embed_cache.popitem(last=False)
                self._last_embed_error.pop(p.name, None)
                await self._meter(tenant_id, "embedding", p.name, "embed", 0, {"model": getattr(p, "embedding_model", None)} if getattr(p, "embedding_model", None) else None)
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
