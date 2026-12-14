// Real-time events (API.md, "Real-time events"): a starter, copy it into your client. No dependency beyond the
// generated types. Events are hints to refetch, never data: the app works the same without them.
import type { components } from "./schema";

export type StreamMessage = components["schemas"]["StreamMessage"];
export type DomainEvent = Extract<StreamMessage, { id: string; refetch_within_ms: number }>;
/** Send it with every request the user did not cause: refetches events ask for, pollers, the refresh for a stream */
export const BACKGROUND = { "X-Activity": "background" } as const;

export type Refetch = (run: () => void) => void;

/**
 * What a refresh for the stream came to: true, new tokens; false, the session is over (stop); { retryAfterMs }, the
 * refresh did not (visibly) happen and may be tried again after at least that long. `maybeRotated` marks an answer
 * after which the server may have rotated the tokens all the same (a 502 / 503 / 504 after a late commit, a request
 * that threw): the old refresh token then works only for the grace window, so the stream tries again only within
 * REFRESH_RETRY_WINDOW_MS of the first such failure and stops after it. A 429 (nginx) did not rotate anything: it
 * keeps retrying. A refresh that throws (a network error) counts as { retryAfterMs: 0, maybeRotated: true }. Never
 * answer false for a 429: the stream would stop for good although the session lives.
 */
export type RefreshOutcome = boolean | { retryAfterMs: number; maybeRotated?: boolean };

/** Inside security.refresh_reuse_grace_seconds (30 s): a retry later than this may end the session (refresh_token_reused) */
export const REFRESH_RETRY_WINDOW_MS = 25_000;

/** Milliseconds of a Retry-After in seconds, 0 without one */
export const retryAfterMs = (response: Response): number => {
  const seconds = Number(response.headers.get("Retry-After"));
  return seconds > 0 ? seconds * 1000 : 0;
};

/**
 * RefreshOutcome of an answer to POST /api/v1/auth/refresh: 2xx true; 429 (nginx's limit: nothing was done, the
 * refresh token is still the current one) a retry after Retry-After; 5xx a retry too, but `maybeRotated`: the API may
 * have committed the rotation before the answer was lost; any other answer (401 and the other refusals of the API) false.
 */
export function refreshOutcome(response: Response): RefreshOutcome {
  if (response.ok) return true;
  if (response.status === 429) return { retryAfterMs: retryAfterMs(response) };
  if (response.status >= 500) return { retryAfterMs: retryAfterMs(response), maybeRotated: true };
  return false;
}

export interface EventsOptions {
  url: string;                                        // the stream's path, e.g. "/api/v1/events/stream"
  token: () => string | null;                         // the current access token
  refresh: () => Promise<RefreshOutcome>;             // refresh with BACKGROUND (single-flight); see RefreshOutcome
  onEvent: (event: DomainEvent, refetch: Refetch) => void;
  onReload: (refetch: Refetch) => void;               // refetch everything on screen
  onRightsChanged: (refetch: Refetch) => void;        // reread GET /auth/me: the menu and the buttons
  onStop?: (why: string) => void;
  // for tests and special hosts
  fetch?: typeof fetch;
  random?: () => number;
  protocol?: () => string | undefined;
  hidden?: () => boolean;
  onVisible?: (run: () => void) => void;
  now?: () => number;
}
export interface SseBlock { id?: string; event?: string; data?: string; retry?: number }

/** WHATWG server-sent events: blocks end at an empty line, a chunk may end in the middle of a line */
export class SseParser {
  private rest = "";
  private block: SseBlock = {};
  private data: string[] = [];
  push(text: string): SseBlock[] {
    const out: SseBlock[] = [];
    const lines = (this.rest + text).split(/\r\n|\r|\n/);
    this.rest = lines.pop() ?? "";
    for (const line of lines) {
      if (line === "") {
        if (this.data.length) this.block.data = this.data.join("\n");
        if (Object.keys(this.block).length) out.push(this.block);
        this.block = {};
        this.data = [];
        continue;
      }
      if (line.startsWith(":")) continue;
      const colon = line.indexOf(":");
      const name = colon < 0 ? line : line.slice(0, colon);
      let value = colon < 0 ? "" : line.slice(colon + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (name === "data") this.data.push(value);
      else if (name === "event") this.block.event = value;
      else if (name === "id" && !value.includes("\0")) this.block.id = value;
      else if (name === "retry" && /^\d+$/.test(value)) this.block.retry = Number(value);
    }
    return out;
  }
}

const FIRST_ANSWER_MS = 120_000;   // nginx delays connects under load
const SILENCE_MS = 65_000;         // three heartbeats and a little
const SEEN_MAX = 2000;

export function startEvents(o: EventsOptions): { stop: () => void } {
  const doFetch = o.fetch ?? fetch;
  const random = o.random ?? Math.random;
  const now = o.now ?? Date.now;
  const hidden = o.hidden ?? (() => document.hidden);
  const protocol = o.protocol ?? (() => (performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined)?.nextHopProtocol);
  let position: string | null = null;      // per tab, per login, in memory: never in localStorage
  let retry = 3000;
  let failures = 0;
  let uncertainSince: number | null = null;   // the first refresh failure after which the tokens may have rotated
  let stopped = false;
  let controller: AbortController | null = null;
  const seen = new Set<string>();
  const stale = new Set<() => void>();

  const stop = (why: string) => { if (!stopped) { stopped = true; controller?.abort(); o.onStop?.(why); } };
  const spread = (within: number): Refetch => (run) => {
    if (hidden()) { stale.add(run); return; }
    setTimeout(run, random() * within);
  };
  o.onVisible?.(() => { const runs = [...stale]; stale.clear(); runs.forEach((run) => run()); });
  // On HTTP/1.1 a browser holds 6 connections per server: at 6 tabs every request of the app would hang
  if (protocol() !== "h2") { stop("not_http2"); return { stop: () => stop("stopped") }; }

  const later = (ms: number, run: () => void = connect) => { if (!stopped) setTimeout(run, ms); };
  const delayOf = (atLeast: number) => Math.max(atLeast, retry + random() * (Math.min(60_000, retry * 2 ** failures) - retry));
  const backoff = (atLeast = 0, run: () => void = connect) => {
    failures += 1;
    later(delayOf(atLeast), run);
  };
  // A refresh failure after which the server may have rotated the tokens (5xx, a throw): the old refresh token is
  // forgiven for security.refresh_reuse_grace_seconds (30 s) only; a retry after that ends the session of every tab.
  // So retry inside REFRESH_RETRY_WINDOW_MS of the first failure (the back-off capped to fit), then stop.
  const retryRefresh = (atLeast: number, maybeRotated: boolean): void => {
    if (maybeRotated && uncertainSince === null) uncertainSince = now();
    if (uncertainSince === null) { backoff(atLeast, refreshThenConnect); return; }
    const remaining = REFRESH_RETRY_WINDOW_MS - (now() - uncertainSince);
    if (remaining <= 0 || atLeast > remaining) { stop("refresh_failed"); return; }
    failures += 1;
    later(Math.min(delayOf(atLeast), remaining), refreshThenConnect);
  };
  // close token_expired: refresh, then reconnect with the position. A refresh refused for now (429, 5xx, a network
  // error) is tried again, at least after its Retry-After: only a session that is over stops the stream; after a
  // failure that may have rotated the tokens only inside REFRESH_RETRY_WINDOW_MS
  const refreshThenConnect = (): void => {
    if (stopped) return;
    o.refresh().then(
      (outcome) => {
        if (outcome === true) { uncertainSince = null; later(0); }
        else if (outcome === false) stop("session_ended");
        else retryRefresh(outcome.retryAfterMs, outcome.maybeRotated === true);
      },
      () => retryRefresh(0, true),
    );
  };

  function handle(block: SseBlock): "go" | "end" {
    if (block.id !== undefined) position = block.id;             // the heartbeat's too
    if (!block.data) { if (block.retry !== undefined) retry = block.retry; return "go"; }
    const message = JSON.parse(block.data) as StreamMessage;
    // The retry of a close block is for that one reconnect: it never replaces the back-off base (the retry of the
    // stream's other blocks), or after a lifetime a dead server would be tried again at 1 to 3 s, not 3 to 15 s
    const closeRetry = message.type === "close" ? block.retry : undefined;
    if (block.retry !== undefined && message.type !== "close") retry = block.retry;
    switch (message.type) {
      case "ready": case "heartbeat": return "go";
      case "reload": o.onReload(spread(message.refetch_within_ms)); return "go";
      case "rights_changed": o.onRightsChanged(spread(message.refetch_within_ms)); return "go";   // no id: never skipped
      case "close":
        if (message.data.reason === "session_ended") stop("session_ended");
        else if (message.data.reason === "token_expired") refreshThenConnect();
        else later(closeRetry ?? retry);                         // restart, lifetime: the retry it carried, this time only
        return "end";
      default:
        if (seen.has(message.id)) return "go";                   // at least once: a repeat is skipped
        seen.add(message.id);
        if (seen.size > SEEN_MAX) seen.delete(seen.values().next().value as string);
        o.onEvent(message, spread(message.refetch_within_ms));
        return "go";
    }
  }

  async function connect(): Promise<void> {
    if (stopped) return;
    controller = new AbortController();
    const current = controller;
    let watchdog = setTimeout(() => current.abort(), FIRST_ANSWER_MS);
    const headers: Record<string, string> = { Accept: "text/event-stream", Authorization: `Bearer ${o.token() ?? ""}` };
    if (position !== null) headers["Last-Event-ID"] = position;
    try {
      const response = await doFetch(o.url, { headers, signal: current.signal, cache: "no-store" });
      clearTimeout(watchdog);
      if (response.status === 204) { stop("events_off"); return; }
      if (response.status === 401) { stop("unauthorized"); return; }   // never reconnect on a 401
      // 503 event_stream_capacity carries Retry-After (longer while the server's hub is down): wait that long
      if (response.status !== 200 || !response.body) { backoff(retryAfterMs(response)); return; }
      failures = 0;
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      const parser = new SseParser();
      for (;;) {
        clearTimeout(watchdog);
        watchdog = setTimeout(() => current.abort(), SILENCE_MS);
        const { value, done } = await reader.read();
        if (done) break;
        for (const block of parser.push(value)) if (handle(block) === "end") { clearTimeout(watchdog); current.abort(); return; }
      }
      clearTimeout(watchdog);
      later(retry);                    // the stream may end at any time: reconnect with the position after retry
    } catch {
      clearTimeout(watchdog);
      if (!stopped) backoff();                                   // network error or watchdog
    }
  }

  void connect();
  return { stop: () => stop("stopped") };
}
