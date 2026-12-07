import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Badge, Button, Loading, Modal } from "../components/ui";
import { errMsg } from "../lib/util";
import { portal, type WhatsAppNumber } from "./api";
import { useMe } from "./common";
import { Icon } from "./icons";

const TONE = { connected: "ok", connecting: "warn", disconnected: "bad", unknown: "mute" } as const;
const WORDS = { connected: "Connected", connecting: "Connecting…", disconnected: "Disconnected", unknown: "Couldn't check" } as const;

/** The agency's WhatsApp link, for the people who can fix it (owners and admins). Checked every two minutes. */
export function useWhatsApp() {
  const { can } = useMe();
  return useQuery({ queryKey: ["portal", "whatsapp"], queryFn: portal.whatsapp, enabled: can("settings.write"), refetchInterval: 120_000, retry: false });
}

/** Across the top of every page when the number is disconnected: customers' messages aren't reaching the assistant. */
export function WhatsAppBanner() {
  const q = useWhatsApp();
  const [open, setOpen] = useState<WhatsAppNumber | null>(null);
  const down = (q.data?.numbers ?? []).filter((n) => n.connection === "disconnected");
  if (!down.length) return null;
  return (
    <>
      <div role="alert" className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-bad/40 bg-bad/10 px-4 py-3 text-sm">
        <span><strong className="font-medium">{down[0].label} is disconnected.</strong> <span className="text-muted">Customers' messages aren't reaching the assistant until it's linked again.</span></span>
        <Button size="sm" variant="primary" onClick={() => setOpen(down[0])}>Reconnect</Button>
      </div>
      <RelinkModal number={open} onClose={() => setOpen(null)} />
    </>
  );
}

/** Settings → WhatsApp: each number, its state, and a way to re-link it by scanning a QR code with the business phone. */
export function WhatsAppSection() {
  const q = useWhatsApp();
  const [open, setOpen] = useState<WhatsAppNumber | null>(null);
  if (q.isLoading) return <Loading />;
  if (q.error) return <p className="text-sm text-muted">{errMsg(q.error)}</p>;
  const nums = q.data?.numbers ?? [];
  return (
    <div className="space-y-3 text-sm">
      {nums.length === 0 ? <p className="text-muted">No WhatsApp number is set up yet. Hooze adds it when your assistant goes live.</p> : (
        <ul className="divide-y divide-line/70 rounded-xl border border-line">
          {nums.map((n) => (
            <li key={n.id} className="flex flex-wrap items-center justify-between gap-3 px-4 py-2.5">
              <span className="flex items-center gap-2"><Icon name="chat" size={16} className="text-muted" />{n.label}<Badge tone={TONE[n.connection]}>{WORDS[n.connection]}</Badge></span>
              <Button size="sm" variant={n.connection === "connected" ? "ghost" : "primary"} onClick={() => setOpen(n)}>{n.connection === "connected" ? "Re-link" : "Reconnect"}</Button>
            </li>
          ))}
        </ul>
      )}
      <p className="text-xs text-muted">If the business phone was reset, replaced or logged out of WhatsApp, re-link it here by scanning a code with that phone. Asking for a code doesn't disconnect a number that's working.</p>
      <RelinkModal number={open} onClose={() => setOpen(null)} />
    </div>
  );
}

function RelinkModal({ number, onClose }: { number: WhatsAppNumber | null; onClose: () => void }) {
  const qc = useQueryClient();
  const start = useMutation({ mutationFn: (id: string) => portal.whatsappReconnect(id) });
  useEffect(() => { if (number) start.mutate(number.id); else start.reset(); }, [number?.id]);
  const done = !!start.data?.connected;
  // WhatsApp's codes expire in about 20 seconds: ask for a fresh one every 5 seconds until the phone has scanned it
  const poll = useQuery({ queryKey: ["portal", "whatsapp", "qr", number?.id], queryFn: () => portal.whatsappQr(number!.id), enabled: !!number && start.isSuccess && !done,
    refetchInterval: (q) => (q.state.data?.connected ? false : 5000), retry: false });
  const cur = poll.data ?? start.data;
  const connected = !!cur?.connected;
  useEffect(() => { if (connected) qc.invalidateQueries({ queryKey: ["portal", "whatsapp"] }); }, [connected]);
  const src = cur?.qr_base64 ? (cur.qr_base64.startsWith("data:") ? cur.qr_base64 : `data:image/png;base64,${cur.qr_base64}`) : null;
  const err = start.error ?? poll.error;
  return (
    <Modal open={!!number} onClose={onClose} title={number?.label === "Your WhatsApp number" || !number ? "Link your WhatsApp number" : `Link ${number.label}`}>
      {start.isPending ? <Loading label="Asking WhatsApp for a code…" /> : err && !cur ? <p role="alert" className="text-sm text-bad">{errMsg(err)}</p> : connected ? (
        <div className="space-y-3 py-4 text-center"><p className="text-ok">✓ Connected. The assistant is answering customers again.</p><Button variant="primary" onClick={onClose}>Close</Button></div>
      ) : (
        <div className="text-center">
          {src ? <img src={src} alt="WhatsApp linking QR code" className="mx-auto h-64 w-64 rounded-lg bg-white p-2" /> : <p className="py-6 text-sm text-muted">No code yet. Trying again…</p>}
          {cur?.pairing_code && <p className="mt-3 text-sm">Or enter this code on the phone: <b className="font-mono text-amber">{cur.pairing_code}</b></p>}
          <ol className="mx-auto mt-4 max-w-xs list-decimal space-y-1 pl-5 text-left text-xs text-muted">
            <li>On the business phone, open WhatsApp → Settings → Linked devices.</li>
            <li>Tap “Link a device” and scan this code.</li>
            <li>This window updates by itself once it's linked.</li>
          </ol>
          {err && <p className="mt-3 text-xs text-bad">{errMsg(err)}</p>}
        </div>
      )}
    </Modal>
  );
}
