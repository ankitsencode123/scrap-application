import { createFileRoute, Link, useNavigate } from "@tanstack/react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  ArrowLeft,
  Check,
  CheckCheck,
  Clock,
  Loader2,
  MessageCircle,
  Send,
  Volume2,
  VolumeX,
  WifiOff,
} from "lucide-react";
import { toast } from "sonner";
import { api, errorMessage, type ApiListing, type ApiMessage, type PublicProfile } from "@/lib/api";
import { useAuth } from "@/hooks/use-auth";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import {
  getStableMessageKey,
  isOptimisticId,
  mergeServerMessages,
  upsertMessage,
  useChatSocket,
  useUnreadChats,
} from "@/hooks/use-chat-socket";
import { UserAvatar } from "@/components/UserAvatar";
import { isChatSoundMuted, playChatChime, setChatSoundMuted } from "@/lib/sound";

type Search = { listing?: string | undefined; with?: string | undefined };

function formatMessageTime(iso?: string): string {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    const now = new Date();
    const isToday = d.toDateString() === now.toDateString();
    if (isToday) {
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    }
    const diffDays = Math.round((now.getTime() - d.getTime()) / (1000 * 3600 * 24));
    if (diffDays <= 6) {
      return d.toLocaleDateString([], { weekday: "short" });
    }
    return d.toLocaleDateString([], { month: "short", day: "numeric" });
  } catch {
    return "";
  }
}

function isSameDay(d1: Date, d2: Date) {
  return (
    d1.getFullYear() === d2.getFullYear() &&
    d1.getMonth() === d2.getMonth() &&
    d1.getDate() === d2.getDate()
  );
}

function formatDateSeparator(iso: string) {
  const d = new Date(iso);
  const now = new Date();
  if (isSameDay(d, now)) return "Today";
  const yesterday = new Date();
  yesterday.setDate(now.getDate() - 1);
  if (isSameDay(d, yesterday)) return "Yesterday";
  return d.toLocaleDateString([], { month: "short", day: "numeric" });
}

function useVisualViewportHeight() {
  const [viewportHeight, setViewportHeight] = useState<number | null>(null);

  useEffect(() => {
    if (typeof window === "undefined" || !window.visualViewport) return;

    const onResize = () => {
      if (window.visualViewport) {
        setViewportHeight(window.visualViewport.height);
      }
    };

    const vv = window.visualViewport;
    vv.addEventListener("resize", onResize);
    vv.addEventListener("scroll", onResize);
    onResize();

    return () => {
      vv.removeEventListener("resize", onResize);
      vv.removeEventListener("scroll", onResize);
    };
  }, []);

  return viewportHeight;
}

export const Route = createFileRoute("/_authenticated/chats")({
  validateSearch: (s: Record<string, unknown>): Search => ({
    listing: typeof s["listing"] === "string" ? s["listing"] : undefined,
    with: typeof s["with"] === "string" ? s["with"] : undefined,
  }),
  head: () => ({
    meta: [
      { title: "Chats — scrappe" },
      { name: "description", content: "Chat with sellers and collectors about scrap pickups." },
      { property: "og:title", content: "Chats — scrappe" },
      {
        property: "og:description",
        content: "Chat with sellers and collectors about scrap pickups.",
      },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary" },
    ],
  }),
  errorComponent: ({ error, reset }) => (
    <div className="flex min-h-[400px] flex-col items-center justify-center gap-4 rounded-3xl border bg-card p-8 text-center shadow-soft">
      <div className="grid size-14 place-items-center rounded-2xl bg-destructive/10 text-destructive">
        <WifiOff className="size-7" />
      </div>
      <div>
        <h2 className="text-lg font-bold text-foreground">Unable to load chats</h2>
        <p className="mt-1 text-sm text-muted-foreground max-w-sm">
          {error instanceof Error
            ? error.message
            : "Something went wrong loading your conversation."}
        </p>
      </div>
      <div className="flex items-center gap-2">
        <Button onClick={() => reset()} variant="default" size="sm">
          Try Again
        </Button>
        <Button
          onClick={() => {
            window.location.href = "/chats";
          }}
          variant="outline"
          size="sm"
        >
          Reset Chats
        </Button>
      </div>
    </div>
  ),
  component: ChatsPage,
});

function ChatsPage() {
  const { user } = useAuth();
  const qc = useQueryClient();
  const search = Route.useSearch();
  const navigate = useNavigate();

  // Real-time WebSocket with fast fallback polling ONLY when disconnected
  const [activeWithState, setActiveWithState] = useState(search.with);
  const [activeListingState, setActiveListingState] = useState(search.listing);
  const [filterUnreadOnly, setFilterUnreadOnly] = useState(false);

  useEffect(() => {
    setActiveWithState(search.with);
    setActiveListingState(search.listing);
  }, [search.with, search.listing]);

  const {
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
    seedSeenWatermark,
  } = useChatSocket(activeListingState, activeWithState);

  // Global unread counters across all threads
  const { data: unreadData } = useUnreadChats();

  const { data: rawMsgs = [], isLoading } = useQuery({
    queryKey: ["messages"],
    refetchInterval: isConnected ? 30000 : 3000,
    refetchOnWindowFocus: !isConnected,
    queryFn: async () => {
      const serverMsgs = await api<ApiMessage[]>("/messages").catch(() => null);
      const prev = qc.getQueryData<ApiMessage[]>(["messages"]);
      if (serverMsgs === null) return prev ?? [];
      return mergeServerMessages(prev, serverMsgs);
    },
  });

  // Direct single-shard hydration for the open thread (never suffers 6-shard scatter glitches, also seeds ✓✓ read watermark)
  useEffect(() => {
    if (!search.listing || !search.with || !user?.id) return;
    let cancelled = false;
    const listingId = search.listing;
    const peerId = search.with;
    api<{
      items: ApiMessage[];
      peer_last_read_at?: string | null;
    }>("/chat/history", {
      query: { listing_id: listingId, peer_id: peerId, limit: 100 },
    })
      .then((hist) => {
        if (cancelled || !hist) return;
        if (Array.isArray(hist.items) && hist.items.length > 0) {
          qc.setQueryData<ApiMessage[]>(["messages"], (prev) =>
            mergeServerMessages(prev, hist.items),
          );
        }
        if (hist.peer_last_read_at) {
          seedSeenWatermark(listingId, peerId, hist.peer_last_read_at);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [search.listing, search.with, user?.id, qc, seedSeenWatermark]);

  const msgs = useMemo(() => {
    return Array.isArray(rawMsgs)
      ? rawMsgs.filter((m): m is ApiMessage => Boolean(m && typeof m === "object" && m.id))
      : [];
  }, [rawMsgs]);

  // User's own listings as fallback to initiate thread if listing is not yet specified
  const { data: myListingsRaw } = useQuery({
    queryKey: ["my-listings-for-chat"],
    enabled: Boolean(search.with && !search.listing),
    queryFn: () =>
      api<{ items?: ApiListing[] } | ApiListing[]>("/listings", {
        query: { tab: "mine", limit: 30 },
      }).catch(() => []),
  });

  const myListings = useMemo(() => {
    if (!myListingsRaw) return [];
    if (Array.isArray(myListingsRaw)) return myListingsRaw;
    if (Array.isArray(myListingsRaw.items)) return myListingsRaw.items;
    return [];
  }, [myListingsRaw]);

  // If search.listing is specified without search.with, fetch listing to resolve the other party (seller vs collector)
  const { data: routeListing } = useQuery({
    queryKey: ["chatListingRoute", search.listing],
    enabled: Boolean(search.listing && !search.with),
    queryFn: () => api<ApiListing>(`/listings/${search.listing}`).catch(() => null),
  });

  const threads = useMemo(() => {
    const m = new Map<string, { listing: string; with: string; last: ApiMessage; count: number }>();
    for (const x of msgs) {
      if (!x) continue;
      const other = x.sender_id === user?.id ? x.recipient_id : x.sender_id;
      if (!other) continue;
      const lId = x.listing_id || "general";
      const key = `${lId}|${other}`;
      const existing = m.get(key);
      m.set(key, {
        listing: lId,
        with: other,
        last: x,
        count: (existing?.count ?? 0) + 1,
      });
    }
    if (search.listing && search.with && !m.has(`${search.listing}|${search.with}`)) {
      m.set(`${search.listing}|${search.with}`, {
        listing: search.listing,
        with: search.with,
        last: undefined as never,
        count: 0,
      });
    }
    return [...m.values()].sort((a, b) =>
      (b.last?.created_at ?? "9").localeCompare(a.last?.created_at ?? "9"),
    );
  }, [msgs, user?.id, search.listing, search.with]);

  // Names / titles come with the messages; a brand-new thread (no messages yet) is looked up directly.
  const names = new Map<string, string>();
  const titles = new Map<string, string>();
  for (const x of msgs) {
    if (!x) continue;
    if (x.sender_id && x.sender_name) names.set(x.sender_id, x.sender_name);
    if (x.recipient_id && x.recipient_name) names.set(x.recipient_id, x.recipient_name);
    if (x.listing_id && x.listing_title) titles.set(x.listing_id, x.listing_title);
  }
  const newThread = Boolean(search.listing && search.with && !titles.has(search.listing));
  const { data: newPerson } = useQuery({
    queryKey: ["chatPerson", search.with],
    enabled: Boolean(newThread && search.with && !names.has(search.with)),
    queryFn: () => api<PublicProfile>(`/users/${search.with}`).catch(() => null),
  });
  const { data: newListing } = useQuery({
    queryKey: ["chatListing", search.listing],
    enabled: Boolean(newThread && search.listing),
    queryFn: () => api<ApiListing>(`/listings/${search.listing}`).catch(() => null),
  });
  const name = (id: string) =>
    names.get(id) ?? (id === search.with ? newPerson?.display_name : undefined) ?? "User";
  const title = (id: string) =>
    titles.get(id) ??
    (id === search.listing ? newListing?.title : undefined) ??
    (id === search.listing && routeListing ? routeListing.title : undefined) ??
    "Listing";

  const open = Boolean(search.listing && search.with);
  const convo = msgs.filter(
    (m) =>
      m &&
      m.listing_id === search.listing &&
      (m.sender_id === search.with || m.recipient_id === search.with),
  );

  const activeTypingKey = `${search.listing}|${search.with}`;
  const isPeerTyping = Boolean(typingState[activeTypingKey]);
  const isPeerOnline = Boolean(search.with && presenceState[search.with]);

  // Auto-resolve single parameter searches to immediately open the specific chat thread
  useEffect(() => {
    if (search.listing && !search.with) {
      const match = msgs.find((m) => m && m.listing_id === search.listing);
      if (match) {
        const other = match.sender_id === user?.id ? match.recipient_id : match.sender_id;
        if (other) {
          navigate({
            to: "/chats",
            search: { listing: search.listing, with: other },
            replace: true,
          });
          return;
        }
      }
      if (routeListing && user?.id) {
        const peer =
          routeListing.seller?.id === user.id
            ? routeListing.collector?.id
            : routeListing.seller?.id;
        if (peer) {
          navigate({
            to: "/chats",
            search: { listing: search.listing, with: peer },
            replace: true,
          });
        }
      }
    } else if (search.with && !search.listing) {
      const match = msgs.find(
        (m) => m && (m.sender_id === search.with || m.recipient_id === search.with),
      );
      if (match) {
        navigate({
          to: "/chats",
          search: { listing: match.listing_id, with: search.with },
          replace: true,
        });
      } else if (myListings[0]?.id) {
        // Fallback to seller's active or first listing
        navigate({
          to: "/chats",
          search: { listing: myListings[0]!.id, with: search.with },
          replace: true,
        });
      }
    }
  }, [search.listing, search.with, msgs, myListings, routeListing, user?.id, navigate]);

  const totalUnreadCount = unreadData?.total ?? 0;

  // Filter threads if user clicks "Unread only"
  const visibleThreads = useMemo(() => {
    if (!filterUnreadOnly) return threads;
    return threads.filter((t) => {
      const unreadItem = unreadData?.conversations?.find(
        (c) => c.listing_id === t.listing && c.peer_id === t.with,
      );
      return (unreadItem?.unread ?? 0) > 0;
    });
  }, [threads, filterUnreadOnly, unreadData]);

  const handleMarkRead = useCallback(() => {
    if (search.listing && search.with) {
      markRead(search.listing, search.with);
    }
  }, [search.listing, search.with, markRead]);

  if (!user) {
    return (
      <div className="flex min-h-[350px] items-center justify-center">
        <Loader2 className="size-6 animate-spin text-primary" />
      </div>
    );
  }

  const viewportHeight = useVisualViewportHeight();

  return (
    <div
      className={cn(
        "w-full transition-all duration-150",
        open
          ? "fixed inset-x-0 top-16 bottom-0 z-30 flex flex-col bg-card md:static md:inset-auto md:h-[calc(100dvh-7rem)] md:grid md:grid-cols-[330px_1fr] md:gap-4 md:bg-transparent"
          : "h-[calc(100dvh-4rem-4.5rem)] flex flex-col md:h-[calc(100dvh-7rem)] md:grid md:grid-cols-[330px_1fr] md:gap-4",
      )}
      style={
        open && viewportHeight && typeof window !== "undefined" && window.innerWidth < 768
          ? { height: `${viewportHeight - 64}px` }
          : undefined
      }
    >
      {/* -------------------- SIDEBAR: THREADS & MESSAGE COUNTS -------------------- */}
      <aside
        className={cn(
          "flex flex-col overflow-hidden bg-card md:rounded-3xl md:border md:shadow-soft",
          open ? "hidden md:flex" : "h-full w-full",
        )}
      >
        {/* Header & Connection status */}
        <div className="flex items-center justify-between border-b p-4 pb-3">
          <div className="flex items-center gap-2">
            <h1 className="text-xl font-extrabold flex items-center gap-2">
              Chats
              {totalUnreadCount > 0 && (
                <span className="flex size-5 items-center justify-center rounded-full bg-emerald-600 text-[11px] font-bold text-white shadow-sm ring-2 ring-emerald-500/30 animate-pulse">
                  {totalUnreadCount > 99 ? "99+" : totalUnreadCount}
                </span>
              )}
            </h1>
            {isConnected ? (
              <span className="flex items-center gap-1 text-[11px] font-medium text-emerald-600 bg-emerald-50 px-2 py-0.5 rounded-full dark:bg-emerald-950/40 dark:text-emerald-400">
                <span className="size-1.5 rounded-full bg-emerald-500 animate-pulse" />
                Live
              </span>
            ) : (
              <span className="flex items-center gap-1 text-[11px] text-muted-foreground bg-muted px-2 py-0.5 rounded-full">
                <WifiOff className="size-3" />
                Connecting…
              </span>
            )}
          </div>
          {isLoading && <Loader2 className="size-4 animate-spin text-muted-foreground" />}
        </div>

        {/* Filter bar: All vs Unread */}
        {threads.length > 0 && (
          <div className="flex items-center gap-1.5 border-b bg-muted/30 px-3 py-2 text-xs">
            <button
              type="button"
              onClick={() => setFilterUnreadOnly(false)}
              className={cn(
                "rounded-full px-3 py-1 font-semibold transition",
                !filterUnreadOnly
                  ? "bg-primary text-primary-foreground shadow-sm"
                  : "text-muted-foreground hover:bg-muted hover:text-foreground",
              )}
            >
              All ({threads.length})
            </button>
            <button
              type="button"
              onClick={() => setFilterUnreadOnly(true)}
              className={cn(
                "flex items-center gap-1 rounded-full px-3 py-1 font-semibold transition",
                filterUnreadOnly
                  ? "bg-primary text-primary-foreground shadow-sm"
                  : "text-muted-foreground hover:bg-muted hover:text-foreground",
              )}
            >
              Unread
              {totalUnreadCount > 0 && (
                <span
                  className={cn(
                    "flex size-4 items-center justify-center rounded-full text-[10px] font-bold",
                    filterUnreadOnly ? "bg-white text-primary" : "bg-emerald-600 text-white",
                  )}
                >
                  {totalUnreadCount}
                </span>
              )}
            </button>
          </div>
        )}

        {/* Thread list with side count badges & arrival pulse highlights */}
        <div className="flex-1 overflow-y-auto divide-y">
          {isLoading && threads.length === 0 ? (
            <div className="space-y-3 p-4">
              <div className="flex items-center gap-2 text-xs text-muted-foreground">
                <Loader2 className="size-4 animate-spin text-primary" />
                <span>Loading conversations…</span>
              </div>
              {[1, 2, 3].map((i) => (
                <div key={i} className="animate-pulse space-y-2 rounded-xl bg-muted/40 p-3">
                  <div className="h-4 w-1/3 rounded bg-muted" />
                  <div className="h-3 w-1/2 rounded bg-muted" />
                </div>
              ))}
            </div>
          ) : visibleThreads.length === 0 ? (
            <div className="p-8 text-center text-sm text-muted-foreground">
              <MessageCircle className="mx-auto mb-2 size-8 opacity-30" />
              {filterUnreadOnly
                ? "No unread messages."
                : "No chats yet. Open a listing and tap “Chat”."}
            </div>
          ) : (
            visibleThreads.map((t) => {
              const isOnline = Boolean(presenceState[t.with]);
              const isTyping = Boolean(typingState[`${t.listing}|${t.with}`]);
              const isSelected = t.listing === search.listing && t.with === search.with;

              // Find side count of unread messages for this specific thread
              const unreadInfo = unreadData?.conversations?.find(
                (c) => c.listing_id === t.listing && c.peer_id === t.with,
              );
              const unreadCount = unreadInfo?.unread ?? 0;
              const hasUnread = unreadCount > 0;

              // Visual highlight for incoming messages on this thread
              const isRecentlyArrived = arrivedThreadKeys.has(`${t.listing}|${t.with}`);

              return (
                <Link
                  key={t.listing + t.with}
                  to="/chats"
                  search={{ listing: t.listing, with: t.with }}
                  className={cn(
                    "flex items-center gap-3 px-4 py-3.5 transition relative",
                    isSelected ? "bg-primary-soft/60" : "hover:bg-secondary/60",
                    hasUnread &&
                      !isSelected &&
                      "border-l-4 border-l-emerald-600 bg-emerald-50/40 dark:bg-emerald-950/20",
                    isRecentlyArrived &&
                      "ring-2 ring-emerald-500 bg-emerald-500/15 animate-pulse shadow-md",
                  )}
                >
                  {/* User Avatar with presence badge */}
                  <div className="relative shrink-0">
                    <UserAvatar
                      name={name(t.with)}
                      className="size-11 ring-1 ring-border shadow-sm"
                    />
                    <span
                      className={cn(
                        "absolute bottom-0 right-0 size-3 rounded-full ring-2 ring-card shrink-0",
                        isOnline ? "bg-emerald-500" : "bg-muted-foreground/30",
                      )}
                      title={isOnline ? "Online" : "Offline"}
                    />
                  </div>

                  {/* Info & Last snippet */}
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center justify-between gap-1 mb-0.5">
                      <p
                        className={cn(
                          "truncate text-sm",
                          hasUnread
                            ? "font-bold text-foreground"
                            : "font-semibold text-foreground/90",
                        )}
                      >
                        {name(t.with)}
                      </p>
                      {t.last?.created_at && (
                        <span
                          className={cn(
                            "text-[11px] shrink-0",
                            hasUnread
                              ? "font-bold text-emerald-600 dark:text-emerald-400"
                              : "text-muted-foreground",
                          )}
                        >
                          {formatMessageTime(t.last.created_at)}
                        </span>
                      )}
                    </div>

                    <p className="truncate text-xs text-muted-foreground font-medium mb-1">
                      {title(t.listing)}
                    </p>

                    <div className="flex items-center justify-between gap-2">
                      <p
                        className={cn(
                          "truncate text-xs",
                          hasUnread ? "font-semibold text-foreground" : "text-muted-foreground",
                        )}
                      >
                        {isTyping ? (
                          <span className="text-primary italic font-medium flex items-center gap-1">
                            typing…
                          </span>
                        ) : (
                          t.last?.body || "No messages yet"
                        )}
                      </p>

                      {/* SIDE COUNT BADGE */}
                      {unreadCount > 0 && (
                        <span className="flex size-5 shrink-0 items-center justify-center rounded-full bg-emerald-600 text-[10px] font-extrabold text-white shadow-sm ring-2 ring-emerald-600/30 animate-in zoom-in-75">
                          {unreadCount > 99 ? "99+" : unreadCount}
                        </span>
                      )}
                    </div>
                  </div>
                </Link>
              );
            })
          )}
        </div>
      </aside>

      {/* -------------------- MAIN: ACTIVE CHAT THREAD -------------------- */}
      <section
        className={cn(
          "flex min-h-0 flex-col bg-card overflow-hidden md:rounded-3xl md:border md:shadow-soft",
          !open ? "hidden md:flex" : "h-full w-full",
        )}
      >
        {open ? (
          <Thread
            listing={search.listing!}
            other={search.with!}
            peerName={name(search.with!)}
            peerAvatar={newPerson?.avatar_url || null}
            listingTitle={title(search.listing!)}
            msgs={convo}
            loadingMsgs={isLoading}
            me={user?.id ?? ""}
            isPeerOnline={isPeerOnline}
            isPeerTyping={isPeerTyping}
            arrivedMsgIds={arrivedMsgIds}
            lastSeenWatermarks={lastSeenWatermarks}
            onSendMessage={sendChatMessage}
            onStartTyping={startTyping}
            onStopTyping={stopTyping}
            onMarkRead={handleMarkRead}
            onBack={() => navigate({ to: "/chats", search: {} })}
          />
        ) : (
          <div className="m-auto flex flex-col items-center justify-center gap-3 p-6 text-center text-muted-foreground">
            <div className="grid size-16 place-items-center rounded-3xl bg-primary-soft text-primary shadow-soft">
              <MessageCircle className="size-8" />
            </div>
            <div>
              <h3 className="text-base font-bold text-foreground">Select a Conversation</h3>
              <p className="text-xs text-muted-foreground max-w-xs mt-1">
                Choose a pickup chat from the left or open any scrap listing to contact the seller
                or collector.
              </p>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}

function Thread({
  listing,
  other,
  peerName,
  peerAvatar,
  listingTitle,
  msgs,
  loadingMsgs,
  me,
  isPeerOnline,
  isPeerTyping,
  arrivedMsgIds,
  lastSeenWatermarks,
  onSendMessage,
  onStartTyping,
  onStopTyping,
  onMarkRead,
  onBack,
}: {
  listing: string;
  other: string;
  peerName: string;
  peerAvatar?: string | null;
  listingTitle: string;
  me: string;
  msgs: ApiMessage[];
  loadingMsgs?: boolean;
  isPeerOnline?: boolean;
  isPeerTyping?: boolean;
  arrivedMsgIds: Set<string>;
  lastSeenWatermarks: Record<string, string>;
  onSendMessage: (
    listingId: string,
    recipientId: string,
    body: string,
    clientId: string,
  ) => boolean;
  onStartTyping: (listingId: string, recipientId: string) => void;
  onStopTyping: (listingId: string, recipientId: string) => void;
  onMarkRead: () => void;
  onBack: () => void;
}) {
  const qc = useQueryClient();
  const [text, setText] = useState("");
  const end = useRef<HTMLDivElement>(null);
  const scrollContainer = useRef<HTMLDivElement>(null);
  const typingTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const [isMuted, setIsMuted] = useState(isChatSoundMuted());
  const [showScrollDown, setShowScrollDown] = useState(false);
  const isScrolledUpRef = useRef(false);

  const onMarkReadRef = useRef(onMarkRead);
  onMarkReadRef.current = onMarkRead;

  const prevConvoKey = useRef("");
  const prevMsgLength = useRef(0);

  // Mark read once when conversation opens or when new messages arrive
  useEffect(() => {
    const convoKey = `${listing}|${other}`;
    const switchedConvo = convoKey !== prevConvoKey.current;
    if (switchedConvo || msgs.length !== prevMsgLength.current) {
      prevConvoKey.current = convoKey;
      prevMsgLength.current = msgs.length;
      onMarkReadRef.current();
    }
    if (switchedConvo) {
      isScrolledUpRef.current = false;
      setShowScrollDown(false);
      requestAnimationFrame(() => end.current?.scrollIntoView({ behavior: "auto" }));
    }
  }, [listing, other, msgs.length]);

  // Handle auto-scroll & scroll-down indicator
  const scrollToBottom = (smooth = true) => {
    end.current?.scrollIntoView({ behavior: smooth ? "smooth" : "auto" });
  };

  useEffect(() => {
    const last = msgs[msgs.length - 1];
    const isMine = last?.sender_id === me;
    if (isMine || !isScrolledUpRef.current) {
      requestAnimationFrame(() => scrollToBottom(true));
    }
  }, [msgs.length, isPeerTyping, me]);

  const handleScroll = () => {
    if (!scrollContainer.current) return;
    const { scrollTop, scrollHeight, clientHeight } = scrollContainer.current;
    const isUp = scrollHeight - scrollTop - clientHeight > 120;
    isScrolledUpRef.current = isUp;
    setShowScrollDown(isUp);
  };

  const toggleSound = () => {
    const next = !isMuted;
    setIsMuted(next);
    setChatSoundMuted(next);
    if (!next) {
      playChatChime();
      toast.success("Chat sounds enabled");
    } else {
      toast.info("Chat sounds muted");
    }
  };

  const handleChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const val = e.target.value;
    setText(val);
    if (val.trim()) {
      onStartTyping(listing, other);
      if (typingTimer.current) clearTimeout(typingTimer.current);
      typingTimer.current = setTimeout(() => {
        onStopTyping(listing, other);
      }, 1500);
    } else {
      if (typingTimer.current) clearTimeout(typingTimer.current);
      onStopTyping(listing, other);
    }
  };

  const sendViaRestFallback = async (clientId: string, body: string) => {
    const res = await api<ApiMessage>("/messages", {
      method: "POST",
      body: { listing_id: listing, recipient_id: other, body },
    });
    qc.setQueryData<ApiMessage[]>(["messages"], (old) => upsertMessage(old, res, clientId));
  };

  const send = async () => {
    const body = text.trim();
    if (!body) return;

    // 1. Immediately clear input & cancel typing timer
    setText("");
    if (typingTimer.current) clearTimeout(typingTimer.current);
    onStopTyping(listing, other);

    // 2. Create optimistic message & inject instantly into cache (0ms latency!)
    const clientId = `c-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    const optimisticMsg: ApiMessage = {
      id: clientId,
      listing_id: listing,
      listing_title: listingTitle,
      sender_id: me,
      sender_name: "You",
      recipient_id: other,
      recipient_name: peerName,
      body,
      created_at: new Date().toISOString(),
    };

    isScrolledUpRef.current = false;
    setShowScrollDown(false);
    qc.setQueryData<ApiMessage[]>(["messages"], (old) => upsertMessage(old, optimisticMsg));
    requestAnimationFrame(() => scrollToBottom(true));

    // 3. Send via WebSocket (with silent half-open fallback) or REST API
    try {
      const sentViaWs = onSendMessage(listing, other, body, clientId);
      if (!sentViaWs) {
        await sendViaRestFallback(clientId, body);
      } else {
        // Safety net: if WS frame wasn't acked within 10s (e.g. half-open mobile socket), retry over REST
        setTimeout(() => {
          const current = qc.getQueryData<ApiMessage[]>(["messages"]) ?? [];
          if (current.some((m) => m.id === clientId)) {
            sendViaRestFallback(clientId, body).catch(() => {
              toast.error("Slow connection — still syncing your message…");
            });
          }
        }, 10000);
      }
    } catch (err) {
      // Revert optimistic message only on explicit immediate send rejection
      qc.setQueryData<ApiMessage[]>(["messages"], (old = []) =>
        old.filter((m) => m.id !== clientId),
      );
      setText(body);
      toast.error(errorMessage(err));
    }
  };

  const peerSeenWatermark = lastSeenWatermarks[`${listing}|${other}`];

  return (
    <>
      {/* -------------------- THREAD HEADER -------------------- */}
      <div className="sticky top-0 z-20 flex items-center justify-between border-b px-3.5 py-2.5 bg-card/95 backdrop-blur shrink-0">
        <div className="flex items-center gap-2.5 min-w-0">
          <Button
            variant="ghost"
            size="icon"
            className="md:hidden size-9 shrink-0 -ml-1 text-muted-foreground hover:text-foreground"
            onClick={onBack}
          >
            <ArrowLeft className="size-5" />
          </Button>
          <UserAvatar
            src={peerAvatar ?? null}
            name={peerName}
            className="size-10 shrink-0 ring-1 ring-border shadow-sm"
            previewable={true}
          />
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="font-bold text-sm truncate">{peerName}</span>
              <span
                className={cn(
                  "size-2 rounded-full shrink-0",
                  isPeerOnline ? "bg-emerald-500 animate-pulse" : "bg-muted-foreground/30",
                )}
                title={isPeerOnline ? "Online" : "Offline"}
              />
              <span className="text-[11px] text-muted-foreground font-medium">
                {isPeerOnline ? "Active now" : "Offline"}
              </span>
            </div>
            {listing &&
            listing !== "undefined" &&
            listing !== "general" &&
            listing.trim() !== "" ? (
              <Link
                to="/listings/$id"
                params={{ id: listing }}
                className="truncate block text-xs text-primary font-medium hover:underline"
              >
                📦 {listingTitle || "Listing"}
              </Link>
            ) : (
              <span className="truncate block text-xs text-muted-foreground font-medium">
                💬 {listingTitle || "Direct Conversation"}
              </span>
            )}
          </div>
        </div>

        {/* Audio notification mute toggle button */}
        <div className="flex items-center gap-1">
          <Button
            variant="ghost"
            size="icon"
            onClick={toggleSound}
            className="size-9 rounded-full text-muted-foreground hover:text-foreground"
            title={isMuted ? "Unmute chat chime" : "Mute chat chime"}
          >
            {isMuted ? (
              <VolumeX className="size-4" />
            ) : (
              <Volume2 className="size-4 text-emerald-600" />
            )}
          </Button>
        </div>
      </div>

      {/* -------------------- MESSAGE BUBBLE AREA WITH HIGHLIGHTS -------------------- */}
      <div
        ref={scrollContainer}
        onScroll={handleScroll}
        className="flex-1 min-h-0 space-y-1.5 overflow-y-auto overscroll-contain p-3.5 relative bg-muted/15 dark:bg-background"
      >
        {loadingMsgs && msgs.length === 0 ? (
          <div className="flex h-full flex-col items-center justify-center gap-2 text-muted-foreground">
            <Loader2 className="size-6 animate-spin text-primary" />
            <span className="text-xs">Loading conversation…</span>
          </div>
        ) : msgs.length === 0 ? (
          <div className="flex h-full flex-col items-center justify-center text-center p-6 gap-2">
            <div className="grid size-12 place-items-center rounded-2xl bg-muted text-muted-foreground">
              <MessageCircle className="size-6" />
            </div>
            <p className="text-sm font-semibold text-foreground">No messages yet</p>
            <p className="text-xs text-muted-foreground max-w-xs">
              Say hello and negotiate pickup price, timing, or scrap sorting details!
            </p>
          </div>
        ) : (
          msgs.map((m, idx) => {
            const isMe = m.sender_id === me;
            const isPending = isMe && isOptimisticId(m.id);
            const isArrived = arrivedMsgIds.has(m.id);

            const prev = idx > 0 ? msgs[idx - 1] : null;
            const showDate = !prev || !isSameDay(new Date(prev.created_at), new Date(m.created_at));

            // Calculate seen status for sender messages
            const isSeen =
              isMe &&
              !isPending &&
              peerSeenWatermark &&
              new Date(peerSeenWatermark).getTime() >= new Date(m.created_at).getTime();

            return (
              <div key={getStableMessageKey(m.id)} className="space-y-1.5">
                {showDate && (
                  <div className="flex justify-center my-2">
                    <span className="rounded-full bg-card/90 px-3 py-0.5 text-[11px] font-semibold text-muted-foreground shadow-xs border border-border/50 select-none">
                      {formatDateSeparator(m.created_at)}
                    </span>
                  </div>
                )}

                <div
                  className={cn(
                    "relative max-w-[85%] sm:max-w-[72%] rounded-2xl px-3 py-1.5 text-[13.5px] transition-all duration-200",
                    isMe
                      ? "ml-auto bg-primary text-primary-foreground rounded-tr-xs shadow-xs"
                      : "mr-auto bg-card text-foreground rounded-tl-xs border border-border/70 shadow-xs",
                    isPending && "opacity-90",
                    isArrived &&
                      !isMe &&
                      "ring-1 ring-emerald-500/70 bg-emerald-50/70 dark:bg-emerald-950/40 animate-in fade-in zoom-in-[0.98] duration-300",
                  )}
                >
                  <div className="flex flex-wrap items-baseline justify-between gap-x-2.5 gap-y-0.5">
                    <span className="whitespace-pre-wrap break-words leading-relaxed font-normal">
                      {isArrived && !isMe && (
                        <span className="inline-block text-[10px] font-bold text-emerald-600 dark:text-emerald-400 mr-1 select-none">
                          ● NEW
                        </span>
                      )}
                      {m.body}
                    </span>

                    <span
                      className={cn(
                        "ml-auto inline-flex items-center gap-1 text-[10px] font-medium tabular-nums select-none self-end shrink-0 pt-0.5",
                        isMe ? "text-primary-foreground/75" : "text-muted-foreground/80",
                      )}
                    >
                      <span>
                        {new Date(m.created_at).toLocaleTimeString([], {
                          hour: "2-digit",
                          minute: "2-digit",
                        })}
                      </span>

                      {/* Sending / Delivered / Seen checkmarks for sender */}
                      {isMe && (
                        <span
                          title={
                            isPending ? "Sending…" : isSeen ? "Seen by recipient" : "Delivered"
                          }
                          className="inline-flex"
                        >
                          {isPending ? (
                            <Clock className="size-3 opacity-65" />
                          ) : isSeen ? (
                            <CheckCheck className="size-3.5 text-emerald-300" />
                          ) : (
                            <Check className="size-3.5 opacity-80" />
                          )}
                        </span>
                      )}
                    </span>
                  </div>
                </div>
              </div>
            );
          })
        )}

        {/* Typing indicator */}
        {isPeerTyping && (
          <div className="flex items-center gap-1.5 text-xs text-muted-foreground px-3 py-1.5 rounded-2xl bg-card border border-border/60 shadow-xs w-fit animate-in fade-in">
            <span className="size-1.5 rounded-full bg-emerald-500 animate-bounce [animation-delay:-0.3s]" />
            <span className="size-1.5 rounded-full bg-emerald-500 animate-bounce [animation-delay:-0.15s]" />
            <span className="size-1.5 rounded-full bg-emerald-500 animate-bounce" />
            <span className="ml-1 text-[11px] font-medium">{peerName} is typing…</span>
          </div>
        )}
        <div ref={end} />

        {/* Scroll-to-bottom floating button when scrolled up */}
        {showScrollDown && (
          <button
            type="button"
            onClick={() => scrollToBottom(true)}
            className="sticky bottom-2 left-1/2 -translate-x-1/2 flex items-center gap-1.5 rounded-full bg-primary px-3 py-1.5 text-xs font-semibold text-primary-foreground shadow-lift hover:opacity-90 transition animate-in zoom-in-75"
          >
            <ArrowDown className="size-3.5" />
            <span>Latest messages</span>
          </button>
        )}
      </div>

      {/* -------------------- MESSAGE INPUT FORM -------------------- */}
      <form
        className="sticky bottom-0 z-20 flex items-center gap-2 border-t p-2.5 bg-card shrink-0 pb-[max(0.625rem,env(safe-area-inset-bottom))]"
        onSubmit={(e) => {
          e.preventDefault();
          send();
        }}
      >
        <Input
          value={text}
          onChange={handleChange}
          onFocus={() => {
            if (typeof window !== "undefined") {
              window.scrollTo(0, 0);
              setTimeout(() => scrollToBottom(true), 150);
            }
          }}
          onBlur={() => {
            if (typingTimer.current) clearTimeout(typingTimer.current);
            onStopTyping(listing, other);
          }}
          placeholder={`Message ${peerName}…`}
          className="rounded-full px-4 h-11 bg-muted/40 focus-visible:bg-background text-base md:text-sm shadow-none"
          autoFocus
        />
        <Button
          type="submit"
          size="icon"
          disabled={!text.trim()}
          className="size-11 rounded-full shrink-0 shadow-soft bg-primary text-primary-foreground hover:brightness-105 transition"
        >
          <Send className="size-4" />
        </Button>
      </form>
    </>
  );
}
