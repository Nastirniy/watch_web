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
 * refresh did not happen and may be tried again after at least that long (a 429 from nginx, a 502 / 503 / 504, the
 * API's 503 database_busy). A refresh that throws (a network error) counts as { retryAfterMs: 0 }. Never answer false
 * for a 429: the stream would stop for good although the session lives.
 */
export type RefreshOutcome = boolean | { retryAfterMs: number };

/** Milliseconds of a Retry-After in seconds, 0 without one */
export const retryAfterMs = (response: Response): number => {
  const seconds = Number(response.headers.get("Retry-After"));
  return seconds > 0 ? seconds * 1000 : 0;
};

/**
 * RefreshOutcome of an answer to POST /api/v1/auth/refresh: 2xx true; 429 and 5xx (nginx or the API, nothing was
 * done and the refresh token is still the current one) a retry after Retry-After; any other answer (401 and the other
 * refusals of the API) false.
 */
export function refreshOutcome(response: Response): RefreshOutcome {
  if (response.ok) return true;
  if (response.status === 429 || response.status >= 500) return { retryAfterMs: retryAfterMs(response) };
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
  const hidden = o.hidden ?? (() => document.hidden);
  const protocol = o.protocol ?? (() => (performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined)?.nextHopProtocol);
  let position: string | null = null;      // per tab, per login, in memory: never in localStorage
  let retry = 3000;
  let failures = 0;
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
  const backoff = (atLeast = 0, run: () => void = connect) => {
    failures += 1;
    later(Math.max(atLeast, retry + random() * (Math.min(60_000, retry * 2 ** failures) - retry)), run);
  };
  // close token_expired: refresh, then reconnect with the position. A refresh refused for now (429, 5xx, a network
  // error) is tried again with the back-off, at least its Retry-After: only a session that is over stops the stream
  const refreshThenConnect = (): void => {
    if (stopped) return;
    o.refresh().then(
      (outcome) => {
        if (outcome === true) later(0);
        else if (outcome === false) stop("session_ended");
        else backoff(outcome.retryAfterMs, refreshThenConnect);
      },
      () => backoff(0, refreshThenConnect),
    );
  };

  function handle(block: SseBlock): "go" | "end" {
    if (block.id !== undefined) position = block.id;             // the heartbeat's too
    if (block.retry !== undefined) retry = block.retry;
    if (!block.data) return "go";
    const message = JSON.parse(block.data) as StreamMessage;
    switch (message.type) {
      case "ready": case "heartbeat": return "go";
      case "reload": o.onReload(spread(message.refetch_within_ms)); return "go";
      case "rights_changed": o.onRightsChanged(spread(message.refetch_within_ms)); return "go";   // no id: never skipped
      case "close":
        if (message.data.reason === "session_ended") stop("session_ended");
        else if (message.data.reason === "token_expired") refreshThenConnect();
        else later(retry);                                       // restart, lifetime: the retry it carried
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
