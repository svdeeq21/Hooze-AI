import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { IDLE_POLL_MS, live, watchActivity } from "../src/lib/poll";

// audit HZ-034: an idle dashboard polls slowly; activity brings back the fast rate and refreshes what is on screen at once
describe("live polling", () => {
  afterEach(() => vi.useRealTimers());

  it("slows down after two idle minutes and refreshes live queries the moment someone is back", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const client = new QueryClient();
    const stop = watchActivity(client);
    window.dispatchEvent(new Event("pointerdown"));                    // someone is here
    const fast = live(5000);
    expect(fast.refetchInterval()).toBe(5000);
    expect(live(60_000).refetchInterval()).toBe(60_000);                  // a slow poll is never made faster

    let liveCalls = 0, otherCalls = 0;
    const watch = (key: string, isLive: boolean, onCall: () => void) =>
      new QueryObserver(client, { queryKey: [key], queryFn: async () => { onCall(); return key; }, ...(isLive ? { meta: { live: true } } : {}) }).subscribe(() => {});
    const un1 = watch("messages", true, () => liveCalls++);
    const un2 = watch("settings-form", false, () => otherCalls++);        // a form is never refreshed under someone's fingers
    await vi.waitFor(() => expect([client.getQueryData(["messages"]), client.getQueryData(["settings-form"])]).toEqual(["messages", "settings-form"]));

    vi.setSystemTime(Date.now() + 3 * 60_000);
    expect(fast.refetchInterval()).toBe(IDLE_POLL_MS);
    window.dispatchEvent(new Event("keydown"));
    expect(fast.refetchInterval()).toBe(5000);
    await vi.waitFor(() => expect(liveCalls).toBe(2));
    expect(otherCalls).toBe(1);

    window.dispatchEvent(new Event("pointermove"));                    // already active: no extra refresh
    await new Promise((r) => setTimeout(r, 20));
    expect(liveCalls).toBe(2);
    un1(); un2(); stop();
  });
});
