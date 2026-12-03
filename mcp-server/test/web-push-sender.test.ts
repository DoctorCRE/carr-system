import assert from "node:assert/strict";
import { generateKeyPairSync, randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import pg from "pg";
import { deliverDocSkillPush } from "../src/web-push-doc-skill.ts";
import { drainPushOutbox, WebPushOutbox, wakePushOutbox } from "../src/web-push-outbox.ts";
import { submitPush } from "../src/web-push-sender.ts";

const vapid = generateKeyPairSync("ec", { namedCurve: "prime256v1" });
const jwk = vapid.privateKey.export({ format: "jwk" });
const device = generateKeyPairSync("ec", { namedCurve: "prime256v1" }).publicKey.export({ format: "jwk" });
function point(key: JsonWebKey) {
  return Buffer.concat([
    Buffer.from([4]),
    Buffer.from(key.x ?? "", "base64url"),
    Buffer.from(key.y ?? "", "base64url"),
  ]).toString("base64url");
}
const keys = { publicKey: point(jwk), privateKey: jwk.d ?? "", subject: "mailto:push@example.invalid" };
const delivery = {
  endpoint: "https://web.push.apple.com/synthetic",
  p256dh: point(device),
  auth: randomBytes(16).toString("base64url"),
  notification_id: "20000000-0000-4000-8000-000000000001",
  target_ref: "al1_synthetic",
  ttl: 60,
};
const senderConfig = {
  DATABASE_URL_WRITER: "invalid-fixture-dsn",
  WEB_PUSH_ENABLED: "true",
  VAPID_PUBLIC_KEY: keys.publicKey,
  WEB_PUSH_VAPID_PRIVATE_KEY: keys.privateKey,
  WEB_PUSH_VAPID_SUBJECT: keys.subject,
};
const docEvent = {
  partner: "joe",
  event_key: delivery.notification_id,
  kind: "doc_skill_question",
  title: "A test question",
  open_url: "/doc-chats",
};

test("controlled HTTP outcomes use bounded encrypted requests and no delivery claim", async () => {
  for (const [status, outcome] of [
    [201, "provider_accepted"],
    [400, "failed"],
    [401, "auth"],
    [403, "auth"],
    [404, "gone"],
    [410, "gone"],
    [429, "retry"],
    [500, "retry"],
    [302, "failed"],
  ] as const) {
    const result = await submitPush(delivery, keys, 100, async (url, init) => {
      assert.equal(url, delivery.endpoint);
      assert.equal(init?.redirect, "error");
      assert.ok(init?.signal);
      assert.ok(init?.body instanceof Uint8Array);
      assert.equal(new Headers(init?.headers).get("content-encoding"), "aes128gcm");
      assert.ok(!Buffer.from(init.body).includes(Buffer.from("al1_synthetic")));
      return new Response(null, { status, headers: { "Retry-After": "300" } });
    });
    assert.equal(result.outcome, outcome);
    assert.equal(result.retry_after, 300);
  }
});
test("connection loss and timeout stay unknown", async () => {
  assert.equal(
    (
      await submitPush(delivery, keys, 50, async () => {
        throw new TypeError("connection lost");
      })
    ).outcome,
    "unknown",
  );
  assert.equal(
    (
      await submitPush(
        delivery,
        keys,
        10,
        async (_url, init) =>
          new Promise((_resolve, reject) =>
            init?.signal?.addEventListener("abort", () => reject(new Error("timeout"))),
          ),
      )
    ).outcome,
    "unknown",
  );
});
test("untrusted destinations never reach fetch", async () => {
  for (const endpoint of [
    "http://127.0.0.1/x",
    "https://web.push.apple.com:444/x",
    "https://web.push.apple.com@evil.invalid/x",
  ])
    assert.equal(
      (
        await submitPush({ ...delivery, endpoint }, keys, 100, async () => {
          throw new Error("must not fetch");
        })
      ).outcome,
      "failed",
    );
});
test("database failure and disabled scheduler submit nothing", async () => {
  let sends = 0;
  await assert.rejects(
    drainPushOutbox(
      {
        query: async () => {
          throw new Error("database unavailable");
        },
      },
      keys,
      async () => {
        sends++;
        return new Response(null, { status: 201 });
      },
    ),
  );
  wakePushOutbox(
    {
      DATABASE_URL_WRITER: "invalid-fixture-dsn",
      WEB_PUSH_OUTBOX: {
        getByName() {
          assert.fail("disabled outbox");
        },
      },
    },
    {
      waitUntil() {
        assert.fail("disabled outbox");
      },
    },
  );
  assert.equal(sends, 0);
});

function alarmStorage() {
  let alarm: number | null = null;
  return {
    get time() {
      return alarm;
    },
    async setAlarm(time: number) {
      alarm = time;
    },
    async deleteAlarm() {
      alarm = null;
    },
  };
}

function outboxRequest(action: "wake" | "reconcile") {
  return new Request(`https://web-push.internal/${action}`, { method: "POST" });
}

test("committed admission starts a drain in waitUntil and alarms honor the stored retry time", async (t) => {
  let now = 1_800_000_000_000;
  let dueAt: number | null = null;
  const alarm = alarmStorage();
  t.mock.method(Date, "now", () => now);
  const client = new pg.Client();
  const outcomes: string[] = [];
  t.mock.method(client, "query", async (query: string | { values: [string, string] }) => {
    if (typeof query === "string") return { rows: [] };
    const [op, input] = query.values;
    if (op === "policy") return { rows: [{ result: { batch_size: 4, request_ms: 1500, run_ms: 15000 } }] };
    if (op === "claim") {
      const claim = dueAt !== null && dueAt <= now ? { state: "submitting", id: "row", attempt_id: "attempt" } : null;
      return { rows: [{ result: claim }] };
    }
    if (op === "preflight") return { rows: [{ result: delivery }] };
    if (op === "settle") {
      const { outcome, retry_after } = JSON.parse(input);
      outcomes.push(outcome);
      dueAt = outcome === "retry" ? now + retry_after * 1000 : null;
      return { rows: [{ result: { state: outcome } }] };
    }
    assert.equal(op, "next_due");
    return { rows: [{ result: dueAt }] };
  });
  const state = { storage: alarm };
  const sender = new WebPushOutbox(state, senderConfig, () =>
    drainPushOutbox(client, keys, async () => {
      assert.ok(alarm.time !== null, "an interrupted drain must leave a recovery alarm");
      return outcomes.length
        ? new Response(null, { status: 201 })
        : new Response(null, { status: 429, headers: { "Retry-After": "120" } });
    }),
  );
  const pending: Promise<unknown>[] = [];
  const admission = { ok: true as const, admitted: 1, notification_id: delivery.notification_id };
  const store = {
    query: async () => {
      dueAt = now;
      return { rows: [{ result: admission }] };
    },
  };
  assert.deepEqual(
    await deliverDocSkillPush(
      store,
      docEvent,
      {
        ...senderConfig,
        WEB_PUSH_OUTBOX: { getByName: () => ({ fetch: (request: Request) => sender.fetch(request) }) },
      },
      {
        waitUntil: (work: Promise<unknown>) => {
          pending.push(work);
        },
      },
    ),
    admission,
  );
  assert.equal(pending.length, 1);
  await Promise.all(pending);
  assert.deepEqual(outcomes, ["retry"]);
  assert.equal(alarm.time, now + 120000);

  now += 60000;
  await sender.fetch(outboxRequest("wake"));
  assert.deepEqual(outcomes, ["retry"]);
  assert.equal(alarm.time, now + 60000);

  now += 60000;
  await new WebPushOutbox(state, senderConfig, () =>
    drainPushOutbox(client, keys, async () => new Response(null, { status: 201 })),
  ).alarm();
  assert.deepEqual(outcomes, ["retry", "provider_accepted"]);
  assert.equal(alarm.time, null);
});

test("a safety tick schedules recovery when PostgreSQL is unavailable", async (t) => {
  t.mock.method(console, "error", () => {});
  let now = 1_800_000_000_000;
  t.mock.method(Date, "now", () => now);
  const storage = alarmStorage();
  const ctx = { storage };
  const env = { DATABASE_URL_WRITER: "invalid-fixture-dsn" };
  let calls = 0;
  const drain = async () => {
    calls++;
    if (calls === 1) throw new Error("database unavailable");
    if (calls === 2) return now + 120000;
    return null;
  };
  await new WebPushOutbox(ctx, env, drain).fetch(outboxRequest("reconcile"));
  assert.equal(storage.time, now + 60000);

  now += 60000;
  await new WebPushOutbox(ctx, env, drain).alarm();
  assert.equal(storage.time, now + 120000);
  now += 120000;
  await new WebPushOutbox(ctx, env, drain).alarm();
  assert.equal(calls, 3);
  assert.equal(storage.time, null);
});

test("the five-minute tick drains a committed push after the immediate wake fails", async (t) => {
  const log = t.mock.method(console, "error", () => {});
  let now = 1_800_000_000_000;
  t.mock.method(Date, "now", () => now);
  const storage = alarmStorage();
  const ctx = { storage };
  let queued = false;
  let sends = 0;
  const drain = async () => {
    if (queued) {
      queued = false;
      sends++;
    }
    return null;
  };
  let rejectWake = false;
  const env = {
    ...senderConfig,
    WEB_PUSH_OUTBOX: {
      getByName: () => ({
        async fetch(request: Request) {
          if (rejectWake) {
            rejectWake = false;
            throw new Error("Durable Object request failed");
          }
          return new WebPushOutbox(ctx, senderConfig, drain).fetch(request);
        },
      }),
    },
  };
  const background: Promise<void>[] = [];
  const context = {
    waitUntil: (work: Promise<void>) => {
      background.push(work);
    },
  };
  const tick = async () => {
    wakePushOutbox(env, context, "reconcile");
    await Promise.all(background.splice(0));
  };

  await tick();
  assert.equal(storage.time, null);
  rejectWake = true;
  const admission = { ok: true as const, admitted: 1, notification_id: delivery.notification_id };
  const result = await deliverDocSkillPush(
    {
      async query() {
        queued = true;
        return { rows: [{ result: admission }] };
      },
    },
    docEvent,
    env,
    context,
  );
  await Promise.all(background.splice(0));
  assert.deepEqual(result, admission);
  assert.equal(log.mock.callCount(), 1);
  assert.equal(queued, true);
  assert.equal(sends, 0);
  assert.equal(storage.time, null);

  now += 300000;
  await tick();
  assert.equal(sends, 1);
  assert.equal(storage.time, null);
  now += 300000;
  await tick();
  assert.equal(sends, 1);
});

test("admission during a drain gets a follow-up even after an empty due-time read", async (t) => {
  const now = 1_800_000_000_000;
  t.mock.method(Date, "now", () => now);
  const storage = alarmStorage();
  const reading = Promise.withResolvers<void>();
  const release = Promise.withResolvers<void>();
  let calls = 0;
  const sender = new WebPushOutbox({ storage }, { DATABASE_URL_WRITER: "invalid-fixture-dsn" }, async () => {
    calls++;
    if (calls === 1) {
      reading.resolve();
      await release.promise;
    }
    return null;
  });
  const first = sender.fetch(outboxRequest("wake"));
  await reading.promise;
  const second = sender.fetch(outboxRequest("wake"));
  release.resolve();
  await Promise.all([first, second]);
  assert.equal(calls, 1);
  assert.equal(storage.time, now + 1000);
  await sender.alarm();
  assert.equal(calls, 2);
  assert.equal(storage.time, null);
});

test("Wrangler schedules deal watches every five minutes in both environments", () => {
  const config = readFileSync(new URL("../wrangler.toml", import.meta.url), "utf8");
  const triggers = config.slice(config.indexOf("[triggers]"));
  assert.match(triggers, /^\[triggers\]\s+crons = \["\*\/5 \* \* \* \*"\]/m);
  assert.match(triggers, /^\[env\.staging\.triggers\]\s+crons = \["\*\/5 \* \* \* \*"\]/m);
  assert.doesNotMatch(triggers, /"\* \* \* \* \*"/);
});
