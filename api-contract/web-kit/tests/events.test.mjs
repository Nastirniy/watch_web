// The events starter against a fake server: node --test api-contract/web-kit/tests/ (Node 22.18+ runs the .ts file
// directly: its types are only stripped)
import { test } from "node:test";
import assert from "node:assert/strict";
import { SseParser, refreshOutcome, startEvents } from "../src/api/events.ts";

const encoder = new TextEncoder();
const sse = (id, type, extra = {}, more = "") => `id: ${id}\n${more}event: ${type}\ndata: ${JSON.stringify({ type, ...extra })}\n\n`;
const event = (id, position, type = "move.changed") =>
  sse(position, type, { id: String(id), v: 1, occurred_at: "2026-11-22T10:00:00Z", data: {}, refetch_within_ms: 0 });

/** A server: each connect takes the next answer, a status or a list of chunks (the stream then ends) */
function server(answers) {
  const requests = [];
  const fetch = async (url, init) => {
    requests.push({ url, headers: init.headers, at: Date.now() });
    const answer = answers.shift() ?? 503;
    if (typeof answer === "number") return new Response(answer === 204 ? null : "x", { status: answer });
    if (!Array.isArray(answer)) return new Response("x", answer);         // { status, headers }
    const body = new ReadableStream({
      start(controller) { for (const chunk of answer) controller.enqueue(encoder.encode(chunk)); controller.close(); },
    });
    return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
  };
  return { fetch, requests };
}

function start(fetch, overrides = {}) {
  const seen = { events: [], reloads: 0, rights: 0, stops: [], refreshes: 0 };
  const handle = startEvents({
    url: "/stream", token: () => "t", fetch, random: () => 0, protocol: () => "h2", hidden: () => false,
    refresh: async () => { seen.refreshes += 1; return true; },
    onEvent: (message, refetch) => refetch(() => seen.events.push(message.id)),
    onReload: (refetch) => refetch(() => { seen.reloads += 1; }),
    onRightsChanged: (refetch) => refetch(() => { seen.rights += 1; }),
    onStop: (why) => seen.stops.push(why),
    ...overrides,
  });
  return { seen, handle };
}

const until = async (condition, ms = 2000) => {
  const deadline = Date.now() + ms;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error("timed out");
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
};

test("the parser follows WHATWG: split chunks, CRLF, comments, several data lines, id and retry rules", () => {
  const parser = new SseParser();
  assert.deepEqual(parser.push("id: 7\r\nevent: x\ndata: a"), []);
  assert.deepEqual(parser.push("\ndata: b\n: a comment\nretry: 1x\n\n"), [{ id: "7", event: "x", data: "a\nb" }]);
  assert.deepEqual(parser.push("id: a\0b\nretry: 250\ndata:c\n\n"), [{ retry: 250, data: "c" }]);
});

test("only on HTTP/2", async () => {
  const { fetch, requests } = server([]);
  const { seen } = start(fetch, { protocol: () => "http/1.1" });
  assert.deepEqual(seen.stops, ["not_http2"]);
  assert.equal(requests.length, 0);
});

test("204 and 401 stop for good", async () => {
  for (const [status, why] of [[204, "events_off"], [401, "unauthorized"]]) {
    const { fetch, requests } = server([status]);
    const { seen } = start(fetch);
    await until(() => seen.stops.length === 1);
    assert.deepEqual(seen.stops, [why]);
    await new Promise((resolve) => setTimeout(resolve, 50));
    assert.equal(requests.length, 1, "no reconnect");
  }
});

test("events once, the position of every block, sent back on reconnect", async () => {
  const { fetch, requests } = server([
    [sse(1, "ready", {}, "retry: 10\n"), event(41, 2), event(41, 2), sse(3, "heartbeat")],
    [sse(3, "ready"), event(42, 4)],
  ]);
  const { seen, handle } = start(fetch);
  await until(() => seen.events.length === 2);
  assert.deepEqual(seen.events, ["41", "42"]);
  assert.equal(requests[0].headers["Last-Event-ID"], undefined);
  assert.equal(requests[1].headers["Last-Event-ID"], "3", "the heartbeat moved the position");
  assert.equal(requests[1].headers.Authorization, "Bearer t");
  handle.stop();
});

test("every domain event type reaches onEvent with its data", async () => {
  const mismatch = sse(3, "security.certificate_mismatch", {
    id: "43", v: 1, occurred_at: "2026-11-22T10:00:00Z", scope: { kind: "root" },
    data: { audit_log_id: 12, session_user_id: 5 }, refetch_within_ms: 0,
  });
  const { fetch } = server([[sse(1, "ready"), event(41, 2, "scope.changed"), mismatch]]);
  const received = [];
  const { handle } = start(fetch, { onEvent: (message) => received.push([message.type, message.data]) });
  await until(() => received.length === 2);
  assert.deepEqual(received, [["scope.changed", {}],
    ["security.certificate_mismatch", { audit_log_id: 12, session_user_id: 5 }]]);
  handle.stop();
});

test("the administration events reach onEvent with their ids, a scope only where there is a place", async () => {
  const admin = (id, position, type, data, scope) => sse(position, type, {
    id: String(id), v: 1, occurred_at: "2026-11-22T10:00:00Z", ...(scope ? { scope } : {}), data, refetch_within_ms: 0,
  });
  const { fetch } = server([[
    sse(1, "ready"),
    admin(50, 2, "user.changed", { subject_user_id: 5 }, { kind: "post", id: 7 }),
    admin(51, 3, "certificate.changed", { subject_user_id: 5, certificate_id: 9 }, { kind: "post", id: 7 }),
    admin(52, 4, "session.changed", { subject_user_id: 5 }, { kind: "root" }),
    admin(53, 5, "role.changed", { role_id: 3 }),
    admin(54, 6, "dictionary.changed", { dictionary: "guides" }),
  ]]);
  const received = [];
  const { handle } = start(fetch, { onEvent: (message) => received.push([message.type, message.data, message.scope]) });
  await until(() => received.length === 5);
  assert.deepEqual(received, [
    ["user.changed", { subject_user_id: 5 }, { kind: "post", id: 7 }],
    ["certificate.changed", { subject_user_id: 5, certificate_id: 9 }, { kind: "post", id: 7 }],
    ["session.changed", { subject_user_id: 5 }, { kind: "root" }],
    ["role.changed", { role_id: 3 }, undefined],
    ["dictionary.changed", { dictionary: "guides" }, undefined],
  ]);
  handle.stop();
});

test("the events of the work screens reach onEvent with their ids and their post", async () => {
  const data = (id, position, type, payload) => sse(position, type, {
    id: String(id), v: 1, occurred_at: "2026-11-23T10:00:00Z", scope: { kind: "post", id: 7 }, data: payload,
    refetch_within_ms: 0,
  });
  const { fetch } = server([[
    sse(1, "ready"),
    data(60, 2, "observation.changed", { observation_id: 4, observation_change: "created" }),
    data(61, 3, "media.changed", { media_id: 9, observation_id: 4, media_change: "processed" }),
  ]]);
  const received = [];
  const { handle } = start(fetch, { onEvent: (message) => received.push([message.type, message.data, message.scope]) });
  await until(() => received.length === 2);
  assert.deepEqual(received, [
    ["observation.changed", { observation_id: 4, observation_change: "created" }, { kind: "post", id: 7 }],
    ["media.changed", { media_id: 9, observation_id: 4, media_change: "processed" }, { kind: "post", id: 7 }],
  ]);
  handle.stop();
});

test("a reload refetches what is on screen", async () => {
  const { fetch } = server([[sse(1, "ready"), sse(1, "reload", { refetch_within_ms: 0 })]]);
  const { seen, handle } = start(fetch);
  await until(() => seen.reloads === 1);
  handle.stop();
});

test("rights_changed rereads the user's own rights, each time, after the wait it carries", async () => {
  const { fetch } = server([[sse(1, "ready"), sse(2, "rights_changed", { refetch_within_ms: 40 }),
    sse(3, "rights_changed", { refetch_within_ms: 40 })]]);
  const { seen, handle } = start(fetch, { random: () => 0.5 });   // 20 ms
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal(seen.rights, 0, "never at once");
  await until(() => seen.rights === 2);
  assert.deepEqual(seen.events, [], "no domain event");
  assert.equal(seen.reloads, 0);
  handle.stop();
});

test("close: token_expired refreshes and reconnects, session_ended stops", async () => {
  const { fetch, requests } = server([
    [sse(1, "ready"), sse(1, "close", { data: { reason: "token_expired" } })],
    [sse(1, "ready"), sse(1, "close", { data: { reason: "session_ended" } })],
  ]);
  const { seen } = start(fetch);
  await until(() => seen.stops.length === 1);
  assert.equal(seen.refreshes, 1);
  assert.equal(requests.length, 2);
  assert.deepEqual(seen.stops, ["session_ended"]);
});

test("close lifetime: reconnects after the retry it carried, with the position of the close block", async () => {
  const { fetch, requests } = server([
    [sse(1, "ready"), event(50, 2), sse(3, "close", { data: { reason: "lifetime" } }, "retry: 20\n")],
    [sse(5, "ready"), event(51, 5)],
  ]);
  const { seen, handle } = start(fetch);
  await until(() => seen.events.length === 2);
  assert.deepEqual(seen.events, ["50", "51"]);
  assert.equal(requests[1].headers["Last-Event-ID"], "3", "the position of the close block");
  assert.ok(requests[1].at - requests[0].at >= 15, "after its retry");
  assert.equal(seen.refreshes, 0, "no refresh: the token still works");
  assert.deepEqual(seen.stops, []);
  handle.stop();
});

test("a stream that ends without a close reconnects with its position after retry", async () => {
  const { fetch, requests } = server([[sse(1, "ready", {}, "retry: 10\n"), event(60, 4)], [sse(4, "ready"), event(61, 6)]]);
  const { seen, handle } = start(fetch);
  await until(() => seen.events.length === 2);
  assert.equal(requests[1].headers["Last-Event-ID"], "4");
  handle.stop();
});

test("a refresh refused with 429 is tried again after its Retry-After, never a stop", async () => {
  const outcomes = [{ retryAfterMs: 200 }, { retryAfterMs: 0 }, true];
  const at = [];
  const { fetch, requests } = server([
    [sse(1, "ready", {}, "retry: 10\n"), sse(2, "close", { data: { reason: "token_expired" } })],
    [sse(2, "ready"), event(70, 3)],
  ]);
  const { seen, handle } = start(fetch, { refresh: async () => { at.push(Date.now()); return outcomes.shift(); } });
  await until(() => seen.events.length === 1, 3000);
  assert.equal(at.length, 3, "refreshed until it worked");
  assert.ok(at[1] - at[0] >= 190, `waited ${at[1] - at[0]} ms, not its Retry-After`);
  assert.equal(requests.length, 2, "no connect with the old token meanwhile");
  assert.equal(requests[1].headers["Last-Event-ID"], "2");
  assert.deepEqual(seen.stops, []);
  handle.stop();
});

test("a refresh that throws (a network error) is tried again", async () => {
  let calls = 0;
  const { fetch, requests } = server([
    [sse(1, "ready", {}, "retry: 10\n"), sse(2, "close", { data: { reason: "token_expired" } })],
    [sse(2, "ready"), event(80, 3)],
  ]);
  const refresh = async () => { calls += 1; if (calls === 1) throw new TypeError("network"); return true; };
  const { seen, handle } = start(fetch, { refresh });
  await until(() => seen.events.length === 1);
  assert.equal(calls, 2);
  assert.equal(requests.length, 2);
  assert.deepEqual(seen.stops, []);
  handle.stop();
});

test("a refresh that may have rotated the tokens (5xx, a throw) is retried only within 25 s of the first failure", async () => {
  let clock = 1_000_000;
  let calls = 0;
  const { fetch, requests } = server([[sse(1, "ready", {}, "retry: 10\n"), sse(2, "close", { data: { reason: "token_expired" } })]]);
  const refresh = async () => {
    calls += 1;
    clock += 10_000;
    if (calls % 2 === 0) throw new TypeError("network");
    return { retryAfterMs: 0, maybeRotated: true };
  };
  const { seen } = start(fetch, { refresh, now: () => clock });
  await until(() => seen.stops.length === 1);
  assert.equal(calls, 4, "retried at 0, 10 and 20 s after the first failure, the failure at 30 s is past the window");
  assert.deepEqual(seen.stops, ["refresh_failed"]);
  assert.equal(requests.length, 1, "no connect with the old token");
});

test("a 429 refresh keeps retrying however long it takes (nothing was rotated)", async () => {
  let clock = 0;
  let calls = 0;
  const { fetch } = server([
    [sse(1, "ready", {}, "retry: 5\n"), sse(2, "close", { data: { reason: "token_expired" } })],
    [sse(2, "ready"), event(90, 3)],
  ]);
  const refresh = async () => { calls += 1; clock += 20_000; return calls < 5 ? { retryAfterMs: 0 } : true; };
  const { seen, handle } = start(fetch, { refresh, now: () => clock });
  await until(() => seen.events.length === 1);
  assert.equal(calls, 5);
  assert.deepEqual(seen.stops, []);
  handle.stop();
});

test("the retry of close lifetime is for that reconnect only: the back-off base stays", async () => {
  const { fetch, requests } = server([
    [sse(1, "ready", {}, "retry: 80\n"), sse(2, "close", { data: { reason: "lifetime" } }, "retry: 5\n")],
    503,
    503,
  ]);
  const { handle } = start(fetch);
  await until(() => requests.length === 3);
  assert.ok(requests[1].at - requests[0].at < 60, "the close block's own retry for the first reconnect");
  assert.ok(requests[2].at - requests[1].at >= 70, `backed off ${requests[2].at - requests[1].at} ms from the base 80, not from 5`);
  handle.stop();
});

test("refreshOutcome: 2xx true, 429 and 5xx a retry after Retry-After (5xx maybe rotated), anything else false", () => {
  assert.equal(refreshOutcome(new Response("{}", { status: 200 })), true);
  assert.equal(refreshOutcome(new Response("x", { status: 401 })), false);
  assert.equal(refreshOutcome(new Response("x", { status: 422 })), false);
  assert.deepEqual(refreshOutcome(new Response("x", { status: 429, headers: { "Retry-After": "2" } })), { retryAfterMs: 2000 });
  assert.deepEqual(refreshOutcome(new Response("x", { status: 503 })), { retryAfterMs: 0, maybeRotated: true });
  assert.deepEqual(refreshOutcome(new Response("x", { status: 502 })), { retryAfterMs: 0, maybeRotated: true });
});

test("503 backs off and tries again", async () => {
  const { fetch, requests } = server([[sse(1, "ready", {}, "retry: 10\n")], 503, [sse(1, "ready"), event(7, 2)]]);
  const { seen, handle } = start(fetch);
  await until(() => seen.events.length === 1);
  assert.equal(requests.length, 3);
  handle.stop();
});

test("503 with Retry-After waits at least that long", async () => {
  const { fetch, requests } = server([[sse(1, "ready", {}, "retry: 10\n")], { status: 503, headers: { "Retry-After": "1" } },
    [sse(1, "ready"), event(8, 2)]]);
  const { seen, handle } = start(fetch);
  await until(() => seen.events.length === 1, 3000);
  assert.ok(requests[2].at - requests[1].at >= 950, `waited ${requests[2].at - requests[1].at} ms, not retry (10 ms)`);
  handle.stop();
});

test("a hidden tab marks itself stale and refetches when it is shown", async () => {
  let visible = () => {};
  let hidden = true;
  const { fetch } = server([[sse(1, "ready"), event(5, 2)]]);
  const { seen, handle } = start(fetch, { hidden: () => hidden, onVisible: (run) => { visible = run; } });
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.deepEqual(seen.events, []);
  hidden = false;
  visible();
  assert.deepEqual(seen.events, ["5"]);
  handle.stop();
});
