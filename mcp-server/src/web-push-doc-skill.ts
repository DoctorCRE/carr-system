// Validate and admit Doc skill push notifications.
import { isKnownPartner } from "./partner-slugs.ts";
import { type WakeContext, type WakeEnvironment, wakePushOutbox } from "./web-push-outbox.ts";

const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const DESTINATION =
  /^\/(?:doc-chats|deals|leads|vendors)(?:\?[A-Za-z0-9_-]+=[A-Za-z0-9._~-]+(?:&[A-Za-z0-9_-]+=[A-Za-z0-9._~-]+)*)?$/;

type Admission = { ok: true; notification_id: string; admitted: number; replayed?: true };
type AdmissionClient = {
  query(text: string, values: (string | null)[]): Promise<{ rows: { result: Admission }[] }>;
};

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isUuid(value: unknown): value is string {
  return typeof value === "string" && value.length === 36 && UUID.test(value);
}

export async function admitDocSkillPush(client: AdmissionClient, event: unknown): Promise<Admission> {
  if (!isObject(event)) throw new Error("invalid_doc_skill_push");
  const { partner, user_id, event_key, kind, title, open_url, doc_skill } = event;
  const actorId = partner === undefined && isUuid(user_id) ? user_id : null;
  const slug = user_id === undefined && typeof partner === "string" && isKnownPartner(partner) ? partner : null;
  if (
    (!slug && !actorId) ||
    !isUuid(event_key) ||
    (kind !== "doc_skill_question" && kind !== "doc_skill_result") ||
    typeof title !== "string" ||
    !title.trim() ||
    [...title].length > 500 ||
    /[\p{Cc}\p{Cf}]/u.test(title) ||
    typeof open_url !== "string" ||
    open_url.length > 301 ||
    /\s/.test(open_url) ||
    !DESTINATION.test(open_url)
  ) {
    throw new Error("invalid_doc_skill_push");
  }

  let targetId = event_key;
  if (doc_skill !== undefined) {
    const target = isObject(doc_skill) ? doc_skill.target : null;
    if (
      !isObject(target) ||
      (target.kind !== "deal" && target.kind !== "lead" && target.kind !== "vendor") ||
      !isUuid(target.id)
    ) {
      throw new Error("invalid_doc_skill_push");
    }
    targetId = target.id;
  }

  // The click resolves the event against the signed-in owner’s Engine updates.
  const targetRef = `al1_${btoa(`ds:${event_key.toLowerCase()}`).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "")}`;
  const {
    rows: [row],
  } = await client.query(
    `select ops.web_push_admit_doc_skill(
       coalesce($1::text, (select slug from public.actor where id=$2::uuid)),
       $3::uuid, $4::text, $5::uuid, $6::text, $7::text, $8::text
     ) as result`,
    [slug, actorId, event_key, kind, targetId, targetRef, open_url, title.trim()],
  );
  if (!row) throw new Error("push_store_unavailable");
  return row.result;
}

export async function deliverDocSkillPush(
  client: AdmissionClient,
  event: unknown,
  env: WakeEnvironment,
  ctx: WakeContext,
): Promise<Admission> {
  const admission = await admitDocSkillPush(client, event);
  if (admission.admitted > 0 || admission.replayed) wakePushOutbox(env, ctx);
  return admission;
}
