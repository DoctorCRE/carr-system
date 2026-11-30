import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import { admitDocSkillPush } from "../src/web-push-doc-skill.ts";

const event = {
  partner: "joe",
  event_key: randomUUID(),
  kind: "doc_skill_question",
  title: "Doc has a question",
  open_url: "/leads?lead=example",
};

test("invalid Doc skill RPC inputs never query the store", async () => {
  let queries = 0;
  const client = {
    query: async () => {
      queries++;
      return { rows: [] };
    },
  };
  for (const changes of [
    { partner: "system" },
    { partner: undefined, user_id: "joe" },
    { user_id: randomUUID() },
    { kind: "feedback_event" },
    { event_key: "1234" },
    { title: "   " },
    { title: "t".repeat(501) },
    { title: "Doc\nresult" },
    { open_url: "//elsewhere.invalid/doc-chats" },
    { open_url: "/\\elsewhere.invalid/doc-chats" },
    { open_url: "https://elsewhere.invalid/doc-chats" },
    { open_url: "/doc-chats/../oauth" },
    { open_url: "/doc-chats?chat=example#fragment" },
    { open_url: "/doc-chats?chat=%0A" },
    { open_url: "/doc-chats?chat=example\n" },
    { doc_skill: { target: { kind: "deal", id: "bad" } } },
  ]) {
    await assert.rejects(admitDocSkillPush(client, { ...event, ...changes }), /invalid_doc_skill_push/);
  }
  assert.equal(queries, 0);
});
