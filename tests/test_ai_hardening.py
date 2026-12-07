"""AI and data hardening from the audit:
* HZ-017 every AI call records the model and the tokens the provider reported; the usage endpoint totals them per model;
* HZ-018 menus, option groups and the follow-up sweep are read page by page (Supabase stops a response at 1,000 rows);
* HZ-019 each intent is defined with examples, and the label mix can be checked;
* HZ-020 a search vector is reused for an hour (a keyword fallback for outages is in test_capabilities);
* HZ-037 the summary keeps only the latest facts and invents nothing; a customer's memory resets if the number now serves another business;
* HZ-038 each configured model is checked at start-up; a retired model or a rejected key raises a readable alert."""
import json
from datetime import timedelta
from types import SimpleNamespace

import httpx

from hooze.alerts import AlertManager, Sink
from hooze.api.app import check_models
from hooze.config_engine.activation import _seed_catalog
from hooze.kernel.db import TenantDB
from hooze.llm.gateway import Completion, GeminiProvider, LLMGateway, OpenAICompatProvider
from tests import fakes
from tests.conftest import realestate_config
from tests.fakes import Clock, FakeDB
from tests.test_api import PLATFORM, client, container

P = {"x-api-key": PLATFORM}


def recorder():
    rows = []
    async def usage(tid, kind, qty, meta): rows.append({"tenant_id": tid, "kind": kind, "quantity": qty, "metadata": meta})
    return rows, usage


# ── HZ-017 ─────────────────────────────────────────────────────────────
async def test_every_ai_call_records_its_model_and_tokens():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"model": "openai/gpt-oss-120b", "choices": [{"message": {"content": "Hello!"}}],
                                         "usage": {"prompt_tokens": 1200, "completion_tokens": 85, "prompt_tokens_details": {"cached_tokens": 1024},
                                                   "completion_tokens_details": {"reasoning_tokens": 40}}})
    groq = OpenAICompatProvider("groq", "https://x/v1", "k", "openai/gpt-oss-120b", http_factory=lambda timeout=30.0: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    rows, usage = recorder()
    gw = LLMGateway([groq], usage=usage)
    text, provider = await gw.generate("t1", system="s", prompt="p")
    assert text == "Hello!" and isinstance(text, str) and provider == "groq"
    md = rows[0]["metadata"]
    assert rows[0]["kind"] == "llm_call" and md["model"] == "openai/gpt-oss-120b" and md["purpose"] == "reply"
    assert (md["input_tokens"], md["output_tokens"], md["cached_tokens"], md["reasoning_tokens"]) == (1200, 85, 1024, 40)


async def test_gemini_token_counts_are_read_from_its_usage_metadata(monkeypatch):
    class Models:
        async def generate_content(self, *, model, contents, config):
            return SimpleNamespace(text=" Hi ", usage_metadata=SimpleNamespace(prompt_token_count=900, candidates_token_count=30,
                                                                              cached_content_token_count=None, thoughts_token_count=12))
    g = GeminiProvider("k", "gemini-2.5-flash", "gemini-embedding-001")
    g._client = SimpleNamespace(aio=SimpleNamespace(models=Models()))
    out = await g.generate(system="s", prompt="p", json_mode=False, max_tokens=50, temperature=0.1)
    assert out == "Hi" and out.usage == {"model": "gemini-2.5-flash", "input_tokens": 900, "output_tokens": 30, "reasoning_tokens": 12}


async def test_the_gemini_library_loads_off_the_event_loop_so_no_other_chat_freezes():
    # measured Dec 2026: importing google.genai + building the client took ~13 s on a cold start, ON the event loop, so every other
    # customer's turn stood still and the other provider's timeout ran out. Now it happens in a thread while the loop keeps running.
    import asyncio, time
    class Models:
        async def generate_content(self, *, model, contents, config):
            return SimpleNamespace(text="ok", usage_metadata=None)
    g = GeminiProvider("k", "gemini-x", "embed-x")
    g._load_sdk = lambda: (time.sleep(0.4), SimpleNamespace(GenerateContentConfig=lambda **k: k))[1]
    g._make_client = lambda: (time.sleep(0.2), SimpleNamespace(aio=SimpleNamespace(models=Models())))[1]
    ticks = [0]
    async def other_chats():
        while True:
            ticks[0] += 1
            await asyncio.sleep(0.02)
    t = asyncio.create_task(other_chats())
    outs = await asyncio.gather(*(g.generate(system="s", prompt="p", json_mode=False, max_tokens=5, temperature=0) for _ in range(3)))
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    assert outs == ["ok"] * 3 and ticks[0] >= 15                     # the loop ran the whole time (0.6 s / 0.02 s); a frozen loop gives ~1


async def test_a_provider_that_reports_nothing_still_records_the_model_and_plain_text_still_works():
    class Plain:
        name, model = "fake", "fake-1"
        async def generate(self, **_): return "ok"                      # plain str, no usage (every older test fake)
        async def embed(self, *a, **k): raise NotImplementedError
    rows, usage = recorder()
    await LLMGateway([Plain()], usage=usage).generate("t1", system="s", prompt="p")
    assert rows[0]["metadata"]["model"] == "fake-1" and "input_tokens" not in rows[0]["metadata"]
    assert Completion("x", {"input_tokens": None, "model": "m"}).usage == {"model": "m"}


async def test_the_usage_endpoint_totals_tokens_per_model(re_world):
    w = re_world
    for md in ({"provider": "groq", "model": "gpt-oss", "input_tokens": 1000, "output_tokens": 50, "cached_tokens": 800},
               {"provider": "groq", "model": "gpt-oss", "input_tokens": 500, "output_tokens": 20},
               {"provider": "gemini", "model": "gemini-2.5-flash", "input_tokens": 300, "output_tokens": 10, "reasoning_tokens": 7},
               {"provider": "groq", "purpose": "reply"}):                                  # recorded before token tracking
        await w.tdb.table("usage_events").insert({"kind": "llm_call", "quantity": 1, "metadata": md}).execute()
    async with client(container(w)) as http:
        r = (await http.get(f"/v1/tenants/{w.tid}/usage", headers=P)).json()
    t = r["llm_tokens"]
    assert (t["input"], t["output"], t["cached"], t["reasoning"]) == (1800, 80, 800, 7) and r["metered"]["llm_call"] == 4
    assert t["by_model"]["groq:gpt-oss"] == {"calls": 2, "input": 1500, "output": 70, "cached": 800, "reasoning": 0}
    assert t["by_model"]["groq:unknown"]["calls"] == 1 and t["by_model"]["gemini:gemini-2.5-flash"]["reasoning"] == 7


# ── HZ-018 ─────────────────────────────────────────────────────────────
def big_menu(n):
    return [{"name": f"Item {i:04d}", "description": "", "price_minor": 1000 + i, "category": "Food", "media": [], "delivery_url": None,
             "groups": [{"name": "Size", "selection": "single", "required": False, "max_selections": 1, "options": [{"name": f"Large {i}", "price_minor": 500}]}]}
            for i in range(n)]


async def test_a_menu_past_1000_items_is_never_duplicated_on_reactivation_and_is_seen_whole(food_world):
    w = food_world
    w.db.max_rows = 1000                                                       # behave like Supabase
    menu = big_menu(1050)
    first = await _seed_catalog(w.tdb, menu)
    again = await _seed_catalog(w.tdb, menu)
    assert first["products_created"] == 1050
    assert again["products_created"] == 0 and again["products_removed"] == 0 and again["options_added"] == 0
    assert len(w.db.rows("products")) == 1050 and len(w.db.rows("modifier_groups")) == 1050 and len(w.db.rows("modifiers")) == 1050
    ordering = w.cap("ordering", await w.configs.load_active(w.tid))
    seen = await ordering._load_catalog(True)
    assert len(seen) == 1050 and all(p["groups"] and p["groups"][0]["modifiers"] for p in seen)     # every item still has its options
    async with client(container(w)) as http:
        listed = (await http.get(f"/v1/tenants/{w.tid}/products", headers=P)).json()["products"]
    assert len(listed) == 1050 and all(p["groups"][0]["modifiers"] for p in listed)


async def test_the_follow_up_sweep_reads_every_idle_chat_in_batches(re_world, monkeypatch):
    w = re_world
    w.db.max_rows = 1000
    ch = w.db.rows("channels")[0]["id"]
    old = (w.clock() - timedelta(hours=30)).isoformat()
    for i in range(1050):
        ct = (await w.tdb.table("contacts").insert({"phone": f"23480{i:08d}", "display_name": f"Lead {i}", "attributes": {}}).execute()).data[0]
        await w.tdb.table("conversations").insert({"contact_id": ct["id"], "channel_id": ch, "state": "DISCOVERY", "status": "active",
                                                    "last_inbound_at": old, "summary": "", "summary_upto": 0}).execute()
    recent = (await w.tdb.table("contacts").insert({"phone": "2348099999999", "display_name": "Fresh", "attributes": {}}).execute()).data[0]
    await w.tdb.table("conversations").insert({"contact_id": recent["id"], "channel_id": ch, "state": "DISCOVERY", "status": "active",
                                                "last_inbound_at": w.clock().isoformat(), "summary": "", "summary_upto": 0}).execute()
    reads = {"contacts": 0}
    orig = fakes.FakeQuery.execute
    async def counting(self):
        if self.t == "contacts" and self._op == "select":
            reads["contacts"] += 1
        return await orig(self)
    monkeypatch.setattr(fakes.FakeQuery, "execute", counting)
    r = await w.cap("nudges", await w.configs.load_active(w.tid)).tick()
    assert r["evaluated"] == 1050 and r["dry_run"] == 1050                 # all of them, not the first 1,000; the fresh chat is not due
    assert reads["contacts"] <= 6                                             # 200 at a time, not one query per chat


# ── HZ-019 ─────────────────────────────────────────────────────────────
async def test_intents_are_defined_with_examples_and_their_mix_can_be_checked(re_world):
    w = re_world
    w.llm.say("Hello!")
    await w.send("Is the Jabi flat still available?")
    system = w.llm.calls[-1]["system"]
    assert '- booking: wants to visit, view, book or schedule' in system and '- not_interested: declines or ends it' in system
    assert '- order:' not in system                                           # only this business's intents
    for label, n in (("question", 30), ("booking", 2)):
        for _ in range(n):
            await w.pdb.table("events").insert({"tenant_id": w.tid, "event": "TURN_COMPLETED", "severity": "INFO", "metadata": {"intent": label}}).execute()
    await w.pdb.table("events").insert({"tenant_id": "someone-else", "event": "TURN_COMPLETED", "severity": "INFO", "metadata": {"intent": "booking"}}).execute()
    async with client(container(w)) as http:
        mix = (await http.get(f"/v1/tenants/{w.tid}/intents?days=7", headers=P)).json()
    assert mix["intents"]["question"] == 30 and mix["intents"]["booking"] == 2 and mix["collapsed"] is True
    assert list(mix["intents"])[0] == "question" and mix["share"]["booking"] == round(2 / mix["turns"], 3)


# ── HZ-020 ─────────────────────────────────────────────────────────────
async def test_a_search_vector_is_reused_for_an_hour_but_documents_and_failures_are_not_cached():
    calls = []
    class Emb:
        name, model, embedding_model = "gemini", "g", "gemini-embedding-001"
        fail = False
        async def generate(self, **_): return "x"
        async def embed(self, text, dims, kind="query"):
            calls.append((text, kind))
            if self.fail: raise RuntimeError("quota")
            return [1.0] + [0.0] * (dims - 1)
    t = {"now": 0.0}
    p = Emb()
    gw = LLMGateway([p], embedding_dims=4, now=lambda: t["now"], provider_cooldown=0)
    await gw.embed("t1", "3 bed in Lekki"); await gw.embed("t1", "3 bed in Lekki")
    assert len(calls) == 1
    await gw.embed("t1", "Listing A", kind="document"); await gw.embed("t1", "Listing A", kind="document")
    assert len(calls) == 3                                                    # documents always embedded
    t["now"] += 3601
    await gw.embed("t1", "3 bed in Lekki")
    assert len(calls) == 4                                                    # an hour later: fresh
    p.fail = True
    for _ in range(2):
        try:
            await gw.embed("t1", "something new")
        except Exception:
            pass
    assert len(calls) == 6                                                    # a failure is never remembered as an answer


# ── HZ-037 ─────────────────────────────────────────────────────────────
async def test_the_summary_keeps_only_the_newest_facts_and_never_invents():
    seen = {}
    class Rec:
        name, model = "fake", "f"
        async def generate(self, *, system, prompt, **_):
            seen.update(system=system, prompt=prompt); return "Ada wants a 3-bed in Lekki; budget now ₦8m."
        async def embed(self, *a, **k): raise NotImplementedError
    out = await LLMGateway([Rec()]).summarize("t1", "Customer: budget 5m\nCustomer: sorry, 8m")
    assert out.startswith("Ada wants")
    assert "keep ONLY the newer one" in seen["prompt"] and "Never guess" in seen["system"] and "budget 5m" in seen["prompt"]


async def test_a_number_re_set_up_for_another_business_forgets_what_the_customer_told_the_old_one(re_world):
    w = re_world
    w.llm.say("Hello!")
    await w.send("I need a 3 bed in Lekki")
    contact = w.db.rows("contacts")[0]
    assert contact["attributes"]["business"] == "Praise Dynasty Properties"
    contact["attributes"]["slots"] = {"location": "Lekki", "budget": 5000000}
    w.db.rows("conversations")[0]["summary"] = "Ada wants a 3-bed in Lekki, budget 5m."
    # a rename is the same business: nothing is forgotten
    w.db.rows("tenant_configs")[0]["compiled"]["persona"]["business_name"] = "Praise Dynasty Properties Ltd"
    w.configs.invalidate(w.tid)
    w.llm.say("Sure.")
    await w.send("any update?")
    assert w.db.rows("conversations")[0]["summary"] and w.db.rows("contacts")[0]["attributes"]["slots"]["location"] == "Lekki"
    # a different business: the old summary and details are gone, and it is logged
    w.db.rows("tenant_configs")[0]["compiled"]["persona"]["business_name"] = "Bright Smile Dental"
    w.configs.invalidate(w.tid)
    w.llm.say("Welcome to Bright Smile Dental.")
    await w.send("hello, do you do braces?")
    c2 = w.db.rows("contacts")[0]
    assert w.db.rows("conversations")[0]["summary"] == "" and "slots" not in c2["attributes"] and c2["attributes"]["business"] == "Bright Smile Dental"
    assert "Lekki" not in w.llm.calls[-1]["prompt"].split("LATEST MESSAGE")[0].split("RECENT MESSAGES")[0]
    assert w.sink.find("CUSTOMER_MEMORY_RESET")[0]["metadata"]["previous_business"] == "Praise Dynasty Properties Ltd"


# ── HZ-038 ─────────────────────────────────────────────────────────────
class Probe:
    def __init__(self, name, model, gen_error=None, embedding_model=None, dims=4, emb_error=None):
        self.name, self.model, self.gen_error, self.dims, self.emb_error = name, model, gen_error, dims, emb_error
        if embedding_model:
            self.embedding_model = embedding_model
    async def generate(self, **_):
        if self.gen_error: raise self.gen_error
        return "OK"
    async def embed(self, text, dims, kind="query"):
        if not getattr(self, "embedding_model", None): raise NotImplementedError
        if self.emb_error: raise self.emb_error
        return [0.5] * self.dims


async def test_a_retired_model_or_rejected_key_is_reported_at_start_up_in_plain_words(re_world):
    w = re_world
    gw = LLMGateway([Probe("groq", "openai/gpt-oss-120b"),
                     Probe("gemini", "gemini-1.5-pro", gen_error=RuntimeError("404 NOT_FOUND: models/gemini-1.5-pro is not found"),
                           embedding_model="gemini-embedding-001", dims=3)], embedding_dims=4)
    sent = []
    class Rec(Sink):
        async def send(self, title, body): sent.append((title, body))
    alerts = AlertManager([Rec()], w.clock, inline=True)
    alerts.bus = w.events
    w.events.sinks.append(alerts)
    c = container(w); c.llm = gw
    res = await check_models(c)
    assert res["ok"] is False
    groq, gem = res["results"]
    assert groq["ok"] and not gem["ok"] and "retired or misspelled" in gem["error"] and "expected EMBEDDING_DIMS=4" in gem["embedding_error"]
    failed = w.sink.find("LLM_MODEL_CHECK_FAILED")
    assert {f["metadata"].get("kind") for f in failed} == {None, "embedding"}
    assert sent and "failed its start-up check" in sent[0][0] and "gemini-1.5-pro" in sent[0][1]
    assert next(s for s in gw.status() if s["name"] == "gemini")["startup_check"]["ok"] is False


async def test_healthy_models_pass_quietly_and_an_empty_answer_is_not_a_model_fault(re_world):
    w = re_world
    gw = LLMGateway([Probe("groq", "gpt-oss", gen_error=ValueError("groq returned empty response (finish_reason=length)")),
                     Probe("gemini", "gemini-2.5-flash", embedding_model="gemini-embedding-001")], embedding_dims=4)
    c = container(w); c.llm = gw
    res = await check_models(c)
    assert res["ok"] is True and not w.sink.find("LLM_MODEL_CHECK_FAILED") and w.sink.find("LLM_MODEL_CHECK_OK")
    key = await LLMGateway([Probe("groq", "x", gen_error=RuntimeError("401 Unauthorized: invalid api key"))]).probe()
    assert "API key was rejected" in key["results"][0]["error"]
