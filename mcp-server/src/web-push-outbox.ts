// Drain durable push attempts under generation fences and bounded runtime policy.
import type { PoolClient } from "@neondatabase/serverless";
import { Pool } from "@neondatabase/serverless";
import "./postgres.ts";
import type { PushDelivery, PushKeys } from "./web-push-sender.ts";
import { submitPush } from "./web-push-sender.ts";

type Environment = {
  DATABASE_URL_WRITER: string;
  WEB_PUSH_ENABLED?: string;
  VAPID_PUBLIC_KEY?: string;
  WEB_PUSH_VAPID_PRIVATE_KEY?: string;
  WEB_PUSH_VAPID_SUBJECT?: string;
};
export type WakeEnvironment = Environment & {
  WEB_PUSH_OUTBOX: { getByName(name: string): { fetch(request: Request): Promise<Response> } };
};
export type WakeContext = { waitUntil(promise: Promise<void>): void };
type OutboxStorage = {
  setAlarm(time: number): Promise<void>;
  deleteAlarm(): Promise<void>;
  get(key: string): Promise<unknown>;
  put(key: string, value: unknown): Promise<void>;
};
const RECOVERY_MS = 60000;
const NEXT_BATCH_MS = 1000;

type Policy = { batch_size: number; request_ms: number; run_ms: number };
type Claim = { id: string; attempt_id: string; state: string };
export async function drainPushOutbox(
  client: Pick<PoolClient, "query">,
  keys: PushKeys,
  http: typeof fetch = fetch,
  correlation: string = crypto.randomUUID(),
) {
  let deadline = Date.now() + 2000;
  const call = async <T>(op: string, args: object = {}): Promise<T> => {
    const remaining = deadline - Date.now();
    if (remaining <= 0) throw new Error("push_run_deadline");
    const config = {
      text: `/* push:${correlation} */ select ops.web_push_transport($1::text,$2::jsonb) result`,
      values: [op, JSON.stringify(args)],
      query_timeout: Math.min(2000, remaining),
    };
    const result = await client.query<{ result: T }, string[]>(config);
    const row = result.rows[0];
    if (!row) throw new Error("push_store_unavailable");
    return row.result;
  };
  const policy = await call<Policy>("policy");
  deadline = Date.now() + policy.run_ms;
  for (let i = 0; i < policy.batch_size && Date.now() < deadline - policy.request_ms - 2000; i++) {
    const claim = await call<Claim | null>("claim");
    if (!claim) break;
    if (claim.state !== "submitting") continue;
    await client.query("begin");
    try {
      await client.query(
        "set local statement_timeout='2000ms'; set local lock_timeout='100ms'; set local idle_in_transaction_session_timeout='5000ms'",
      );
      const delivery = await call<PushDelivery | { state: string } | null>("preflight", claim);
      if (delivery && "endpoint" in delivery) {
        const outcome = await submitPush(delivery, keys, Math.min(policy.request_ms, deadline - Date.now()), http);
        await call("settle", { ...claim, ...outcome });
      }
      await client.query("commit");
    } catch {
      await client.query("rollback");
      // The committed attempt survives and becomes unknown after its lease. Never resubmit it.
      throw new Error("push_store_unavailable");
    }
  }
  const next = await call<unknown>("next_due");
  if (next === null || (typeof next === "number" && Number.isSafeInteger(next))) return next;
  throw new Error("invalid_push_due_time");
}

function pushKeys(env: Environment): PushKeys | undefined {
  if (
    env.WEB_PUSH_ENABLED === "true" &&
    env.VAPID_PUBLIC_KEY &&
    env.WEB_PUSH_VAPID_PRIVATE_KEY &&
    env.WEB_PUSH_VAPID_SUBJECT
  ) {
    return {
      publicKey: env.VAPID_PUBLIC_KEY,
      privateKey: env.WEB_PUSH_VAPID_PRIVATE_KEY,
      subject: env.WEB_PUSH_VAPID_SUBJECT,
    };
  }
}

async function runPushOutbox(env: Environment, correlation: string) {
  const keys = pushKeys(env);
  if (!keys) return null;
  const pool = new Pool({
    connectionString: env.DATABASE_URL_WRITER,
    max: 1,
    connectionTimeoutMillis: 1500,
    query_timeout: 2000,
  });
  let client: PoolClient | undefined;
  try {
    client = await pool.connect();
    return await drainPushOutbox(client, keys, fetch, correlation);
  } finally {
    client?.release(true);
    await pool.end();
  }
}

export function wakePushOutbox(env: WakeEnvironment, ctx: WakeContext, action: "wake" | "bootstrap" = "wake") {
  if (!pushKeys(env)) return;
  ctx.waitUntil(
    (async () => {
      const outbox = env.WEB_PUSH_OUTBOX.getByName("web-push");
      const response = await outbox.fetch(new Request(`https://web-push.internal/${action}`, { method: "POST" }));
      if (!response.ok) throw new Error("push_outbox_unavailable");
    })().catch(() => {
      console.error(JSON.stringify({ event: "push_outbox_wake_failed", correlation_id: crypto.randomUUID() }));
    }),
  );
}

export class WebPushOutbox {
  declare __DURABLE_OBJECT_BRAND: never;
  private storage: OutboxStorage;
  private env: Environment;
  private drain: typeof runPushOutbox;
  private running: Promise<void> | undefined;
  private woken = false;

  constructor(ctx: { storage: OutboxStorage }, env: Environment, drain = runPushOutbox) {
    this.storage = ctx.storage;
    this.env = env;
    this.drain = drain;
  }

  async fetch(request: Request) {
    const path = new URL(request.url).pathname;
    if (request.method !== "POST" || (path !== "/wake" && path !== "/bootstrap")) {
      return new Response(null, { status: 404 });
    }
    if (path === "/wake") await this.wake();
    else if ((await this.storage.get("bootstrapped")) !== true) {
      await this.wake();
      await this.storage.put("bootstrapped", true);
    }
    return new Response(null, { status: 204 });
  }

  alarm() {
    return this.wake();
  }

  private wake() {
    if (this.running) {
      this.woken = true;
      return this.running;
    }
    this.woken = false;
    this.running = this.run().finally(() => {
      this.running = undefined;
    });
    return this.running;
  }

  private async run() {
    // Keep an alarm armed while the database and provider calls are in flight.
    await this.storage.setAlarm(Date.now() + RECOVERY_MS);
    const correlation = crypto.randomUUID();
    let next: number | null;
    try {
      next = await this.drain(this.env, correlation);
    } catch {
      console.error(JSON.stringify({ event: "push_sender_unavailable", correlation_id: correlation }));
      return;
    }

    if (next === null) await this.storage.deleteAlarm();
    else await this.storage.setAlarm(Math.max(Date.now() + NEXT_BATCH_MS, next));
    if (this.woken) await this.storage.setAlarm(Date.now() + NEXT_BATCH_MS);
  }
}
