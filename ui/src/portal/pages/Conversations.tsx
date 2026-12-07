import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, getRouteApi } from "@tanstack/react-router";
import { Badge, Button, ErrorBox, Loading, Textarea, useToast } from "../../components/ui";
import { ago, cx, errMsg } from "../../lib/util";
import { portal, type Conversation, type Message } from "../api";
import { Segmented, fmtDate, stageLabel, stageTone, systemText, useMe } from "../common";
import { Icon } from "../icons";
import { live } from "../../lib/poll";

const route = getRouteApi("/portal/conversations");
const who = (c: Conversation) => c.contact?.name || (c.contact?.phone ? `+${c.contact.phone}` : "Customer");

const BUBBLE: Record<Message["sender_type"], string> = {
  contact: "self-start bg-raised", bot: "self-end bg-bubble-out", human: "self-end bg-amber/20 ring-1 ring-amber/30", system: "self-center bg-transparent text-xs text-muted italic",
};

export default function Conversations() {
  const s = route.useSearch();
  const nav = route.useNavigate();
  const status = s.status ?? "";
  const list = useQuery({ queryKey: ["portal", "conversations", status], queryFn: () => portal.conversations(status || undefined), ...live(15_000) });
  const open = (id?: string) => nav({ search: (x) => ({ ...x, c: id }) });

  return (
    <>
      <div className={cx("mb-5", s.c && "hidden md:block")}><h1 className="font-display text-2xl font-bold">Conversations</h1><p className="mt-1 text-sm text-muted">Every WhatsApp chat the assistant is handling. Step in at any time: replying pauses the assistant for that customer.</p></div>
      <div className={cx("mb-4", s.c && "hidden md:block")}>
        <Segmented label="Show" value={status} onChange={(v) => nav({ search: (x) => ({ ...x, status: v || undefined }) })} options={[{ id: "", label: "All" }, { id: "handoff", label: "Needs a person" }, { id: "active", label: "Assistant handling" }]} />
      </div>
      <div className="grid gap-4 md:grid-cols-[minmax(0,320px)_1fr]">
        <div className={cx(s.c && "hidden md:block")}>
          {list.isLoading ? <Loading /> : list.error ? <ErrorBox error={list.error} retry={() => list.refetch()} /> : list.data!.items.length === 0 ? (
            <div className="rounded-xl border border-dashed border-line px-6 py-12 text-center text-sm text-muted">{status === "handoff" ? "Nobody is waiting for a person right now." : "No conversations yet."}</div>
          ) : (
            <ul className="space-y-2" aria-label="Conversations">
              {list.data!.items.map((c) => (
                <li key={c.id}>
                  <button type="button" onClick={() => open(c.id)} aria-current={s.c === c.id ? "true" : undefined}
                    className={cx("w-full cursor-pointer rounded-xl border bg-panel p-3.5 text-left transition", s.c === c.id ? "border-amber/60" : "border-line hover:border-amber/30")}>
                    <div className="flex items-center justify-between gap-2"><span className="truncate font-medium">{who(c)}</span><span className="shrink-0 text-[11px] text-muted">{ago(c.last_inbound_at ?? c.updated_at)}</span></div>
                    <div className="mt-1.5 flex items-center gap-2 text-xs">{c.status === "handoff" ? <Badge tone="bad">Needs a person</Badge> : <Badge tone="ok">Assistant</Badge>}{c.contact?.ai_paused && c.status !== "handoff" && <Badge tone="warn">Paused</Badge>}</div>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
        <div className={cx(!s.c && "hidden md:block")}>
          {s.c ? <Thread id={s.c} onBack={() => open(undefined)} /> : <div className="grid h-full min-h-[320px] place-items-center rounded-xl border border-dashed border-line text-sm text-muted">Choose a conversation.</div>}
        </div>
      </div>
    </>
  );
}

function Thread({ id, onBack }: { id: string; onBack: () => void }) {
  const { me, can } = useMe();
  const tz = me.branding.timezone;
  const qc = useQueryClient();
  const toast = useToast();
  const [text, setText] = useState("");
  const end = useRef<HTMLDivElement>(null);
  const q = useQuery({ queryKey: ["portal", "messages", id], queryFn: () => portal.messages(id), ...live(8_000) });
  useEffect(() => { end.current?.scrollIntoView({ block: "end" }); }, [q.data?.messages.length]);
  const refresh = () => { qc.invalidateQueries({ queryKey: ["portal", "messages", id] }); qc.invalidateQueries({ queryKey: ["portal", "conversations"] }); };
  const send = useMutation({ mutationFn: () => portal.send(id, text.trim()), onSuccess: () => { setText(""); toast("ok", "Sent. The assistant is paused for this customer."); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });
  const toggle = useMutation({ mutationFn: (a: "pause" | "resume") => portal.assistant(id, a), onSuccess: (r) => { toast("ok", r.status === "active" ? "The assistant is replying again." : "The assistant is paused for this customer."); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });

  if (q.isLoading) return <Loading />;
  if (q.error) return <ErrorBox error={q.error} retry={() => q.refetch()} />;
  const d = q.data!;
  const paused = d.conversation.status === "handoff" || !!d.contact?.ai_paused;
  const name = d.contact?.name || `+${d.contact?.phone ?? ""}`;
  return (
    <section className="flex h-[calc(100dvh-13rem)] min-h-[420px] flex-col overflow-hidden rounded-xl border border-line bg-panel md:h-[calc(100dvh-16rem)]" aria-label={`Chat with ${name}`}>
      <header className="flex flex-wrap items-center gap-3 border-b border-line px-4 py-3">
        <button type="button" onClick={onBack} className="grid h-9 w-9 cursor-pointer place-items-center rounded-lg border border-line md:hidden" aria-label="Back to conversations"><Icon name="back" size={16} /></button>
        <div className="min-w-0 flex-1">
          <div className="truncate font-medium">{name}</div>
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted">{d.contact?.name && <span>+{d.contact.phone}</span>}
            {d.lead && <Link to="/portal/leads/$leadId" params={{ leadId: d.lead.id }} className="hover:text-amber"><Badge tone={stageTone(d.lead.stage)}>{stageLabel(d.lead.stage, me.branding)}</Badge></Link>}</div>
        </div>
        {can("conversations.control") && (paused
          ? <Button size="sm" variant="primary" busy={toggle.isPending} onClick={() => toggle.mutate("resume")}>Hand back to assistant</Button>
          : <Button size="sm" busy={toggle.isPending} onClick={() => toggle.mutate("pause")}>Pause assistant</Button>)}
      </header>
      {paused && <div className="border-b border-line bg-amber/5 px-4 py-2 text-xs text-amber">The assistant is paused for this customer. Your team is handling the chat.</div>}
      <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto bg-chat p-4" aria-live="polite">
        {d.messages.length === 0 && <p className="m-auto text-sm text-muted">No messages yet.</p>}
        {d.messages.map((m) => (
          <div key={m.id} className={cx("max-w-[82%] whitespace-pre-wrap break-words rounded-2xl px-3.5 py-2 text-sm", BUBBLE[m.sender_type])} title={fmtDate(m.created_at, tz)}>
            {m.sender_type === "system" ? systemText(m.content) : <>{m.content_type !== "text" && <div className="mb-0.5 text-[10px] uppercase text-muted">{m.content_type}</div>}{m.content}</>}
            {m.sender_type !== "system" && <div className="mt-1 text-[10px] text-muted">{m.sender_type === "human" ? "your team · " : m.sender_type === "bot" ? "assistant · " : ""}{fmtDate(m.created_at, tz, { timeStyle: "short" })}</div>}
          </div>
        ))}
        <div ref={end} />
      </div>
      {can("conversations.reply") ? (
        <form className="flex items-end gap-2 border-t border-line p-3" onSubmit={(e) => { e.preventDefault(); if (text.trim()) send.mutate(); }}>
          <Textarea value={text} onChange={(e) => setText(e.target.value)} placeholder="Reply on WhatsApp as your agency…" aria-label="Reply" className="min-h-[44px] flex-1"
            onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); if (text.trim()) send.mutate(); } }} maxLength={4000} rows={1} />
          <Button type="submit" variant="primary" busy={send.isPending} disabled={!text.trim()}>Send</Button>
        </form>
      ) : <p className="border-t border-line p-3 text-center text-xs text-muted">Viewers can read conversations but not reply.</p>}
    </section>
  );
}
