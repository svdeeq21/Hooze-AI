"""The inbound turn pipeline — ONE implementation for every tenant and vertical.

Replaces pd `message_pipeline.py` (3,800 lines, a 1,740-line `_process_inner`) and
savoury `message_pipeline.py` (500 lines). Both had the same skeleton:

  idempotency -> per-contact lock -> route staff vs customer -> deterministic gates
  -> LLM interpretation -> validated actions -> reply (with authoritative overrides)
  -> record -> follow-up bookkeeping

Everything vertical (property scoring, budget buckets, Abuja neighbourhoods, modifier
groups, delivery-fee rules) is NOT here; it lives in capabilities/config.
Ordering of concerns is deliberate:
  1. DB-level dedupe claim   2. paused/handoff short-circuit   3. deterministic gates
  4. LLM interpret           5. execute actions               6. guards
  7. send                    8. playbook advance + hooks
"""
from __future__ import annotations
import asyncio, re, time, uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from hooze.capabilities.availability import resolve_open, to_local
from hooze.channels.base import InboundMessage, PermanentSendError
from hooze.kernel.db import first
from hooze.kernel.locks import distributed_lock
from hooze.llm.gateway import LLMUnavailable
from hooze.packs import get_pack
from hooze.runtime import guards
from hooze.runtime.actions import ToolRegistry, execute
from hooze.runtime.config import RuntimeConfig
from hooze.runtime.drafts import DraftSink
from hooze.runtime.messenger import Messenger
from hooze.runtime.playbook import TurnFacts
from hooze.runtime.prompt import build_system_prompt, build_user_prompt
from hooze.runtime.store import ConversationStore
from hooze.runtime.turn import Turn
from hooze.runtime.tenant_runtime import build_tenant_runtime

DEFAULT_MEDIA_REPLIES: dict[str, Optional[str]] = {
    "image": "Thanks for sharing that! I can't view images here — could you describe what you need in text?",
    "video": "Thanks! I can't play videos here — could you describe what you need in text?",
    "document": "Thanks! I can't open files here — could you summarise what you need in text?",
    "audio": "I caught your voice note but couldn't make it out — could you type that for me?",
    "location": "Got the location, thank you! Tell me what you're looking for and I'll take it from there.",
    "contact": "Thanks for sharing that contact! Is there something I can help you with?",
    "sticker": None, "reaction": None,
    "other": "Sorry, I didn't quite catch that — could you type it out?",
}


@dataclass
class TurnOutcome:
    status: str
    reply: Optional[str] = None
    actions: list = field(default_factory=list)
    detail: str = ""


def normalize_phone(raw: str) -> str:
    return "".join(ch for ch in (raw or "") if ch.isdigit())


class ConfigLoader:
    """Loads the ACTIVE compiled RuntimeConfig for a tenant (small TTL cache)."""
    def __init__(self, platform_db, ttl: float = 30.0):
        self.pdb, self.ttl, self._cache = platform_db, ttl, {}

    def invalidate(self, tenant_id: str) -> None:
        self._cache.pop(tenant_id, None)

    async def load_active(self, tenant_id: str) -> Optional[RuntimeConfig]:
        hit = self._cache.get(tenant_id)
        if hit and time.monotonic() - hit[0] < self.ttl:
            return hit[1]
        rows = (await self.pdb.table("tenant_configs").select("*").eq("tenant_id", tenant_id).eq("status", "active").order("version", desc=True).limit(1).execute()).data or []
        cfg = with_offerings_inventory(with_current_playbook(RuntimeConfig(**rows[0]["compiled"]), rows[0].get("config")), rows[0].get("config")) if rows else None
        self._cache[tenant_id] = (time.monotonic(), cfg)
        return cfg


def with_current_playbook(cfg: RuntimeConfig, business_config: Optional[dict]) -> RuntimeConfig:
    """The conversation playbook and intent list are PRODUCT LOGIC, not client data: no client edits them, the compiler copies them from the
    pack. Copied once at activation, a fix to them (e.g. letting returning customers back in, HZ-013) would reach a client only after someone
    re-activated its configuration. So the running copy always comes from the code's pack; the stored one stays as the activation record."""
    goal = ((business_config or {}).get("sales_process") or {}).get("goal")
    try:
        pack = get_pack(goal) if goal else None
    except KeyError:
        pack = None
    return cfg.model_copy(update={"playbook": pack.playbook, "intents": pack.intents}) if pack and cfg.playbook is not None else cfg


def with_offerings_inventory(cfg: RuntimeConfig, business_config: Optional[dict]) -> RuntimeConfig:
    """Properties typed into the configuration are searched like live listings (config_engine/offerings_inventory.py). A configuration
    activated before that existed would only get it at its next activation; like the playbook, the running copy is derived from the stored
    business configuration instead, so every property client has it now. Clients already on live listings, and non-property clients, are
    returned unchanged. Any problem reading the stored configuration keeps the compiled one (never a broken turn)."""
    caps = cfg.capabilities or {}
    if "listings" in caps or "knowledge" not in caps or not business_config:
        return cfg
    try:
        from hooze.config_engine.offerings_inventory import offerings_listings_caps
        from hooze.config_engine.schema import BusinessConfig
        listings = offerings_listings_caps(BusinessConfig.model_validate(business_config), cfg.currency)
    except Exception:
        return cfg
    if not listings:
        return cfg
    knowledge = {**caps["knowledge"], "skip_kinds": ["offering"]}
    return cfg.model_copy(update={"capabilities": {"listings": listings, **{k: (knowledge if k == "knowledge" else v) for k, v in caps.items()}}})


TENANT_TTL = 10.0          # seconds a tenant row is cached by the pipeline


class Pipeline:
    def __init__(self, *, platform_db, llm, events, adapters, configs: ConfigLoader, settings,
                 clock: Optional[Callable[[], datetime]] = None, sleep=asyncio.sleep, transcriber=None,
                 extras_for: Optional[Callable[[str], dict]] = None, raise_errors: bool = False):
        self.pdb, self.llm, self.events, self.adapters, self.configs, self.settings = platform_db, llm, events, adapters, configs, settings
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleep, self.transcriber, self.extras_for, self.raise_errors = sleep, transcriber, extras_for or (lambda tid: {}), raise_errors
        self._tenants: dict = {}

    # ── public entry point ────────────────────────────────────────
    async def handle_inbound(self, channel: dict, inbound: InboundMessage, *, replay: bool = False, attempt: Optional[int] = None,
                             event: Optional[dict] = None) -> TurnOutcome:
        """`replay=True`: this message came back from the durable queue after an interrupted attempt (see runtime/inbox.py).
        `event`: its queue row, when it came through the queue (lets rapid-fire messages from one customer be answered together)."""
        trace = uuid.uuid4().hex[:12]
        tenant_id = channel["tenant_id"]
        try:
            return await self._handle(channel, inbound, trace, replay, attempt, event)
        except PermanentSendError as e:
            # Not retryable (see PermanentSendError): record it and finish, instead of re-running the turn and its AI call five times.
            await self.events.error("SEND_REFUSED", tenant_id=tenant_id, trace_id=trace, error=str(e)[:300])
            return TurnOutcome("send_failed", detail=str(e)[:200])
        except Exception as e:
            await self.events.error("TURN_CRASHED", tenant_id=tenant_id, trace_id=trace, error=str(e)[:300])
            if self.raise_errors:
                raise
            return TurnOutcome("error", detail=str(e)[:200])

    async def _tenant(self, tenant_id: str) -> Optional[dict]:
        """The tenant row, cached for a few seconds: it was read on EVERY message. A suspension still takes effect within TENANT_TTL
        (and immediately when made through the API, which calls forget_tenant)."""
        hit = self._tenants.get(tenant_id)
        if hit and time.monotonic() - hit[0] < TENANT_TTL:
            return hit[1]
        row = first(await self.pdb.table("tenants").select("*").eq("id", tenant_id).limit(1).execute())
        self._tenants[tenant_id] = (time.monotonic(), row)
        return row

    def forget_tenant(self, tenant_id: str) -> None:
        self._tenants.pop(tenant_id, None)

    async def _newer_from_same_customer(self, channel: dict, phone: str, event: Optional[dict]) -> bool:
        """Is another message from this customer already waiting behind this one? Then this one is answered together with it."""
        if not event or not event.get("received_at") or not getattr(self.settings, "merge_quick_messages", True):
            return False
        try:
            rows = (await self.pdb.table("inbound_events").select("id").eq("channel_id", channel["id"]).eq("contact_phone", phone)
                    .gt("received_at", event["received_at"]).in_("status", ["pending", "processing"]).neq("id", event["id"]).limit(1).execute()).data
            return bool(rows)
        except Exception:
            return False             # migration 0010 not applied, or a blip: answer this message on its own (the old behaviour)

    async def _handle(self, channel: dict, inbound: InboundMessage, trace: str, replay: bool = False, attempt: Optional[int] = None,
                      event: Optional[dict] = None) -> TurnOutcome:
        tenant_id = channel["tenant_id"]
        if inbound.from_me or inbound.is_group or not inbound.phone:
            return TurnOutcome("ignored", detail="own_group_or_no_phone")
        tenant = await self._tenant(tenant_id)
        if not tenant or tenant.get("status") != "active":
            return TurnOutcome("ignored", detail="tenant_inactive")
        cfg = await self.configs.load_active(tenant_id)
        if cfg is None:
            await self.events.warn("NO_ACTIVE_CONFIG", tenant_id=tenant_id, trace_id=trace)
            return TurnOutcome("ignored", detail="no_active_config")

        db = self.pdb.for_tenant(tenant_id)
        store = ConversationStore(db, self.clock)
        adapter = self.adapters.for_channel(channel)
        ctx, caps = build_tenant_runtime(pdb=self.pdb, adapters=self.adapters, events=self.events, llm=self.llm, cfg=cfg,
                                         tenant_id=tenant_id, clock=self.clock, extras=self.extras_for(tenant_id))
        phone = normalize_phone(inbound.phone)

        async with distributed_lock(f"{tenant_id}:{phone}"):
            if phone in {normalize_phone(n) for n in cfg.staff_numbers}:
                return await self._staff(adapter, tenant_id, caps, inbound, phone, trace)
            return await self._customer(tenant, channel, adapter, db, store, cfg, caps, ctx, inbound, phone, trace, replay, attempt, event)

    # ── staff (owner/manager) route: deterministic, never the LLM ──
    async def _staff(self, adapter, tenant_id, caps, inbound, phone, trace) -> TurnOutcome:
        text = (inbound.text or "").strip()
        commands = [c for cap in caps.values() for c in cap.staff_commands()]
        for c in commands:
            for pat in c.patterns:
                m = re.match(pat, text, re.I)
                if m:
                    reply = await c.handler(m, phone)
                    await adapter.send_text(phone, reply, typing_delay=0.0)
                    await self.events.info("STAFF_COMMAND", tenant_id=tenant_id, trace_id=trace, command=c.name, actor=phone[:6] + "****")
                    return TurnOutcome("staff", reply=reply, detail=c.name)
        help_text = "I didn't recognise that. Commands: " + "; ".join(c.name for c in commands) if commands else "No staff commands are enabled."
        await adapter.send_text(phone, help_text, typing_delay=0.0)
        return TurnOutcome("staff", reply=help_text, detail="unknown")

    # ── customer route ────────────────────────────────────────────
    async def _customer(self, tenant, channel, adapter, db, store: ConversationStore, cfg: RuntimeConfig, caps, ctx, inbound, phone, trace, replay: bool = False,
                        attempt: Optional[int] = None, event: Optional[dict] = None) -> TurnOutcome:
        tid = tenant["id"]
        t0 = time.perf_counter()
        contact, is_new = await store.get_or_create_contact(phone, guards.clean_name(inbound.push_name))
        initial = cfg.playbook.initial if cfg.playbook else "active"
        conv = await store.get_or_create_conversation(contact["id"], channel["id"], initial)
        if cfg.playbook and conv.get("state") and not cfg.playbook.has_state(conv["state"]):
            # A state this business's playbook doesn't have: the client was re-set-up as a different kind of business (a food shop's
            # CHECKOUT left in a property chat). Start the chat afresh, and drop the old summary, which is about the other business (HZ-013/037).
            await store.set_conversation(conv["id"], state=initial, summary="")
            await self.events.warn("STATE_NORMALISED", tenant_id=tid, trace_id=trace, ref_type="conversation", ref_id=conv["id"], from_state=conv["state"], to_state=initial)
            conv.update(state=initial, summary="")
        await self._check_business(tid, trace, store, contact, conv, cfg)

        text = (inbound.text or "").strip()
        content_type = inbound.kind if inbound.kind != "text" else "text"
        # voice notes -> transcript, then flows through the exact same pipeline as typed text
        if inbound.kind == "audio" and self.transcriber:
            audio = await adapter.download_media(inbound.raw)
            transcript = await self.transcriber(audio) if audio else None
            if transcript:
                text, content_type = transcript.strip(), "text"
        # WhatsApp allows ~65,000 characters per message. Every character is paid for again on every later turn (it sits in the history), so
        # one pasted essay — or someone deliberately flooding the bot — multiplies the AI bill. Real customer messages are far below this.
        max_chars = int(getattr(self.settings, "max_inbound_chars", 0) or 0)
        if max_chars and len(text) > max_chars:
            await self.events.warn("INBOUND_TRUNCATED", tenant_id=tid, trace_id=trace, chars=len(text), kept=max_chars)
            text = text[:max_chars].rstrip() + " …"

        if not await store.claim_inbound(conv, contact["id"], channel["id"], inbound.provider_message_id, text or f"[{inbound.kind}]", content_type):
            # A genuine provider redelivery is ignored. BUT a message replayed from the queue after a crash is ALSO "already stored" while
            # the customer may still be waiting: carry on only if nothing has been sent in answer to it yet (never double-reply).
            if replay and inbound.provider_message_id and not await store.has_reply_after_inbound(conv["id"], inbound.provider_message_id):
                await self.events.info("INBOUND_REPLAYED", tenant_id=tid, trace_id=trace)
            else:
                await self.events.info("DUPLICATE_MESSAGE_IGNORED", tenant_id=tid, trace_id=trace)
                return TurnOutcome("duplicate")

        drafts = DraftSink(db, conv["id"], contact["id"], self.events, tid, trace) if cfg.mode == "assist" else None
        out = Messenger(adapter=adapter, store=store, to=phone, conversation_id=conv["id"], tenant_id=tid, events=self.events, trace_id=trace,
                        delay_range=(self.settings.typing_delay_min, self.settings.typing_delay_max), sleep=self.sleep, drafts=drafts)
        turn = Turn(tenant=tenant, channel=channel, contact=contact, conversation=conv, inbound=inbound, text=text, config=cfg, db=db, store=store,
                    out=out, events=self.events, llm=self.llm, now=self.clock(), trace_id=trace, is_new_contact=is_new,
                    state=conv.get("state") or initial, capabilities=caps)

        for cap in caps.values():                       # reset follow-up timers etc. BEFORE any AI work
            await cap.on_inbound(turn)

        if (contact.get("ai_paused") or conv.get("status") == "handoff") and "handoff" in caps and await caps["handoff"].maybe_hand_back(turn):
            pass                                        # the team went quiet long ago: the assistant answers this customer again (HZ-013)
        elif contact.get("ai_paused") or conv.get("status") == "handoff":
            # A human owns this conversation; the message is stored. But a customer who keeps writing after "I'm bringing in the team" and
            # hears nothing thinks the business went silent (real demo). So: ONE short acknowledgement, only while no person has replied yet.
            if "leads" in caps:
                await caps["leads"].on_customer_waiting(turn)          # the team sees in the portal that this customer wrote again
            if conv.get("status") == "handoff" and text:
                last = await store.last_outbound(conv["id"])
                if last and last.get("sender_type") == "bot" and (last.get("meta") or {}).get("kind") != "handoff_ack":
                    who = caps["handoff"]._who() if "handoff" in caps else "the team"
                    await out.text(f"Thanks, I've passed that on. {who[:1].upper() + who[1:]} will reply here shortly 🙏", meta={"kind": "handoff_ack"}, typing=False)
            return TurnOutcome("paused")

        # After-hours mode: while the business is OPEN the team answers on their own phone as usual; the assistant only covers
        # the hours they are closed. The message is stored either way, so the chat history stays complete.
        if cfg.mode == "after_hours" and cfg.hours and resolve_open(None, cfg.hours, to_local(self.clock(), cfg.timezone))[0]:
            await self.events.info("AFTER_HOURS_TEAM_TIME", tenant_id=tid, trace_id=trace)
            return TurnOutcome("team_hours", detail="after_hours_mode")

        if not text:                                     # media with no words we can use (a captioned photo DOES carry words: it flows on to the LLM as text)
            replies = {**DEFAULT_MEDIA_REPLIES, **cfg.media_replies}
            canned = replies.get(inbound.kind, replies["other"])
            if canned:
                await out.text(canned, typing=False)
            return TurnOutcome("media", reply=canned)

        if guards.looks_like_auto_reply(text):
            await self.events.info("AUTO_REPLY_IGNORED", tenant_id=tid, trace_id=trace)
            return TurnOutcome("ignored", detail="auto_reply")

        greeted = False
        if is_new and cfg.first_contact_message:
            pure = guards.is_pure_greeting(text)
            welcome = cfg.first_contact_message if pure else guards.welcome_for_a_request(cfg.first_contact_message)
            if welcome:                                    # a first message that already asks for something isn't asked it again
                await out.text(welcome, typing=False)
                greeted = True
            if pure:
                # "Hello Good evening" -> the welcome IS the answer. Asking the AI as well produced a second greeting that repeated the
                # welcome's question in other words (real demo transcript). Also saves a model call.
                return TurnOutcome("greeted", reply=cfg.first_contact_message)

        # Rapid-fire messages ("Hi" / "I want a house" / "in Lekki" / "about 150m"): they used to get one AI reply EACH (measured: 5 messages,
        # 5 replies, 5 AI calls). This message is already saved; if the customer's next one is already waiting, let that turn answer them all.
        if await self._newer_from_same_customer(channel, phone, event):
            await self.events.info("INBOUND_MERGED", tenant_id=tid, trace_id=trace)
            return TurnOutcome("merged", detail="answered together with the customer's next message")

        if await store.count_recent_bot(conv["id"]) >= cfg.max_bot_replies_per_minute:
            await self.events.warn("RATE_LIMITED", tenant_id=tid, trace_id=trace)
            return TurnOutcome("gated", detail="rate_limited")
        # A daily ceiling per chat. No genuine customer needs hundreds of AI replies in one day; a script or a prank does, and each one costs
        # money. Past the ceiling the chat goes to a person instead of the AI answering forever. If that person RESUMES the assistant they
        # have vouched for this customer, so the ceiling is not applied to this chat again (handoff_reason keeps the record of it).
        if (cfg.max_bot_replies_per_day and conv.get("handoff_reason") != "DAILY_REPLY_CAP_REACHED"
                and await store.count_recent_bot(conv["id"], seconds=86_400) >= cfg.max_bot_replies_per_day):
            await self.events.warn("DAILY_REPLY_CAP_REACHED", tenant_id=tid, trace_id=trace, cap=cfg.max_bot_replies_per_day)
            await caps["handoff"].escalate(turn, "DAILY_REPLY_CAP_REACHED")
            await out.text("Thanks for your patience — a member of the team will pick this conversation up from here.", typing=False)
            return TurnOutcome("handoff", detail="daily_cap")

        hist = await store.recent_messages(conv["id"], cfg.history_window)
        # the latest message is passed separately in the prompt. A system note saved after it (the assistant taking the chat back after
        # the team's silence) must not hide it: it was then sent twice, and the "they're back after 3 days" check saw no gap at all.
        last_said = next((i for i in range(len(hist) - 1, -1, -1) if hist[i].get("sender_type") != "system"), None)
        if last_said is not None and hist[last_said]["sender_type"] == "contact" and hist[last_said]["content"] == text:
            hist = hist[:last_said] + hist[last_said + 1:]
        turn.history = hist

        # 3) deterministic gates (closed hours, payment pending, ...) — the LLM never sees these turns
        for cap in caps.values():
            g = await cap.gate(turn)
            if g and g.handled:
                if g.reply and not (g.dedupe and guards.is_repeat_of_last_bot(turn.history, g.reply)):
                    await out.text(g.reply)
                return TurnOutcome("gated", reply=g.reply, detail=cap.name)

        # 4) interpret
        registry = ToolRegistry()
        for cap in caps.values():
            for tool in cap.tools():
                registry.register(tool)
        t1 = time.perf_counter()
        contexts = [await cap.context(turn) for cap in caps.values()]
        turn.timings["context_ms"] = round((time.perf_counter() - t1) * 1000)
        turn.greeting_sent = greeted
        system, prompt = build_system_prompt(turn, contexts, registry.describe()), build_user_prompt(turn)
        t2 = time.perf_counter()
        try:
            res = await self.llm.interpret(tid, system=system, prompt=prompt)
        except LLMUnavailable:
            # EVERY provider failed. Escalating at once paused the customer's assistant and flooded staff for what is usually a short
            # outage. With the durable queue we can do better: hold the customer once, let the queue retry (with backoff), and only hand
            # over to a human if the outage persists. Direct calls without a queue (attempt=None) keep the old immediate handover.
            last = attempt is None or attempt >= getattr(self.settings, "llm_outage_attempts", 3)
            if last:
                await caps["handoff"].escalate(turn, "LLM_ALL_PROVIDERS_FAILED")
                await out.text("Give me a moment — a member of the team will pick this up shortly.", typing=False)
                return TurnOutcome("handoff", detail="llm_unavailable")
            await self.events.warn("LLM_UNAVAILABLE_RETRY", tenant_id=tid, trace_id=trace, attempt=attempt)
            if attempt == 1:
                await out.hold("One moment — I'll be right with you.")
            return TurnOutcome("error", detail="llm_unavailable")
        turn.timings["llm_ms"] = round((time.perf_counter() - t2) * 1000)
        interp = res.interpretation
        turn.intent = interp.intent

        # 5) execute proposed actions deterministically
        t3 = time.perf_counter()
        execution = await execute(turn, interp.actions, registry)
        turn.results = execution.results
        turn.timings["tools_ms"] = round((time.perf_counter() - t3) * 1000)

        # 6) choose + guard the reply
        reply = execution.override() or interp.reply
        overridden = execution.override() is not None
        if not overridden:
            for cap in caps.values():
                fixed = cap.check_reply(turn, reply, turn.results)
                if fixed is not None:
                    reply = fixed
            # never the same question twice in a row, never a second apology in a row (demo review, Dec 2026: "Why are you asking me twice")
            again = guards.repeated_questions(reply, turn.history) + guards.repeated_apology(reply, turn.history)
            if again:
                await self.events.info("REPLY_REPEAT_REMOVED", tenant_id=tid, trace_id=trace, n=len(again))
                kept = guards.without(reply, again)
                listings = caps.get("listings")
                walk = listings.takeover_text(turn) if listings and hasattr(listings, "takeover_text") else None
                reply = kept if guards.has_words(kept) else (walk or reply)
            if not guards.has_words(reply) and not execution.results:
                await self.events.warn("REPLY_EMPTY_REPLACED", tenant_id=tid, trace_id=trace, preview=(reply or "")[:40])
                reply = "Sorry — could you tell me a bit more about what you need?"
            if guards.looks_like_leak(reply):
                await self.events.warn("REPLY_LEAK_BLOCKED", tenant_id=tid, trace_id=trace, preview=reply[:80])
                reply = "Sorry — could you say that again? I want to make sure I get it right."
            last_bot = next((m["content"] for m in reversed(turn.history) if m["sender_type"] == "bot"), "")
            if last_bot and guards.too_similar(reply, last_bot):
                await self.events.info("REPLY_TOO_SIMILAR", tenant_id=tid, trace_id=trace)
            if "?" not in reply:                       # a question anywhere means the customer already has one to answer (HZ-028)
                for cap in caps.values():
                    step = await cap.next_step(turn)
                    if step:
                        reply = f"{reply} {step}".strip()
                        break

        # 7) send
        turn.scratch["reply_text"] = reply or ""         # after_turn hooks see what the customer was told (e.g. which options were listed, in order)
        t4 = time.perf_counter()
        if reply and greeted and interp.intent == "greeting" and not execution.results:
            await self.events.info("GREETING_REPLY_SUPPRESSED", tenant_id=tid, trace_id=trace)      # the welcome IS the answer to "Hello"
        elif reply:
            await out.text(reply)
        turn.timings["send_ms"] = round((time.perf_counter() - t4) * 1000)

        # 8) advance the playbook, run hooks, maybe fold old messages into the summary
        await self._advance_playbook(turn, cfg, caps, store)
        for cap in caps.values():
            await cap.after_turn(turn)
        await self._maybe_summarise(turn, store)
        turn.timings["total_ms"] = round((time.perf_counter() - t0) * 1000)
        await self.events.info("TURN_COMPLETED", tenant_id=tid, trace_id=trace, provider=res.provider, degraded=res.degraded,
                               intent=turn.intent, state=turn.state, tools=[r.tool for r in turn.results], timings=turn.timings)
        return TurnOutcome("replied", reply=reply, actions=[a.function for a in interp.actions])

    async def _advance_playbook(self, turn: Turn, cfg: RuntimeConfig, caps, store) -> None:
        if not cfg.playbook:
            return
        qual = caps.get("qualification")
        facts = TurnFacts(intent=turn.intent, text=turn.text, slots_complete=bool(qual and qual.is_complete(turn.contact)),
                          tools_ok={r.tool for r in turn.results if r.ok}, user_message_count=turn.conversation.get("user_message_count", 0))
        current = turn.conversation.get("state") or cfg.playbook.initial
        nxt = cfg.playbook.next_state(current, facts)
        if nxt != current:
            await store.set_conversation(turn.conversation["id"], state=nxt)
            turn.conversation["state"] = nxt
            await self.events.info("STATE_TRANSITION", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="conversation",
                                   ref_id=turn.conversation["id"], from_state=current, to_state=nxt, intent=turn.intent)
            if cfg.playbook.is_terminal(current):
                turn.scratch["reopened_from"] = current             # a returning customer: the leads capability reopens or starts their lead
                await self.events.info("CONVERSATION_REOPENED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, ref_type="conversation",
                                       ref_id=turn.conversation["id"], from_state=current, to_state=nxt)
        turn.state = nxt

    async def _check_business(self, tid, trace, store, contact: dict, conv: dict, cfg: RuntimeConfig) -> None:
        """What we remember about a customer (summary, recorded details, items shown) belongs to the business they talked to. If the
        client was re-set-up as a DIFFERENT business (a demo number reused, an agency that took over a shop's number), that memory is
        about the other business and would leak into replies (audit HZ-037). A rename is not a different business."""
        biz = (cfg.persona.business_name or "").strip()
        attrs = dict(contact.get("attributes") or {})
        seen = attrs.get("business")
        if not biz or seen == biz:
            return
        changed = bool(seen) and not guards.same_business(seen, biz)
        if changed:
            # the property search they ran (listing_req / listing_mem) and how far the questions got are about the old business too
            attrs = {k: v for k, v in attrs.items() if k not in ("slots", "recent_items", "listing_req", "listing_mem", "qual_progress")}
            if conv.get("summary"):
                await store.set_conversation(conv["id"], summary="")
                conv["summary"] = ""
        attrs["business"] = biz
        try:
            await store.set_contact(contact["id"], attributes=attrs)
            contact["attributes"] = attrs
        except Exception as e:
            await self.events.warn("CONTACT_UPDATE_FAILED", tenant_id=tid, trace_id=trace, error=str(e)[:120])
            return
        if changed:
            await self.events.info("CUSTOMER_MEMORY_RESET", tenant_id=tid, trace_id=trace, ref_type="contact", ref_id=contact["id"],
                                   previous_business=seen, business=biz)

    async def _maybe_summarise(self, turn: Turn, store) -> None:
        """Rolling summary (pd audit C3): everything older than the window is folded into a summary, never re-sent verbatim."""
        interval, window = self.settings.summary_interval, turn.config.history_window
        n_user = turn.conversation.get("user_message_count", 0)
        if n_user == 0 or n_user % interval != 0:
            return
        total = await store.count_messages(turn.conversation["id"])
        boundary, done = max(0, total - window), turn.conversation.get("summary_upto", 0)
        if boundary <= done:
            return
        chunk = await store.messages_range(turn.conversation["id"], done, boundary - 1)
        if not chunk:
            return
        transcript = "\n".join(f"{'Customer' if m['sender_type'] == 'contact' else 'You'}: {guards.history_line(m['content'] or '')}" for m in chunk)
        existing = turn.conversation.get("summary") or ""
        summary = await self.llm.summarize(turn.tenant_id, (f"EXISTING SUMMARY:\n{existing}\n\nNEW MESSAGES:\n" if existing else "") + transcript)
        if summary:
            await store.set_conversation(turn.conversation["id"], summary=summary, summary_upto=boundary)
            turn.conversation.update(summary=summary, summary_upto=boundary)
            await self.events.info("SUMMARY_UPDATED", tenant_id=turn.tenant_id, trace_id=turn.trace_id, upto=boundary)
