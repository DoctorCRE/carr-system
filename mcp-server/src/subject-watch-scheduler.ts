// Bound each watch sweep to four batches.
import type { PoolClient, PoolConfig } from "@neondatabase/serverless";
import { Pool } from "@neondatabase/serverless";
import "./postgres.ts";
import {
  type DealWatchTarget,
  type EngineEnv,
  type EngineWatchRead,
  isEngineWatchSnapshot,
  readEngineDealWatch,
} from "./engine-assistant.ts";

type Controller = { scheduledTime: number };
type Environment = EngineEnv & {
  DATABASE_URL_WRITER: string;
  ENGINE_DEAL_WATCH_CHANGES?: string;
  ENGINE_DEAL_WATCH_CUTOVER_SNAPSHOT?: string;
};
const engineBatchLimit = 4;
type EngineWatchAttempt = Pick<DealWatchTarget, "watch_id" | "lifecycle_version"> &
  (EngineWatchRead | { status: "retry" });
type SnapshotTarget = DealWatchTarget & {
  floor_snapshot: string | null;
  prior_snapshot: string | null;
  initial_snapshot: string | null;
};
type EngineChunkResult = "complete" | "more" | "stale" | "retry";
type QueryParameter = string | string[];
type PoolConstructor = new (config: PoolConfig) => Pick<Pool, "connect" | "end">;

function snapshotXmax(snapshot: string) {
  return BigInt(snapshot.slice(snapshot.indexOf(":") + 1, snapshot.lastIndexOf(":")));
}

function snapshotAtOrAfterCutover(floor: string, cutover: string) {
  const floorXmax = snapshotXmax(floor);
  const cutoverXmax = snapshotXmax(cutover);
  if (floorXmax !== cutoverXmax) return floorXmax > cutoverXmax;
  // A save can commit without advancing xmax if a newer transaction already finished.
  const floorInProgress = floor.slice(floor.lastIndexOf(":") + 1);
  if (floorInProgress === "") return true;
  const cutoverInProgress = new Set(cutover.slice(cutover.lastIndexOf(":") + 1).split(","));
  return floorInProgress.split(",").every((xid) => cutoverInProgress.has(xid));
}

async function readSnapshotWatch(env: EngineEnv, watch: SnapshotTarget, timeout: number, cutover: string) {
  const { watch_id, lifecycle_version, floor_snapshot, prior_snapshot, initial_snapshot } = watch;
  const position = { watch_id, lifecycle_version, floor_snapshot, prior_snapshot };
  const after =
    prior_snapshot ??
    (initial_snapshot !== null && snapshotAtOrAfterCutover(initial_snapshot, cutover) ? initial_snapshot : null);
  try {
    const deadline = Date.now() + timeout;
    if (after === null) {
      const validation = await readEngineDealWatch(env, watch, timeout, { after_snapshot: cutover });
      if (validation.status === "missing") return { ...position, ...validation };
      const drain = await readEngineDealWatch(env, watch, Math.max(1, deadline - Date.now()));
      return { ...position, ...drain, drain_since: watch.since, next_snapshot: cutover };
    }
    if (prior_snapshot === null) {
      const initial = await readEngineDealWatch(env, watch, timeout, { after_snapshot: "initial" });
      if (initial.status === "missing" || initial.next_snapshot === after) return { ...position, ...initial };
      // The shared database captured the boundary during the lifecycle write, before this poll.
    }
    const read = await readEngineDealWatch(env, watch, Math.max(1, deadline - Date.now()), { after_snapshot: after });
    return { ...position, ...read };
  } catch {
    return { ...position, status: "retry" };
  }
}

export async function sweepSubjectWatches(controller: Controller, env: Environment, PoolClass: PoolConstructor = Pool) {
  const pool = new PoolClass({
    connectionString: env.DATABASE_URL_WRITER,
    connectionTimeoutMillis: 1500,
    query_timeout: 2000,
    max: 1,
  });
  let client: PoolClient | undefined;
  let deadline = Date.now() + 10000;
  try {
    client = await pool.connect();
    const connectedClient = client;
    const query = <Result = unknown>(text: string, values: QueryParameter[] = []) => {
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw new Error("watch_sweep_deadline");
      const config = {
        text,
        values,
        query_timeout: Math.min(2000, remaining),
      };
      return connectedClient.query<{ result: Result }, QueryParameter[]>(config);
    };
    const transaction = async <Result>(run: () => Promise<Result>) => {
      await query("begin");
      try {
        await query("set local statement_timeout='1500ms'; set local lock_timeout='100ms'");
        const result = await run();
        await query("commit");
        return result;
      } catch (error) {
        await query("rollback");
        throw error;
      }
    };
    const now = new Date(controller.scheduledTime).toISOString();
    for (let batch = 0; batch < 4 && Date.now() < deadline - 2000; batch++) {
      const { rows } = await transaction(() =>
        query("select ops.sweep_subject_watches($1::timestamptz,50) result", [now]),
      );
      const result = rows[0]?.result;
      if (typeof result !== "object" || result === null || !("scanned" in result) || typeof result.scanned !== "number")
        throw new Error("invalid_watch_sweep_result");
      if (result.scanned < 50) break;
    }
    if (env.ENGINE_DEAL_WATCH_CHANGES === "true") {
      deadline = Date.now() + 10000;
      try {
        const cutover = env.ENGINE_DEAL_WATCH_CUTOVER_SNAPSHOT;
        if (cutover !== undefined && !isEngineWatchSnapshot(cutover)) throw new Error("invalid_watch_cutover_snapshot");
        const attempted: string[] = [];
        let failures = 0;
        for (let batch = 0; batch < 4 && Date.now() < deadline - 2000; batch++) {
          const readBatch =
            cutover === undefined
              ? "select ops.read_subject_watch_engine_batch($1::timestamptz,$2::int,$3::uuid[]) result"
              : "select ops.read_subject_watch_snapshot_batch($1::timestamptz,$2::int,$3::uuid[]) result";
          const { rows } = await query<SnapshotTarget[]>(readBatch, [now, String(engineBatchLimit), attempted]);
          const watches = rows[0]?.result;
          if (!Array.isArray(watches)) throw new Error("invalid_engine_watch_batch");
          if (watches.length === 0) break;
          attempted.push(...watches.map((watch) => watch.watch_id));
          const timeout = Math.max(1, Math.min(5000, deadline - Date.now() - 2000));
          if (cutover !== undefined) {
            let pending = await Promise.all(watches.map((watch) => readSnapshotWatch(env, watch, timeout, cutover)));
            while (pending.length && Date.now() < deadline - 2000) {
              const more: typeof pending = [];
              for (const change of pending) {
                if (Date.now() >= deadline - 2000) break;
                const { rows } = await transaction(() =>
                  query<EngineChunkResult>(
                    "select ops.apply_subject_watch_engine_chunk($1::timestamptz,$2::jsonb) result",
                    [now, JSON.stringify(change)],
                  ),
                );
                const result = rows[0]?.result;
                if (result === "more") more.push(change);
                if (result === "retry") failures++;
              }
              pending = more;
            }
          } else {
            const changes = await Promise.all(
              watches.map(async (watch): Promise<EngineWatchAttempt> => {
                const { watch_id, lifecycle_version } = watch;
                try {
                  return { watch_id, lifecycle_version, ...(await readEngineDealWatch(env, watch, timeout)) };
                } catch {
                  return { watch_id, lifecycle_version, status: "retry" };
                }
              }),
            );
            const { rows } = await transaction(() =>
              query<number>("select ops.sweep_subject_watch_engine($1::timestamptz,$2::jsonb) result", [
                now,
                JSON.stringify(changes),
              ]),
            );
            failures += rows[0]?.result ?? 0;
          }
          if (watches.length < engineBatchLimit) break;
        }
        if (failures > 0) console.warn("subject_watch_engine_retry", { count: failures });
      } catch {
        console.warn("subject_watch_engine_sweep_failed");
      }
    }
  } finally {
    client?.release(true);
    await pool.end();
  }
}

export function scheduledSubjectWatches(
  controller: Controller,
  env: Environment,
  context: { waitUntil(promise: Promise<void>): void },
) {
  context.waitUntil(sweepSubjectWatches(controller, env));
}
