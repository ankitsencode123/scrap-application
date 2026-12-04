import {
  createContext,
  createElement,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  api,
  getTokens,
  getWsChatUrl,
  refreshTokens,
  type ApiMessage,
  type UnreadOut,
} from "@/lib/api";
import { useAuth } from "@/hooks/use-auth";
import { playChatChime } from "@/lib/sound";

type TypingState = Record<string, boolean>; // key: `${listing_id}|${user_id}` -> is_typing
type PresenceState = Record<string, boolean>; // key: user_id -> online
type SeenWatermarks = Record<string, string>; // key: `${listing_id}|${peer_id}` -> read_at ISO string

/** Maps confirmed server message IDs back to their original optimistic client_id so React never flickers/remounts bubbles. */
const stableKeyByServerId = new Map<string, string>();

export function registerClientKey(serverId: string, clientId: string) {
  if (!serverId || !clientId) return;
  stableKeyByServerId.set(serverId, clientId);
  if (stableKeyByServerId.size > 500) {
    const oldest = stableKeyByServerId.keys().next().value;
    if (oldest) stableKeyByServerId.delete(oldest);
  }
}

export function getStableMessageKey(id: string): string {
  return stableKeyByServerId.get(id) ?? id;
}

export function isOptimisticId(id: string): boolean {
  return id.startsWith("c-");
}

function messageTimestamp(m: ApiMessage): number {
  const t = new Date(m.created_at).getTime();
  return Number.isFinite(t) ? t : 0;
}

function sortMessages(list: ApiMessage[]): ApiMessage[] {
  return [...list].sort((a, b) => {
    const diff = messageTimestamp(a) - messageTimestamp(b);
    if (diff !== 0) return diff;
    return a.id.localeCompare(b.id);
  });
}

function matchesOptimistic(opt: ApiMessage, confirmed: ApiMessage): boolean {
  return (
    opt.listing_id === confirmed.listing_id &&
    opt.sender_id === confirmed.sender_id &&
    opt.recipient_id === confirmed.recipient_id &&
    opt.body === confirmed.body &&
    Math.abs(messageTimestamp(confirmed) - messageTimestamp(opt)) < 90_000
  );
}

/**
 * Single unified upsert for WebSocket message.new, message.ack, and REST send responses.
 * Reconciles optimistic ("c-...") entries in-place without duplicates or React key flicker.
 */
export function upsertMessage(
  prev: ApiMessage[] | undefined,
  incoming: ApiMessage,
  clientId?: string,
): ApiMessage[] {
  const base = Array.isArray(prev) ? prev : [];
  if (!incoming || !incoming.id) return base;

  const isIncomingOpt = isOptimisticId(incoming.id);
  if (clientId && !isIncomingOpt) {
    registerClientKey(incoming.id, clientId);
  }

  let matchedOptId: string | null = null;
  let replaced = false;
  const next: ApiMessage[] = [];

  for (const m of base) {
    if (!m || !m.id) continue;

    // Exact ID match (already present)
    if (m.id === incoming.id) {
      if (!replaced) {
        next.push(incoming);
        replaced = true;
      }
      continue;
    }

    // Explicit clientId match
    if (clientId && m.id === clientId) {
      matchedOptId = m.id;
      if (!replaced) {
        next.push(incoming);
        replaced = true;
      }
      continue;
    }

    // Fuzzy match against a pending optimistic bubble (e.g. REST announce_http_message arriving via message.new)
    if (!isIncomingOpt && isOptimisticId(m.id) && matchesOptimistic(m, incoming)) {
      matchedOptId = m.id;
      if (!replaced) {
        next.push(incoming);
        replaced = true;
      }
      continue;
    }

    next.push(m);
  }

  if (matchedOptId && !isIncomingOpt) {
    registerClientKey(incoming.id, matchedOptId);
  }

  if (!replaced) {
    next.push(incoming);
  }

  return sortMessages(next);
}

/**
 * Monotonic union of local cache + server snapshot.
 * Messages are append-only, so a stale in-flight GET /messages poll or partial shard hiccup
 * can NEVER erase confirmed or pending optimistic messages from either sender or receiver.
 */
export function mergeServerMessages(
  prev: ApiMessage[] | undefined,
  serverMsgs: ApiMessage[],
): ApiMessage[] {
  const safeServer = Array.isArray(serverMsgs)
    ? serverMsgs.filter((m): m is ApiMessage => Boolean(m && typeof m === "object" && m.id))
    : [];
  const safePrev = Array.isArray(prev)
    ? prev.filter((m): m is ApiMessage => Boolean(m && typeof m === "object" && m.id))
    : [];

  if (safePrev.length === 0) return sortMessages(safeServer);

  // 1. Union all confirmed messages by ID (server values enrich/update existing entries)
  const confirmedById = new Map<string, ApiMessage>();
  const pendingOptimistic: ApiMessage[] = [];

  for (const m of safePrev) {
    if (isOptimisticId(m.id)) {
      pendingOptimistic.push(m);
    } else {
      confirmedById.set(m.id, m);
    }
  }

  for (const s of safeServer) {
    confirmedById.set(s.id, s);
  }

  const confirmedList = Array.from(confirmedById.values());

  // 2. Reconcile any still-pending optimistic bubbles against the confirmed union
  const remainingOptimistic: ApiMessage[] = [];
  for (const opt of pendingOptimistic) {
    const match = confirmedList.find((c) => matchesOptimistic(opt, c));
    if (match) {
      registerClientKey(match.id, opt.id);
    } else if (Date.now() - messageTimestamp(opt) < 180_000) {
      remainingOptimistic.push(opt);
    }
  }

  return sortMessages([...confirmedList, ...remainingOptimistic]);
}

/** Global hook for application-wide unread counts across all active chats */
export function useUnreadChats() {
  const { user } = useAuth();
  return useQuery({
    queryKey: ["chat-unread"],
    queryFn: () => api<UnreadOut>("/chat/unread"),
    enabled: !!user?.id,
    refetchInterval: 20000,
    staleTime: 10000,
  });
}

type ChatSocketApi = {
  isConnected: boolean;
  typingState: TypingState;
  presenceState: PresenceState;
  arrivedMsgIds: Set<string>;
  arrivedThreadKeys: Set<string>;
  lastSeenWatermarks: SeenWatermarks;
  sendChatMessage: (
    listingId: string,
    recipientId: string,
    body: string,
    clientId: string,
  ) => boolean;
  startTyping: (listingId: string, recipientId: string) => void;
  stopTyping: (listingId: string, recipientId: string) => void;
  markRead: (listingId: string, peerId: string) => void;
  watchPresence: (userIds: string[]) => void;
  setActiveThread: (listingId?: string, peerId?: string) => void;
  seedSeenWatermark: (listingId: string, peerId: string, readAt: string) => void;
};

const ChatSocketContext = createContext<ChatSocketApi | null>(null);

function useChatSocketInternal(initialListing?: string, initialWith?: string): ChatSocketApi {
  const { user } = useAuth();
  const qc = useQueryClient();
  const wsRef = useRef<WebSocket | null>(null);
  const lastUserIdRef = useRef<string | undefined>(user?.id);
  const [isConnected, setIsConnected] = useState(false);
  const [activeThread, setActiveThreadState] = useState<{
    listing?: string | undefined;
    with?: string | undefined;
  }>({ listing: initialListing, with: initialWith });
  const [typingState, setTypingState] = useState<TypingState>({});
  const [presenceState, setPresenceState] = useState<PresenceState>({});
  const [lastSeenWatermarks, setLastSeenWatermarks] = useState<SeenWatermarks>({});

  // Visual arrival highlights: recently arrived messages & threads
  const [arrivedMsgIds, setArrivedMsgIds] = useState<Set<string>>(new Set());
  const [arrivedThreadKeys, setArrivedThreadKeys] = useState<Set<string>>(new Set());

  const activeListingRef = useRef(activeThread.listing);
  activeListingRef.current = activeThread.listing;
  const activeWithRef = useRef(activeThread.with);
  activeWithRef.current = activeThread.with;

  const setActiveThread = useCallback((listingId?: string, peerId?: string) => {
    setActiveThreadState((prev) =>
      prev.listing === listingId && prev.with === peerId
        ? prev
        : { listing: listingId, with: peerId },
    );
  }, []);

  const seedSeenWatermark = useCallback((listingId: string, peerId: string, readAt: string) => {
    if (!listingId || !peerId || !readAt) return;
    const key = `${listingId}|${peerId}`;
    setLastSeenWatermarks((prev) => {
      const existing = prev[key];
      if (existing && new Date(existing).getTime() >= new Date(readAt).getTime()) return prev;
      return { ...prev, [key]: readAt };
    });
  }, []);

  // Reset monotonic message cache if user logs out or switches accounts on same device
  useEffect(() => {
    if (lastUserIdRef.current && lastUserIdRef.current !== user?.id) {
      qc.removeQueries({ queryKey: ["messages"] });
      stableKeyByServerId.clear();
      setLastSeenWatermarks({});
    }
    lastUserIdRef.current = user?.id;
  }, [user?.id, qc]);

  const pingTimer = useRef<ReturnType<typeof setInterval> | null>(null);
  const pongWatchdog = useRef<ReturnType<typeof setTimeout> | null>(null);
  const reconnectTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastMarkedRead = useRef<Record<string, number>>({});
  const hasConnectedOnce = useRef(false);
  const isReadyRef = useRef(false);

  const markRead = useCallback(
    (listingId: string, peerId: string) => {
      if (!listingId || !peerId) return;
      const key = `${listingId}|${peerId}`;
      const now = Date.now();
      // Throttle mark-read per conversation to at most once every 3 seconds
      if (now - (lastMarkedRead.current[key] ?? 0) < 3000) return;
      lastMarkedRead.current[key] = now;

      // 1. Send over WebSocket when live; only fall back to HTTP when offline (avoids double DB writes)
      let sentViaWs = false;
      if (isReadyRef.current && wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
        wsRef.current.send(
          JSON.stringify({
            type: "message.read",
            listing_id: listingId,
            peer_id: peerId,
          }),
        );
        sentViaWs = true;
      }

      if (!sentViaWs) {
        api("/chat/read", {
          method: "POST",
          body: { listing_id: listingId, peer_id: peerId },
        }).catch(() => {});
      }

      // 2. Immediately clear local unread count in cache
      qc.setQueryData<UnreadOut>(["chat-unread"], (old) => {
        if (!old) return old;
        const nextConvs = old.conversations.filter(
          (c) => !(c.listing_id === listingId && c.peer_id === peerId),
        );
        return {
          total: nextConvs.reduce((acc, c) => acc + c.unread, 0),
          conversations: nextConvs,
        };
      });

      // 3. Clear arrival highlight for this thread
      setArrivedThreadKeys((prev) => {
        if (!prev.has(key)) return prev;
        const next = new Set(prev);
        next.delete(key);
        return next;
      });
    },
    [qc],
  );

  const watchPresence = useCallback((userIds: string[]) => {
    if (
      isReadyRef.current &&
      userIds.length > 0 &&
      wsRef.current &&
      wsRef.current.readyState === WebSocket.OPEN
    ) {
      wsRef.current.send(
        JSON.stringify({
          type: "presence.watch",
          user_ids: userIds,
        }),
      );
    }
  }, []);

  const typingTimers = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  const lastTypingSent = useRef<number>(0);
  const startTyping = useCallback((listingId: string, recipientId: string) => {
    const now = Date.now();
    if (now - lastTypingSent.current < 1500) return;
    lastTypingSent.current = now;
    if (isReadyRef.current && wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(
        JSON.stringify({
          type: "typing.start",
          listing_id: listingId,
          recipient_id: recipientId,
        }),
      );
    }
  }, []);

  const stopTyping = useCallback((listingId: string, recipientId: string) => {
    lastTypingSent.current = 0;
    if (isReadyRef.current && wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(
        JSON.stringify({
          type: "typing.stop",
          listing_id: listingId,
          recipient_id: recipientId,
        }),
      );
    }
  }, []);

  const sendChatMessage = useCallback(
    (listingId: string, recipientId: string, body: string, clientId: string): boolean => {
      if (isReadyRef.current && wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
        wsRef.current.send(
          JSON.stringify({
            type: "message.send",
            listing_id: listingId,
            recipient_id: recipientId,
            body,
            client_id: clientId,
          }),
        );
        return true;
      }
      return false;
    },
    [],
  );

  useEffect(() => {
    if (!user?.id) return;
    let isDestroyed = false;
    let reconnectAttempt = 0;

    const sendPingWithWatchdog = (ws: WebSocket) => {
      if (ws.readyState !== WebSocket.OPEN) return;
      ws.send(JSON.stringify({ type: "ping", ts: Date.now() }));
      if (pongWatchdog.current) clearTimeout(pongWatchdog.current);
      pongWatchdog.current = setTimeout(() => {
        // No pong within 5s -> zombie mobile socket; force reconnect
        if (wsRef.current === ws && ws.readyState === WebSocket.OPEN) {
          ws.close();
        }
      }, 5000);
    };

    const connect = () => {
      const token = getTokens()?.access;
      if (!token || isDestroyed) return;
      if (
        wsRef.current &&
        (wsRef.current.readyState === WebSocket.OPEN ||
          wsRef.current.readyState === WebSocket.CONNECTING)
      ) {
        return;
      }

      const wsUrl = `${getWsChatUrl()}?token=${encodeURIComponent(token)}`;
      const ws = new WebSocket(wsUrl);
      wsRef.current = ws;

      ws.onopen = () => {
        if (isDestroyed) {
          ws.close();
          return;
        }
        // Start heartbeat ping every 25 seconds with pong liveness watchdog
        if (pingTimer.current) clearInterval(pingTimer.current);
        pingTimer.current = setInterval(() => {
          sendPingWithWatchdog(ws);
        }, 25000);
      };

      ws.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          if (!data || typeof data !== "object") return;

          switch (data.type) {
            case "pong": {
              if (pongWatchdog.current) {
                clearTimeout(pongWatchdog.current);
                pongWatchdog.current = null;
              }
              break;
            }
            case "ready": {
              reconnectAttempt = 0;
              isReadyRef.current = true;
              setIsConnected(true);

              // Only resync missed messages on reconnect (avoid redundant initial double-fetch)
              if (hasConnectedOnce.current) {
                qc.invalidateQueries({ queryKey: ["messages"] });
                qc.invalidateQueries({ queryKey: ["chat-unread"] });
              }
              hasConnectedOnce.current = true;

              if (activeWithRef.current) {
                ws.send(
                  JSON.stringify({ type: "presence.watch", user_ids: [activeWithRef.current] }),
                );
                if (activeListingRef.current) {
                  markRead(activeListingRef.current, activeWithRef.current);
                }
              }
              break;
            }
            case "message.new": {
              const newMsg = data.message as ApiMessage;
              if (newMsg && newMsg.id) {
                // Single unified upsert (dedupes + reconciles optimistic bubbles cleanly)
                qc.setQueryData<ApiMessage[]>(["messages"], (old) => upsertMessage(old, newMsg));

                const isFromOther = newMsg.sender_id !== user.id;
                const isCurrentActive =
                  activeListingRef.current === newMsg.listing_id &&
                  (activeWithRef.current === newMsg.sender_id ||
                    activeWithRef.current === newMsg.recipient_id);

                if (isFromOther) {
                  playChatChime();

                  const threadKey = `${newMsg.listing_id}|${newMsg.sender_id}`;
                  setArrivedMsgIds((prev) => new Set([...prev, newMsg.id]));
                  setArrivedThreadKeys((prev) => new Set([...prev, threadKey]));

                  setTimeout(() => {
                    setArrivedMsgIds((prev) => {
                      const next = new Set(prev);
                      next.delete(newMsg.id);
                      return next;
                    });
                    setArrivedThreadKeys((prev) => {
                      const next = new Set(prev);
                      next.delete(threadKey);
                      return next;
                    });
                  }, 5000);

                  if (isCurrentActive) {
                    // Mark read right away when receiver is viewing this thread
                    lastMarkedRead.current[threadKey] = 0;
                    markRead(newMsg.listing_id, newMsg.sender_id);
                  } else {
                    qc.setQueryData<UnreadOut>(["chat-unread"], (old) => {
                      const convs = old?.conversations ? [...old.conversations] : [];
                      const idx = convs.findIndex(
                        (c) => c.listing_id === newMsg.listing_id && c.peer_id === newMsg.sender_id,
                      );
                      const existing = idx >= 0 ? convs[idx] : undefined;
                      if (existing) {
                        convs[idx] = { ...existing, unread: existing.unread + 1 };
                      } else {
                        convs.push({
                          listing_id: newMsg.listing_id,
                          peer_id: newMsg.sender_id,
                          unread: 1,
                        });
                      }
                      return {
                        total: (old?.total ?? 0) + 1,
                        conversations: convs,
                      };
                    });

                    toast.info(`New message from ${newMsg.sender_name}`, {
                      description: newMsg.body,
                      duration: 4500,
                    });
                  }
                }
              }
              break;
            }
            case "message.ack": {
              const ackMsg = data.message as ApiMessage;
              const clientId = data.client_id as string | undefined;
              if (ackMsg && ackMsg.id) {
                qc.setQueryData<ApiMessage[]>(["messages"], (old) =>
                  upsertMessage(old, ackMsg, clientId),
                );
              }
              break;
            }
            case "error": {
              const refId = typeof data.ref === "string" ? data.ref : null;
              if (refId && isOptimisticId(refId)) {
                qc.setQueryData<ApiMessage[]>(["messages"], (old = []) =>
                  old.filter((m) => m.id !== refId),
                );
                toast.error(String(data.message || "Could not send message"));
              }
              break;
            }
            case "read": {
              const listingId = String(data.listing_id);
              const readerId = String(data.reader_id);
              const peerId = String(data.peer_id);
              const readAt = String(data.read_at);

              if (readerId === user.id) {
                qc.setQueryData<UnreadOut>(["chat-unread"], (old) => {
                  if (!old) return old;
                  const nextConvs = old.conversations.filter(
                    (c) => !(c.listing_id === listingId && c.peer_id === peerId),
                  );
                  return {
                    total: nextConvs.reduce((acc, c) => acc + c.unread, 0),
                    conversations: nextConvs,
                  };
                });
              } else {
                // Peer read my messages -> store seen watermark keyed by listing|reader
                setLastSeenWatermarks((prev) => ({
                  ...prev,
                  [`${listingId}|${readerId}`]: readAt,
                }));
              }
              break;
            }
            case "typing": {
              const key = `${data.listing_id}|${data.user_id}`;
              const isTyping = Boolean(data.is_typing);
              setTypingState((prev) => ({
                ...prev,
                [key]: isTyping,
              }));
              if (typingTimers.current[key]) clearTimeout(typingTimers.current[key]);
              if (isTyping) {
                typingTimers.current[key] = setTimeout(() => {
                  setTypingState((prev) => ({ ...prev, [key]: false }));
                }, 3500);
              }
              break;
            }
            case "presence": {
              setPresenceState((prev) => ({
                ...prev,
                [data.user_id]: Boolean(data.online),
              }));
              break;
            }
            case "presence.state": {
              if (data.users && typeof data.users === "object") {
                const next: PresenceState = {};
                for (const [uid, info] of Object.entries(data.users)) {
                  next[uid] = Boolean((info as { online?: boolean }).online);
                }
                setPresenceState((prev) => ({ ...prev, ...next }));
              }
              break;
            }
            default:
              break;
          }
        } catch {
          // ignore non-json frames
        }
      };

      ws.onclose = (ev) => {
        isReadyRef.current = false;
        setIsConnected(false);
        if (pingTimer.current) clearInterval(pingTimer.current);
        if (pongWatchdog.current) {
          clearTimeout(pongWatchdog.current);
          pongWatchdog.current = null;
        }
        if (isDestroyed) return;

        // If access token expired (4401), refresh token before reconnecting
        const delay = Math.min(8000, 600 * Math.pow(1.6, reconnectAttempt));
        reconnectAttempt += 1;

        reconnectTimer.current = setTimeout(
          async () => {
            if (isDestroyed) return;
            if (ev.code === 4401) {
              await refreshTokens();
            }
            connect();
          },
          ev.code === 4401 ? 300 : delay,
        );
      };

      ws.onerror = () => {
        ws.close();
      };
    };

    connect();

    // Wake immediately when mobile browser/PWA returns to foreground or network recovers
    const onWake = () => {
      if (isDestroyed) return;
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      const ws = wsRef.current;
      if (!ws || ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING) {
        if (reconnectTimer.current) clearTimeout(reconnectTimer.current);
        reconnectAttempt = 0;
        connect();
      } else if (ws.readyState === WebSocket.OPEN) {
        sendPingWithWatchdog(ws);
      }
    };

    if (typeof window !== "undefined") {
      window.addEventListener("online", onWake);
      document.addEventListener("visibilitychange", onWake);
    }

    const activeTypingTimers = typingTimers.current;

    return () => {
      isDestroyed = true;
      isReadyRef.current = false;
      if (typeof window !== "undefined") {
        window.removeEventListener("online", onWake);
        document.removeEventListener("visibilitychange", onWake);
      }
      if (pingTimer.current) clearInterval(pingTimer.current);
      if (pongWatchdog.current) clearTimeout(pongWatchdog.current);
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current);
      Object.values(activeTypingTimers).forEach(clearTimeout);
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
    };
  }, [user?.id, qc, markRead]);

  // When active conversation changes, watch presence & mark read
  useEffect(() => {
    if (activeThread.with && isConnected) {
      watchPresence([activeThread.with]);
      if (activeThread.listing) {
        markRead(activeThread.listing, activeThread.with);
      }
    }
  }, [activeThread.listing, activeThread.with, isConnected, watchPresence, markRead]);

  return {
    isConnected,
    typingState,
    presenceState,
    arrivedMsgIds,
    arrivedThreadKeys,
    lastSeenWatermarks,
    sendChatMessage,
    startTyping,
    stopTyping,
    markRead,
    watchPresence,
    setActiveThread,
    seedSeenWatermark,
  };
}

/** Keeps ONE persistent WebSocket connection open across all authenticated pages. */
export function ChatSocketProvider({ children }: { children: ReactNode }) {
  const apiValue = useChatSocketInternal();
  return createElement(ChatSocketContext.Provider, { value: apiValue }, children);
}

export function useChatSocket(activeListing?: string, activeWith?: string) {
  const ctx = useContext(ChatSocketContext);
  useEffect(() => {
    if (!ctx) return;
    ctx.setActiveThread(activeListing, activeWith);
    return () => {
      ctx.setActiveThread(undefined, undefined);
    };
  }, [ctx, activeListing, activeWith]);

  if (!ctx) {
    throw new Error("useChatSocket must be used inside ChatSocketProvider");
  }
  return ctx;
}
