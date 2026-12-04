import { describe, expect, it } from "vitest";
import type { ApiMessage } from "@/lib/api";
import { getStableMessageKey, mergeServerMessages, upsertMessage } from "@/hooks/use-chat-socket";

const makeMsg = (overrides: Partial<ApiMessage> & { id: string }): ApiMessage => ({
  listing_id: "listing-1",
  listing_title: "Copper Scrap",
  sender_id: "user-a",
  sender_name: "Alice",
  recipient_id: "user-b",
  recipient_name: "Bob",
  body: "Hello",
  created_at: "2026-12-04T08:00:00.000Z",
  ...overrides,
});

describe("monotonic chat message reconciliation", () => {
  it("never drops confirmed WS messages when a stale or partial GET /messages snapshot arrives", () => {
    const m1 = makeMsg({ id: "uuid-1", body: "First", created_at: "2026-12-04T08:00:01.000Z" });
    const m2 = makeMsg({
      id: "uuid-2",
      body: "Second (from WS)",
      created_at: "2026-12-04T08:00:05.000Z",
    });
    const m3 = makeMsg({
      id: "uuid-3",
      body: "Third (from shard 2)",
      created_at: "2026-12-04T08:00:09.000Z",
    });

    // Local cache already has m1, m2, m3 via live WebSocket
    const local = [m1, m2, m3];

    // Stale or partial shard poll returns only m1
    const merged = mergeServerMessages(local, [m1]);
    expect(merged.map((m) => m.id)).toEqual(["uuid-1", "uuid-2", "uuid-3"]);
  });

  it("reconciles optimistic message on ack without duplicates and preserves stable React key", () => {
    const opt = makeMsg({
      id: "c-1001",
      body: "On my way!",
      created_at: "2026-12-04T08:01:00.000Z",
    });
    const confirmed = makeMsg({
      id: "uuid-real-1001",
      body: "On my way!",
      created_at: "2026-12-04T08:01:00.500Z",
    });

    const afterSend = upsertMessage([], opt);
    expect(afterSend).toHaveLength(1);

    const afterAck = upsertMessage(afterSend, confirmed, "c-1001");
    expect(afterAck).toHaveLength(1);
    expect(afterAck[0]?.id).toBe("uuid-real-1001");
    expect(getStableMessageKey("uuid-real-1001")).toBe("c-1001");

    // Duplicate message.new arrival does not duplicate the bubble
    const afterDup = upsertMessage(afterAck, confirmed);
    expect(afterDup).toHaveLength(1);
  });

  it("reconciles optimistic message when REST announce_http_message arrives as message.new without client_id", () => {
    const opt = makeMsg({
      id: "c-2002",
      body: "Fallback msg",
      created_at: "2026-12-04T08:02:00.000Z",
    });
    const serverMsg = makeMsg({
      id: "uuid-real-2002",
      body: "Fallback msg",
      created_at: "2026-12-04T08:02:01.000Z",
    });

    const afterSend = upsertMessage([], opt);
    const afterBroadcast = upsertMessage(afterSend, serverMsg);
    expect(afterBroadcast).toHaveLength(1);
    expect(afterBroadcast[0]?.id).toBe("uuid-real-2002");
    expect(getStableMessageKey("uuid-real-2002")).toBe("c-2002");
  });
});
