import test, { after } from 'node:test';
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync, execFileSync } from 'node:child_process';
import pg from 'pg';
import { acquireDisposablePostgres } from './helpers/disposable-postgres.ts';
import { sweepSubjectWatches } from '../src/subject-watch-scheduler.ts';
import { Validator } from '@cfworker/json-schema';
import { subjectWatchV2Tools, parseSubjectWatchV2 } from '../src/subject-watches.js';
import { subjectWatchPolicySchema, validSubjectWatchPolicy } from '../contracts/subject-watch.v2.ts';

test('recorded registered response passes the production parser; malformed policies refuse',()=>{
  const fixture=JSON.parse(readFileSync(new URL('../contracts/subject-watch.v2.fixture.json',import.meta.url)));
  assert.equal(parseSubjectWatchV2(fixture).schema_version,'subject-watch.v2');
  for(const mutate of [
    value=>value.watch.actor_id='dell',
    value=>value.watch.lifecycle_version=0,
    value=>value.watch.policy.change_kinds=['unknown'],
    value=>delete value.watch.policy.include_self_changes,
    value=>value.watch.policy.lease_threshold_days=[-1],
  ]) {
    const invalid=structuredClone(fixture);mutate(invalid);
    assert.throws(()=>parseSubjectWatchV2(invalid),/invalid_subject_watch_v2/);
  }
  assert.throws(()=>parseSubjectWatchV2({ok:true,schema_version:'subject-watch.v2'}));
});

test('policy requires explicit lease thresholds and defaults self changes in the producer',()=>{
  const validator=new Validator(subjectWatchPolicySchema);
  for(const policy of [{change_kinds:[]},
    {change_kinds:['reply_arrived','reply_arrived']},{change_kinds:['reply_arrived'],actor_id:'joe'}])
    assert.equal(validator.validate(policy).valid,false);
  assert.equal(validator.validate({change_kinds:['reply_arrived']}).valid,true);
  assert.equal(validSubjectWatchPolicy({change_kinds:['lease_threshold_crossed']}),false);
  assert.equal(validSubjectWatchPolicy({change_kinds:['lease_threshold_crossed'],lease_threshold_months:[12]}),true);
  assert.equal(validSubjectWatchPolicy({change_kinds:['lease_threshold_crossed'],lease_threshold_months:[121]}),false);
});

test('v2 schemas exclude actor overrides and require generation for lifecycle mutations',()=>{
  const tools=subjectWatchV2Tools({});
  assert.equal(Object.keys(tools).length,7);
  for(const [name,verb] of Object.entries(tools)) {
    assert.equal(verb.inputSchema.additionalProperties,false);
    assert.equal(Object.hasOwn(verb.inputSchema.properties,'actor_id'),false);
    if(verb.write) assert.ok(verb.inputSchema.required.includes('idempotency_key'));
    if(verb.write && name!=='watch-subject-v2')
      assert.ok(verb.inputSchema.required.includes('subscription_id') && verb.inputSchema.required.includes('base_version'));
  }
});

test('change read declares and enforces verified human authority', async()=>{
  const { TOOLS, executeRegisteredTool } = await import('../src/tools.js');
  const tool=TOOLS['read-subject-watch-changes-v1'];
  assert.ok(tool);
  assert.equal(tool.humanOnly,true);
  assert.equal(tool.humanCallerOnly,true);
  let queries=0;
  await assert.rejects(executeRegisteredTool({query:async()=>{queries++;}},
    {slug:'joe-local',human:false},'read-subject-watch-changes-v1',
    {subject_type:'deal',subject_id:'00000000-0000-4000-8000-000000000001',subscription_id:'00000000-0000-4000-8000-000000000002'}));
  assert.equal(queries,0);
});

test('change response fixture uses the production parser and refuses malformed receipts',async()=>{
  const {parseSubjectWatchChanges}=await import('../contracts/subject-watch-change.v1.js');
  const schema=JSON.parse(readFileSync(new URL('../contracts/subject-watch-change.v1.json',import.meta.url)));
  const fixture=JSON.parse(readFileSync(new URL('../contracts/subject-watch-change.v1.fixture.json',import.meta.url)));
  assert.equal(new Validator(schema).validate(fixture).valid,true);
  assert.equal(parseSubjectWatchChanges(fixture),fixture);
  const malformed=structuredClone(fixture);malformed.changes[0].disposition='delivered';
  assert.throws(()=>parseSubjectWatchChanges(malformed),/invalid_subject_watch_change_v1/);
});

for(const failure of [null,'connect','begin','select','commit']) {
 test(`scheduled sweep ${failure ?? 'four batches'} cleans its connection`,async()=>{
  const calls=[]; let batches=0;
  class Pool {
   async connect(){calls.push('connect');if(failure==='connect')throw Error('offline');return this;}
   async query(input){const sql=typeof input==='string'?input:input.text;calls.push(sql);if(sql.startsWith(failure??'!'))throw Error('injected');
    if(sql.startsWith('select')){assert.ok(input.query_timeout>1500 && input.query_timeout<=2000,'client deadline leaves time after the 1500ms SQL cancellation to receive its bounded failure result');batches++;return {rows:[{result:{scanned:50,emitted:0}}]};}}
   release(destroy){assert.equal(destroy,true);calls.push('release');} async end(){calls.push('end');}
  }
  const action=sweepSubjectWatches({scheduledTime:Date.UTC(2027,1,1)},{DATABASE_URL_WRITER:'synthetic'},Pool);
  if(failure) await assert.rejects(action); else {await action;assert.equal(batches,4);}
  assert.equal(calls.at(-1),'end');if(failure!=='connect') assert.ok(calls.includes('release'));
  if(['select','commit'].includes(failure))assert.ok(calls.includes('rollback'));
 });
}

const proof=fileURLToPath(new URL('../../ops/verify-subject-watch-delivery-proof.py',import.meta.url));
test('proof CLI passes exact scheduled evidence and refuses duplicates and insufficient evidence',t=>{
 const sample=JSON.parse(readFileSync(new URL('../contracts/subject-watch-scheduled-proof.v1.fixture.json',import.meta.url)));
 const root=mkdtempSync(join(tmpdir(),'watch-proof-'));t.after(()=>rmSync(root,{recursive:true,force:true}));
 for (const [name,mutate,status] of [
  ['pass',()=>{},0],['duplicate',v=>v.sample.notifications=2,1],
  ['business mutation',v=>v.sample.business_mutations=1,1],
  ['missing retry',v=>v.sample.scheduled_at=v.sample.first_delivery_at,78],
  ['unknown release',v=>v.release.git_sha.value=null,78],
  ['older release',v=>v.release.git_sha.value='b'.repeat(40),78],
 ]) {
  const fixture=structuredClone(sample);mutate(fixture);const path=join(root,name+'.json');writeFileSync(path,JSON.stringify(fixture));
  const result=spawnSync(process.env.CARR_CI_PYTHON??'python3',[proof,'--fixture',path,'--expected-merge','a'.repeat(40),'--watch-id',sample.sample.watch_id],{encoding:'utf8'});
  assert.equal(result.status,status,name+' '+result.stdout+' '+result.stderr);
 }
});

test('release containment accepts descendants and rejects older and unrelated commits',t=>{
 const root=mkdtempSync(join(tmpdir(),'watch-proof-git-'));t.after(()=>rmSync(root,{recursive:true,force:true}));
 const gitEnv={...process.env};
 for(const key of ['GIT_SHALLOW_FILE','GIT_DIR','GIT_WORK_TREE','GIT_INDEX_FILE']) delete gitEnv[key];
 const git=(...args)=>execFileSync('git',['-C',root,...args],{encoding:'utf8',env:gitEnv,stdio:['ignore','pipe','pipe']}).trim();
 git('init','--initial-branch=main');git('config','user.name','Synthetic proof');git('config','user.email','synthetic@example.test');
 const message=join(root,'message');writeFileSync(message,'synthetic proof commit');
 const commit=()=>{git('commit','--allow-empty','-F',message);return git('rev-parse','HEAD');};
 const older=commit(),expected=commit(),descendant=commit();
 git('switch','--orphan','unrelated');const unrelated=commit();
 const base=JSON.parse(readFileSync(new URL('../contracts/subject-watch-scheduled-proof.v1.fixture.json',import.meta.url)));
 for(const [observed,status] of [[expected,0],[descendant,0],[older,78],[unrelated,78]]) {
  const fixture=structuredClone(base);fixture.release.git_sha.value=observed;const path=join(root,'fixture.json');writeFileSync(path,JSON.stringify(fixture));
  const result=spawnSync(process.env.CARR_CI_PYTHON??'python3',[proof,'--fixture',path,'--expected-merge',expected,'--watch-id',fixture.sample.watch_id],{cwd:root,encoding:'utf8',env:gitEnv});
  assert.equal(result.status,status,result.stdout+result.stderr);
 }
});

const engineFixture = await acquireDisposablePostgres({ prefix: 'subject-watch-engine-', snapshot: true });
after(() => engineFixture.close());
const engineDsn = engineFixture.dsn;
const writer = new URL(engineDsn);
writer.searchParams.set('options', '-c role=carr_writer');

test('engine intake stays off by default and retries an overlapping sweep without duplicate or paused receipts', async t => {
  const { db: c, addWatch, sweep } = await engineWatchFixture(t, { activate: false });
  const { id, deal } = await addWatch('Synthetic engine deal');
  await addWatch('Synthetic paused watch', { deal, subscriber: 'dell', state: 'paused' });

  const change = phaseMove(deal, '9007199254740993', 3, 'research', 'negotiation');
  const calls = [];
  let upstreamFails = true;
  let pauseDuringRead = false;
  t.mock.method(globalThis, 'fetch', async (target, request) => {
    calls.push(target.searchParams.get('since'));
    assert.equal(target.pathname, '/jobs/deal-watches/deal/' + deal);
    assert.equal(target.searchParams.get('subscriber'), 'joe');
    assert.equal(request.headers['Engine-Job'], 'agent');
    if (upstreamFails) return new Response(null, { status: 503 });
    if (pauseDuringRead) await c.query("update ops.subject_watch_v2_subscription set state='paused',lifecycle_version=2 where id=$1", [id]);
    return engineWatchResponse(deal, [
      ...change, ...change,
      ...phaseMove(deal, '9007199254740994', 4, 'negotiation', 'legal', 'joe'),
      ...phaseMove(deal, '9007199254740995', 12, 'legal', 'closed'),
    ]);
  });
  const cursor = async () => (await c.query('select scheduled_at, after_watch_id from ops.subject_watch_sweep')).rows[0];
  const receipts = async () => (await c.query(`
    select a.slug, semantic_key, changes, disposition from ops.subject_watch_change c join actor a on a.id=c.actor_id
    where c.subject_id=$1 order by semantic_key`, [deal])).rows;

  await sweep(0, false);
  assert.deepEqual(calls, []);
  assert.deepEqual(await receipts(), []);
  const before = await cursor();
  assert.equal(before.scheduled_at.toISOString(), '2027-02-01T12:00:00.000Z');

  await sweep(0);
  assert.deepEqual((await c.query(
    'select failure_count, failure_code, checked_at from ops.subject_watch_engine_delivery where watch_id=$1', [id],
  )).rows, [{ failure_count: 1, failure_code: 'engine_read_failed', checked_at: null }]);
  assert.deepEqual(await cursor(), before);
  assert.deepEqual(await receipts(), []);
  upstreamFails = false;
  await sweep(5);
  await sweep(10);
  assert.deepEqual(calls.map(value => new Date(value).toISOString()), [
    '2027-02-01T12:00:00.000Z', '2027-02-01T12:00:00.000Z', '2027-02-01T12:00:00.000Z',
  ]);
  const expected = [{
    disposition: 'emitted', slug: 'joe', semantic_key: 'engine:9007199254740993',
    changes: [{ field: 'phase', before: 'research', after: 'negotiation', reason_code: 'value_changed' }],
  }];
  assert.deepEqual(await receipts(), expected);
  assert.equal((await cursor()).scheduled_at.toISOString(), '2027-02-01T12:10:00.000Z');
  pauseDuringRead = true;
  await sweep(15);
  assert.deepEqual(await receipts(), expected);
  assert.equal(calls.length, 4);
});

test('only the scheduler writer can execute the bounded engine watch functions', async t => {
  const c = new pg.Client({ connectionString: writer.href });
  await c.connect();
  t.after(() => c.end());
  assert.deepEqual((await c.query("select ops.read_subject_watch_engine_batch('2027-01-01T00:00:00Z',4) result")).rows[0].result, []);
  await assert.rejects(c.query("select ops.read_subject_watch_engine_batch('2027-01-01T00:00:00Z',5)"), /watch_batch_limit/);
  for (const table of ['subject_watch', 'subject_watch_v2_subscription', 'subject_watch_delivery', 'subject_watch_sweep', 'subject_watch_change', 'subject_watch_engine_start', 'subject_watch_engine_delivery']) {
    await assert.rejects(c.query('select * from ops.' + table), { code: '42501' });
  }
  await assert.rejects(c.query('select ops.subject_watch_engine_targets()'), { code: '42501' });
  for (const name of [
    'read_subject_watch_engine_batch', 'sweep_subject_watch_engine',
    'read_subject_watch_snapshot_batch', 'apply_subject_watch_engine_chunk',
  ]) {
    const { rows } = await c.query(`
      select coalesce(r.rolname,'public') as role
      from pg_proc p cross join lateral aclexplode(p.proacl) a left join pg_roles r on r.oid=a.grantee
      where p.pronamespace='ops'::regnamespace and p.proname=$1
        and a.grantee<>p.proowner`, [name]);
    assert.deepEqual(rows, [{ role: 'carr_writer' }]);
  }
});

async function engineWatchFixture(t, { activate = true } = {}) {
  const db = new pg.Client({ connectionString: engineDsn });
  await db.connect();
  await db.query('delete from ops.subject_watch_engine_start');
  const watchIds = [];
  t.after(async () => {
    try { await db.query("update ops.subject_watch_v2_subscription set state='paused' where id=any($1::uuid[])", [watchIds]); }
    finally { await db.end(); }
  });
  const { id: actor } = (await db.query("select id from actor where slug='joe'")).rows[0];
  const { id: party } = (await db.query(
    "insert into party(kind,name,created_by,updated_by) values('person','Synthetic watch client',$1,$1) returning id", [actor],
  )).rows[0];
  await db.query("insert into client_status(slug,label) values('active','Active') on conflict do nothing");
  const { id: client } = (await db.query(
    "insert into client(party_id,status,created_by,updated_by) values($1,'active',$2,$2) returning id", [party, actor],
  )).rows[0];
  const addWatch = async (name, {
    deal, subscribedAt = '2027-02-01T11:50:00Z', subscriber = 'joe', state = 'watching',
    changeKind = 'reply_arrived', beforeSnapshotMigration = false,
  } = {}) => {
    deal ??= (await db.query(`
      insert into deal(client_id,name,deal_type,phase,owner,created_by,updated_by)
      values($1,$2,'purchase','research','joe',$3,$3) returning id`, [client, name, actor])).rows[0].id;
    const { rows: [watch] } = await db.query(`
      insert into ops.subject_watch_v2_subscription(actor_id,subject_type,subject_id,baseline,policy,state,subscribed_at)
      select id,'deal',$1,'{}',jsonb_build_object('change_kinds',jsonb_build_array($5::text),'include_self_changes',false),
        $4,$2 from actor where slug=$3 returning id, subject_id as deal`, [deal, subscribedAt, subscriber, state, changeKind]);
    watchIds.push(watch.id);
    if (beforeSnapshotMigration) {
      await db.query('delete from ops.subject_watch_engine_floor where watch_id=$1', [watch.id]);
    }
    return watch;
  };
  const sweep = (minute, on = true, cutover) => sweepSubjectWatches({ scheduledTime: Date.UTC(2027, 1, 1, 12, minute) }, {
    DATABASE_URL_WRITER: writer.href, ENGINE_URL: 'https://engine.example.test',
    ENGINE_ACCESS_CLIENT_ID: 'test-client', ENGINE_ACCESS_CLIENT_SECRET: 'test-secret',
    ...(on ? { ENGINE_DEAL_WATCH_CHANGES: 'true' } : {}),
    ...(cutover ? { ENGINE_DEAL_WATCH_CUTOVER_SNAPSHOT: cutover } : {}),
  }, pg.Pool);
  if (activate) await sweep(0);
  return { db, actor, addWatch, sweep };
}

function phaseMove(deal, changeId, minute, before, after, actor = 'dell') {
  const stamp = new Date(Date.UTC(2027, 1, 1, 12, minute)).toISOString();
  const entry = {
    change_id: changeId, table_name: 'deal_phase_change', record: { deal_id: deal, happened_at: stamp },
    action: 'insert', actor, for_user: null, changed_at: stamp,
  };
  return [
    { ...entry, field: 'happened_at', old_value: null, new_value: stamp },
    { ...entry, field: 'phase', old_value: before, new_value: after },
  ];
}

function engineWatchResponse(deal, changes, reply_activity_ids = []) {
  return Response.json({
    kind: 'deal', id: deal, deal_id: deal, href: '/deals?deal=' + deal, changes, reply_activity_ids,
  });
}

test('missing and retryable deals do not stall another watch in the same sweep', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const missing = await addWatch('Synthetic missing deal');
  const retry = await addWatch('Synthetic retry deal');
  const healthy = await addWatch('Synthetic healthy deal');
  const requests = [];
  let recovered = false;
  t.mock.method(globalThis, 'fetch', async target => {
    const deal = target.pathname.split('/').at(-1);
    requests.push([deal, target.searchParams.get('since')]);
    if (deal === missing.deal) {
      return Response.json({
        error: 'not_found', correlation_id: '00000000-0000-4000-8000-000000000001',
        hint: 'The requested record was not found.',
      }, { status: 404 });
    }
    if (deal === retry.deal && !recovered) return Response.json({ error: 'not_found' }, { status: 404 });
    return engineWatchResponse(deal, phaseMove(deal, '1', 3, 'research', 'negotiation'));
  });

  await sweep(5);
  const progress = async ({ id }) => (await db.query(
    'select checked_at from ops.subject_watch_engine_delivery where watch_id=$1', [id],
  )).rows[0].checked_at;
  const receipts = async () => (await db.query(
    'select subject_id, disposition from ops.subject_watch_change where watch_generation_id=any($1::uuid[]) order by subject_id',
    [[missing.id, retry.id, healthy.id]],
  )).rows;
  assert.equal((await progress(healthy)).toISOString(), '2027-02-01T12:05:00.000Z');
  assert.equal(await progress(retry), null);
  assert.deepEqual(await receipts(), [{ subject_id: healthy.deal, disposition: 'emitted' }]);

  await db.query("update ops.subject_watch_delivery set next_evaluation_at='2027-02-01T12:05:00Z' where watch_id=$1", [healthy.id]);
  await sweep(5);
  assert.ok((await db.query(
    "select next_evaluation_at>'2027-02-01T12:05:00Z' as rescheduled from ops.subject_watch_delivery where watch_id=$1", [healthy.id],
  )).rows[0].rescheduled);
  assert.equal(await progress(retry), null);

  recovered = true;
  await sweep(10);
  assert.equal((await progress(retry)).toISOString(), '2027-02-01T12:10:00.000Z');
  assert.deepEqual((await receipts()).map(row => row.subject_id), [healthy.deal, retry.deal].sort());
  assert.equal(requests.filter(([deal]) => deal === missing.deal).length, 1);
  assert.deepEqual(requests.filter(([deal]) => deal === retry.deal).map(([, since]) => new Date(since).toISOString()), [
    '2027-02-01T12:00:00.000Z', '2027-02-01T12:00:00.000Z', '2027-02-01T12:00:00.000Z',
  ]);
  assert.equal((await db.query(
    "select count(*)::int as count from event where verb='subject-watch-engine-target-missing' and subject_id=$1", [missing.id],
  )).rows[0].count, 1);
});

test('engine phase inserts emit one transition per move across overlapping polls', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { deal } = await addWatch('Synthetic phase deal');
  const changes = phaseMove(deal, '9007199254740993', 3, 'research', 'negotiation');
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, changes));
  const receipts = async () => (await db.query(
    'select changes from ops.subject_watch_change where subject_id=$1 order by occurred_at', [deal],
  )).rows.flatMap(row => row.changes);
  const first = { field: 'phase', before: 'research', after: 'negotiation', reason_code: 'value_changed' };

  await sweep(5);
  assert.deepEqual(await receipts(), [first]);
  changes.push(...phaseMove(deal, '9007199254740994', 6, 'negotiation', 'legal', 'joe'));
  changes.push(...phaseMove(deal, '9007199254740995', 7, 'legal', 'closed'));
  await sweep(10);
  await sweep(15);
  assert.deepEqual(await receipts(), [
    first, { field: 'phase', before: 'legal', after: 'closed', reason_code: 'value_changed' },
  ]);
});

test('a watch created after an engine move sees a return to the copied phase', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic return to copied phase', { subscribedAt: '2027-02-01T12:02:00Z' });
  const history = [
    ...phaseMove(deal, '1', 1, 'research', 'negotiation'),
    ...phaseMove(deal, '2', 3, 'negotiation', 'research'),
  ];
  t.mock.method(globalThis, 'fetch', async target => {
    const since = Date.parse(target.searchParams.get('since'));
    assert.equal(since, Date.UTC(2027, 1, 1, 12, 2));
    return engineWatchResponse(deal, history.filter(edit => Date.parse(edit.changed_at) >= since));
  });

  await sweep(5);
  assert.deepEqual((await db.query(
    'select semantic_key, changes from ops.subject_watch_change where watch_generation_id=$1', [id],
  )).rows, [{
    semantic_key: 'engine:2',
    changes: [{ field: 'phase', before: 'negotiation', after: 'research', reason_code: 'value_changed' }],
  }]);
});

test('a watch created during a sweep starts at subscription and sees the next phase move', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { deal } = await addWatch('Synthetic return to copied phase');
  const history = [
    ...phaseMove(deal, '1', 1, 'research', 'negotiation'),
    ...phaseMove(deal, '2', 7, 'negotiation', 'research', 'joe'),
  ];
  let midFeed;
  t.mock.method(globalThis, 'fetch', async target => {
    midFeed ??= await addWatch('Synthetic mid-feed watch', {
      deal, subscriber: 'dell', subscribedAt: '2027-02-01T12:06:00Z',
    });
    const since = Date.parse(target.searchParams.get('since'));
    if (target.searchParams.get('subscriber') === 'dell') assert.equal(since, Date.UTC(2027, 1, 1, 12, 6));
    return engineWatchResponse(deal, history.filter(edit => Date.parse(edit.changed_at) >= since));
  });

  await sweep(5);
  await sweep(10);
  assert.deepEqual((await db.query(
    'select semantic_key, changes from ops.subject_watch_change where watch_generation_id=$1', [midFeed.id],
  )).rows, [{
    semantic_key: 'engine:2',
    changes: [{ field: 'phase', before: 'negotiation', after: 'research', reason_code: 'value_changed' }],
  }]);
});

test('the first recorded engine phase emits a transition with no prior phase', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic first phase');
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, phaseMove(deal, '1', 3, null, 'negotiation')));

  await sweep(5);
  assert.deepEqual((await db.query(
    'select semantic_key, changes from ops.subject_watch_change where watch_generation_id=$1', [id],
  )).rows, [{
    semantic_key: 'engine:1',
    changes: [{ field: 'phase', before: null, after: 'negotiation', reason_code: 'unknown_to_known' }],
  }]);
});

test('first enabled sweep excludes previously recorded history and copied changes', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t, { activate: false });
  const { id, deal } = await addWatch('Synthetic pre-cutover watch');
  const history = [
    ...phaseMove(deal, '1', 1, null, 'research', 'old_system'),
    ...phaseMove(deal, '2', 2, 'research', 'negotiation', 'old_system'),
    ...phaseMove(deal, '3', 3, 'negotiation', 'legal'),
    ...phaseMove(deal, '4', 6, 'legal', 'negotiation', 'old_system'),
  ];
  t.mock.method(globalThis, 'fetch', async target => engineWatchResponse(deal,
    history.filter(edit => Date.parse(edit.changed_at) >= Date.parse(target.searchParams.get('since')))));
  const receipts = async () => (await db.query(
    'select changes from ops.subject_watch_change where watch_generation_id=$1', [id],
  )).rows;

  await sweep(5);
  assert.deepEqual(await receipts(), []);
  history.push(...phaseMove(deal, '5', 7, 'negotiation', 'legal'));
  await sweep(10);
  assert.deepEqual(await receipts(), [{
    changes: [{ field: 'phase', before: 'negotiation', after: 'legal', reason_code: 'value_changed' }],
  }]);
});

test('step completion with two engine fields counts as one update', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic step completion');
  const stamp = '2027-02-01T12:06:00Z';
  const edit = { change_id: '14', table_name: 'next_step', action: 'update', actor: 'dell', for_user: null, changed_at: stamp };
  const changes = [
    { ...edit, field: 'done_at', old_value: null, new_value: stamp },
    { ...edit, field: 'status', old_value: 'open', new_value: 'done' },
  ];
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, changes));
  await sweep(5);
  await sweep(10);
  await sweep(11);
  const { rows } = await db.query(
    'select changes, disposition from ops.subject_watch_change where watch_generation_id=$1', [id],
  );
  assert.deepEqual(rows, [{
    changes: [
      { field: 'done_at', before: null, after: stamp, reason_code: 'unknown_to_known' },
      { field: 'status', before: 'open', after: 'done', reason_code: 'value_changed' },
    ],
    disposition: 'emitted',
  }]);
});

test('the engine reply list is ignored while deal changes continue', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic engine reply ignored');
  const reply = randomUUID();
  const fetch = t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, [
    ...phaseMove(deal, '1', 3, 'research', 'negotiation'),
    ...phaseMove(deal, '2', 7, 'negotiation', 'legal'),
  ], ['uncategorized reply metadata', reply]));

  await sweep(5);
  await sweep(7);
  await sweep(10, false);
  assert.equal(fetch.mock.callCount(), 1);
  assert.deepEqual((await db.query(
    'select disposition from ops.subject_watch_change where watch_generation_id=$1', [id],
  )).rows, [{ disposition: 'emitted' }]);

  await sweep(11);
  assert.deepEqual((await db.query(
    'select semantic_key, category, disposition from ops.subject_watch_change where watch_generation_id=$1 order by semantic_key',
    [id],
  )).rows, [
    { semantic_key: 'engine:1', category: 'material_changed', disposition: 'emitted' },
    { semantic_key: 'engine:2', category: 'material_changed', disposition: 'emitted' },
  ]);
});

for (const [name, replies, edit, engineMoves] of [
  ['quiet', 0, false, 1], ['single reply', 1, false, 1], ['two replies', 2, false, 1],
  ['deal edit', 0, true, 2],
  ['reply and edit, one phase move', 1, true, 1], ['reply and edit, two phase moves', 1, true, 2],
]) {
  test(`Home preserves the CARR headline after engine delivery: ${name}`, async t => {
    const { db, actor, addWatch, sweep } = await engineWatchFixture(t);
    const { id, deal } = await addWatch('Synthetic watch batch');
    await db.query('begin');
    if (edit) await db.query("update deal set next_date='2027-03-01' where id=$1", [deal]);
    const reply = replies ? await legacyReply(db, deal) : null;
    if (edit && !reply) await db.query(`
      insert into event(occurred_at,actor_id,verb,subject_type,subject_id,cause)
      select now(), id, 'update-deal', 'deal', $1, 'automation_job' from actor where slug='dell'
    `, [deal]);
    await db.query('commit');
    if (replies === 2) await legacyReply(db, deal);
    await db.query("update ops.subject_watch_change set eligible_at='2027-02-01T12:01:00Z' where watch_generation_id=$1", [id]);
    const cards = async () => (await db.query(`
      select card->>'title' as title, jsonb_array_length(card->'merged_source_ids') as notifications
      from ops.home_inbox_items_v3($1) card where card->>'source_type'='notification' and card->>'deal_id'=$2
    `, [actor, deal])).rows;
    await sweep(5, false);
    const before = await cards();
    assert.equal(before.length, replies || edit ? 1 : 0);
    if (reply && replies === 1) assert.deepEqual((await db.query(`
      select category, evidence_refs->0->>'activity_id' as activity_id, disposition
      from ops.subject_watch_change where watch_generation_id=$1
    `, [id])).rows, [{ category: edit ? 'material_changed' : 'reply_arrived', activity_id: reply, disposition: 'emitted' }]);
    const changes = phaseMove(deal, '1', 6, 'research', 'negotiation');
    if (engineMoves === 2) changes.push(...phaseMove(deal, '2', 7, 'negotiation', 'legal'));
    t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, changes));
    await sweep(10);
    assert.deepEqual(await cards(), [{
      title: before[0]?.title ?? 'Watched deal has 1 updates to review · Synthetic watch batch',
      notifications: (before[0]?.notifications ?? 0) + 1,
    }]);
  });
}

for (const days of [1, 8]) {
  test(`Home keeps a fresh engine alert in the inbox over a ${days}-day-old completion`, async t => {
    const { db, actor, addWatch, sweep } = await engineWatchFixture(t);
    const { deal } = await addWatch('Synthetic completed deal');
    const completion = await db.query(`
      with source as (
        insert into public.event(occurred_at,actor_id,verb,subject_type,subject_id,cause)
        values(now()-make_interval(days=>$3),$1,'update-deal','deal',$2::uuid,'automation_job') returning id
      )
      insert into ops.notification(recipient_actor,subject_type,subject_ref,event_ref,event_source,
        severity,reason,deep_link,dedupe_key,created_at)
      select $1,'deal',$2::text,id,'event','completion','Synthetic completion','/deals','test:'||id,
        now()-make_interval(days=>$3) from source returning id
    `, [actor, deal, days]);
    await db.query('insert into ops.notification_read(notification_id,recipient_actor,read_at) values($1,$2,now())',
      [completion.rows[0].id, actor]);
    const card = async () => (await db.query(`
      select item from ops.home_inbox_items_v3($1) item
      where item->>'source_type'='notification' and item->>'deal_id'=$2
    `, [actor, deal])).rows[0]?.item;
    const title = 'Synthetic completion · Synthetic completed deal';
    if (days === 1) assert.equal((await card())?.title, title);
    else assert.equal(await card(), undefined);

    t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, phaseMove(deal, '1', 3, 'research', 'legal')));
    await sweep(5);
    const mixed = await card();
    assert.ok(mixed);
    assert.equal(mixed.source_state, 'needs_attention');
    assert.equal(mixed.section, 'inbox');
    assert.equal(mixed.unseen, true);
    assert.equal(mixed.title, title);
    assert.equal(mixed.merged_source_ids.length, 2);
  });
}

test('an engine watch alert stays in-app with device delivery enabled', async t => {
  const { db, actor, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic device opt-in watch');
  await db.query(`
    insert into ops.notification_preference(actor,device_opt_in) values($1,true)
    on conflict(actor) do update set device_opt_in=true
  `, [actor]);
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, phaseMove(deal, '1', 3, 'research', 'legal')));
  try {
    await sweep(5);
    assert.deepEqual((await db.query(`
    select d.channel from ops.subject_watch_change c
    join ops.notification_delivery d on d.notification_id=c.notification_id
    where c.watch_generation_id=$1 order by d.channel
    `, [id])).rows, [{ channel: 'in_app' }]);
  } finally {
    await db.query('update ops.notification_preference set device_opt_in=false where actor=$1', [actor]);
  }
});

async function beginEngineDelivery(t) {
  const engine = new pg.Client({ connectionString: engineDsn });
  await engine.connect();
  t.after(() => engine.end());
  await engine.query("begin; set local statement_timeout='1500ms'; set local lock_timeout='100ms'");
  return engine;
}

test('resuming a watch completes while engine progress is locked', async t => {
  const { db, addWatch } = await engineWatchFixture(t);
  const watch = await addWatch('Synthetic paused watch', { state: 'paused' });
  await db.query('insert into ops.subject_watch_engine_delivery(watch_id) values($1)', [watch.id]);
  const engine = await beginEngineDelivery(t);
  await engine.query('select watch_id from ops.subject_watch_engine_delivery where watch_id=$1 for update', [watch.id]);
  await db.query("begin; set local lock_timeout='100ms'");
  try {
    await db.query("select set_config('carr.acting_actor_slug','joe',true),set_config('carr.verified_human_actor_slug','joe',true)");
    const { rows: [{ result }] } = await db.query("select ops.subject_watch_v2('resume',$1) result", [{
      subject_type: 'deal', subject_id: watch.deal, subscription_id: watch.id, base_version: 1,
    }]);
    assert.equal(result.watch?.state, 'watching', JSON.stringify(result));
    await db.query('commit');
  } finally {
    await db.query('rollback');
    await engine.query('rollback');
  }
});

test('resume during first activation excludes edits made while paused', async t => {
  const { db, addWatch } = await engineWatchFixture(t, { activate: false });
  const { rows: [{ subscribed, started, before }] } = await db.query(`
    select now()-interval '20 minutes' subscribed, now()-interval '10 minutes' started,
      now()-interval '5 minutes' before
  `);
  const watch = await addWatch('Synthetic watch resuming during activation', { state: 'paused', subscribedAt: subscribed });
  const engine = await beginEngineDelivery(t);
  try {
    await engine.query('select ops.read_subject_watch_engine_batch($1,4)', [started]);
    await db.query("begin; set local lock_timeout='100ms'");
    await db.query("select set_config('carr.acting_actor_slug','joe',true),set_config('carr.verified_human_actor_slug','joe',true)");
    const { rows: [{ result }] } = await db.query("select ops.subject_watch_v2('resume',$1) result", [{
      subject_type: 'deal', subject_id: watch.deal, subscription_id: watch.id, base_version: 1,
    }]);
    assert.equal(result.watch?.state, 'watching', JSON.stringify(result));
    await db.query('commit');
    await engine.query('commit');
  } finally {
    await db.query('rollback');
    await engine.query('rollback');
  }

  const { rows: [{ after, sweep_at: sweepAt }] } = await db.query(`
    select now()+interval '1 minute' after, now()+interval '2 minutes' sweep_at
  `);
  const { rows: [{ batch }] } = await db.query('select ops.read_subject_watch_engine_batch($1,4) batch', [sweepAt]);
  const target = batch.find(candidate => candidate.watch_id === watch.id);
  assert.ok(target);
  const changes = [
    ...phaseMove(watch.deal, '1', 3, 'research', 'negotiation').map(edit => ({ ...edit, changed_at: before })),
    ...phaseMove(watch.deal, '2', 4, 'negotiation', 'legal').map(edit => ({ ...edit, changed_at: after })),
  ];
  await db.query('select ops.sweep_subject_watch_engine($1,$2)', [sweepAt, JSON.stringify([{
    watch_id: watch.id, lifecycle_version: target.lifecycle_version, status: 'ok', changes,
  }])]);
  assert.deepEqual((await db.query(`
    select semantic_key from ops.subject_watch_change where watch_generation_id=$1 order by semantic_key
  `, [watch.id])).rows, [{ semantic_key: 'engine:2' }]);
  assert.ok(Date.parse(target.since) > before.getTime());
});

test('CARR automatically pauses an unavailable watch during an open engine transaction', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const watch = await addWatch('Synthetic unavailable deal');
  const engine = await beginEngineDelivery(t);
  try {
    const { rows: [{ failures }] } = await engine.query(
      'select ops.sweep_subject_watch_engine($1,$2) failures',
      ['2027-02-01T12:05:00Z', JSON.stringify([{
        watch_id: watch.id, lifecycle_version: 1, status: 'ok',
        changes: phaseMove(watch.deal, '1', 3, 'research', 'legal'),
      }])],
    );
    assert.equal(failures, 0);
    await db.query(`update public.party p set deleted_at=now()
      from public.client c join public.deal d on d.client_id=c.id
      where p.id=c.party_id and d.id=$1`, [watch.deal]);
    await sweep(6, false);
    assert.deepEqual((await db.query(`
      select w.state,d.failure_count,d.failure_code from ops.subject_watch_v2_subscription w
      join ops.subject_watch_delivery d on d.watch_id=w.id where w.id=$1
    `, [watch.id])).rows, [{ state: 'paused', failure_count: 0, failure_code: null }]);
  } finally {
    await engine.query('rollback');
  }
});

test('an engine-only alert does not delay a later CARR reply', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic reply after phase alert');
  const changes = phaseMove(deal, '1', 3, 'research', 'negotiation');
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, changes));

  await sweep(5);
  await legacyReply(db, deal);
  await db.query("update ops.subject_watch_change set eligible_at='2027-02-01T12:06:00Z' where watch_generation_id=$1 and category='reply_arrived'", [id]);
  await sweep(6);
  assert.deepEqual((await db.query(`
    select n.reason from ops.subject_watch_change c join ops.notification n on n.id=c.notification_id
    where c.watch_generation_id=$1 order by c.category desc`, [id])).rows, [
    { reason: 'Reply received on a watched deal' },
    { reason: 'Watched deal has 1 updates to review' },
  ]);
});

for (const code of ['55P03', 'P0001', '22003']) {
  test(`engine alert failure ${code} leaves the CARR reply committed and retries the engine change`, async t => {
    const { db, addWatch, sweep } = await engineWatchFixture(t);
    const { id, deal } = await addWatch('Synthetic mixed watch with engine insert failure');
    await legacyReply(db, deal);
    await db.query("update ops.subject_watch_change set eligible_at='2027-02-01T12:04:00Z' where watch_generation_id=$1", [id]);
    const malformed = code === '22003';
    let injectFailure = true;
    t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal,
      phaseMove(deal, malformed && injectFailure ? '9223372036854775808' : '1', 3, 'research', 'negotiation'),
    ));

    if (!malformed) await db.query(`
      create function ops.reject_test_engine_alert() returns trigger language plpgsql as $$
      begin
        if new.reason = 'Watched deal has 1 updates to review' then raise sqlstate '${code}'; end if;
        return new;
      end $$;
      create trigger reject_test_engine_alert before insert on ops.notification
      for each row execute function ops.reject_test_engine_alert()
    `);
    try {
      await sweep(5);
      assert.deepEqual((await db.query(`
        select c.disposition, n.reason, d.failure_count, d.failure_code
        from ops.subject_watch_change c join ops.subject_watch_delivery d on d.watch_id=c.watch_generation_id
        left join ops.notification n on n.id=c.notification_id
        where c.watch_generation_id=$1 and c.category='reply_arrived'`, [id])).rows, [
        { disposition: 'emitted', reason: 'Reply received on a watched deal', failure_count: 0, failure_code: null },
      ]);
      assert.deepEqual((await db.query(`
        select failure_count, failure_code, checked_at from ops.subject_watch_engine_delivery where watch_id=$1`, [id])).rows, [
        { failure_count: 1, failure_code: code, checked_at: null },
      ]);
    } finally {
      if (!malformed) await db.query('drop trigger reject_test_engine_alert on ops.notification; drop function ops.reject_test_engine_alert()');
    }
    injectFailure = false;
    await sweep(10);
    await sweep(15);
    assert.deepEqual((await db.query(`
      select c.category, n.reason from ops.subject_watch_change c join ops.notification n on n.id=c.notification_id
      where c.watch_generation_id=$1 order by c.category desc`, [id])).rows, [
      { category: 'reply_arrived', reason: 'Reply received on a watched deal' },
      { category: 'material_changed', reason: 'Watched deal has 1 updates to review' },
    ]);
  });
}

async function legacyReply(db, deal) {
  const { id } = (await db.query(`
    insert into public.activity(kind,occurred_at,deal_id,actor_id,summary,email_source)
    select 'email_in',now(),$1,id,'Synthetic inbound','{"mailbox_owner":"joe","sender_email":"sender@example.test"}'
    from public.actor where slug='dell' returning id
  `, [deal])).rows[0];
  await db.query(`
    insert into public.event(occurred_at,actor_id,verb,subject_type,subject_id,new_value,cause)
    select now(),id,'confirm-email-filing','deal',$1,jsonb_build_object('activity_id',$2::uuid),'automation_job'
    from public.actor where slug='dell'
  `, [deal, id]);
  return id;
}

const snapshot = async db => (await db.query('select pg_current_snapshot()::text as value')).rows[0].value;

function snapshotResponse(deal, next_snapshot, changes = []) {
  return Response.json({ kind: 'deal', id: deal, deal_id: deal, next_snapshot, changes });
}

async function engineReceiptKeys(db, id) {
  return (await db.query(`
    select semantic_key from ops.subject_watch_change where watch_generation_id=$1 order by id
  `, [id])).rows.map(row => row.semantic_key).sort();
}

test('enabling snapshots after a timestamp sweep skips moves committed before subscription', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  await db.query('create temporary table watch_test_moves (id integer, xid xid8 default pg_current_xact_id())');
  const cutover = await snapshot(db);
  await db.query('insert into watch_test_moves(id) values(1)');
  const { id, deal } = await addWatch('Synthetic watch during timestamp intake', {
    subscribedAt: '2027-02-01T12:02:00Z',
  });
  const moves = {
    1: phaseMove(deal, '1', 1, null, 'touring'),
    2: phaseMove(deal, '2', 17, 'touring', 'negotiation'),
  };
  const requests = [];
  t.mock.method(globalThis, 'fetch', async target => {
    const after = target.searchParams.get('after_snapshot');
    requests.push(after);
    if (after === 'initial') return snapshotResponse(deal, await snapshot(db));
    const { rows: [{ cursor, ids }] } = await db.query(`
      select pg_current_snapshot()::text as cursor, array(
        select id from watch_test_moves
        where $1::pg_snapshot is null or not pg_visible_in_snapshot(xid,$1::pg_snapshot)
      ) as ids
    `, [after]);
    const changes = ids.flatMap(id => moves[id]);
    if (after !== null) return snapshotResponse(deal, cursor, changes);
    const since = Date.parse(target.searchParams.get('since'));
    return engineWatchResponse(deal, changes.filter(change => Date.parse(change.changed_at) >= since));
  });
  const delivery = async () => (await db.query(`
    select snapshot::text, floor_snapshot::text from ops.subject_watch_engine_delivery where watch_id=$1
  `, [id])).rows[0];

  await sweep(5);
  const afterTimestamp = await delivery();
  assert.deepEqual(await engineReceiptKeys(db, id), []);
  await sweep(10, true, cutover);
  await sweep(15, true, cutover);
  assert.deepEqual(await engineReceiptKeys(db, id), []);
  assert.deepEqual(afterTimestamp, { snapshot: null, floor_snapshot: null });

  const beforeRollback = await delivery();
  assert.ok(beforeRollback.snapshot && beforeRollback.floor_snapshot);
  requests.length = 0;
  await sweep(16);
  assert.deepEqual(requests, [null]);
  assert.deepEqual(await delivery(), beforeRollback);
  await db.query('insert into watch_test_moves(id) values(2)');
  requests.length = 0;
  await sweep(20, true, cutover);
  assert.deepEqual(requests, [beforeRollback.snapshot]);
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:2']);
});

test('a stored lifecycle floor without a snapshot cursor still initializes from that floor', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic watch with timestamp-only progress');
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, []));
  await sweep(5);
  const { rows: [{ floor_snapshot: floor }] } = await db.query(`
    update ops.subject_watch_engine_delivery d set floor_snapshot=f.snapshot
    from ops.subject_watch_engine_floor f where d.watch_id=$1 and f.watch_id=d.watch_id
    returning d.floor_snapshot::text
  `, [id]);
  const { rows: [{ initial_snapshot: initial }] } = await db.query(
    'select initial_snapshot from ops.subject_watch_engine_cursor($1)', [id],
  );
  assert.equal(initial, floor);
});

for (const state of ['watching', 'paused']) {
  test(`a ${state === 'watching' ? 'new' : 'resumed'} watch reads from its lifecycle snapshot independently of cutover`, async t => {
    const { db, addWatch, sweep } = await engineWatchFixture(t);
    const { id, deal } = await addWatch('Synthetic watch after Engine cutover', { state });
    if (state === 'paused') {
      await db.query("update ops.subject_watch_v2_subscription set state='watching',lifecycle_version=2 where id=$1", [id]);
    }
    const { rows: [{ snapshot: initial }] } = await db.query(
      'select snapshot::text from ops.subject_watch_engine_floor where watch_id=$1', [id],
    );
    const ahead = '1000000000:1000000000:';
    const requests = [];
    t.mock.method(globalThis, 'fetch', async target => {
      const after = target.searchParams.get('after_snapshot');
      requests.push(after);
      if (after === 'initial') return snapshotResponse(deal, await snapshot(db));
      if (after === initial) {
        return snapshotResponse(deal, await snapshot(db), phaseMove(deal, '1', 3, null, 'touring'));
      }
      return new Response(null, { status: 400 });
    });

    await sweep(5, true, ahead);
    assert.deepEqual(requests, ['initial', initial]);
    assert.deepEqual(await engineReceiptKeys(db, id), ['engine:1']);
  });
}

test('a delayed cutover sweep drains a move newer than its scheduled time', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic watch with a delayed cutover sweep', { beforeSnapshotMigration: true });
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, []));
  await sweep(1);
  const cutover = await snapshot(db);
  t.mock.method(globalThis, 'fetch', async target => target.searchParams.has('after_snapshot')
    ? snapshotResponse(deal, await snapshot(db))
    : engineWatchResponse(deal, phaseMove(deal, '1', 6, null, 'touring')));

  await sweep(5, true, cutover);
  await sweep(10, true, cutover);
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:1']);
});

test('an Engine-rejected cutover leaves a watch able to drain after the setting is corrected', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic watch with an invalid cutover', { beforeSnapshotMigration: true });
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, []));
  await sweep(1);
  const cutover = await snapshot(db);
  const ahead = '1000000000:1000000000:';
  t.mock.method(globalThis, 'fetch', async target => {
    const after = target.searchParams.get('after_snapshot');
    if (after === null) return engineWatchResponse(deal, phaseMove(deal, '1', 3, null, 'touring'));
    const { rows: [{ valid }] } = await db.query(
      'select pg_snapshot_xmax($1::pg_snapshot)<=pg_snapshot_xmax(pg_current_snapshot()) as valid', [after]);
    return valid ? snapshotResponse(deal, await snapshot(db)) : new Response(null, { status: 400 });
  });
  const cursor = async () => (await db.query(
    'select snapshot::text from ops.subject_watch_engine_delivery where watch_id=$1', [id]
  )).rows[0].snapshot;

  await sweep(5, true, ahead);
  assert.equal(await cursor(), null);
  await sweep(10, true, cutover);
  assert.equal(await cursor(), cutover);
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:1']);
});

test('an equal-xmax lifecycle floor skips the prior commit and delivers the later commit', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  await db.query('create table public.watch_test_cutover_commits (id integer, xid xid8 default pg_current_xact_id())');
  const a = new pg.Client({ connectionString: engineDsn });
  const b = new pg.Client({ connectionString: engineDsn });
  await Promise.all([a.connect(), b.connect()]);
  t.after(async () => {
    await Promise.all([a.end(), b.end()]);
    const cleanup = new pg.Client({ connectionString: engineDsn });
    await cleanup.connect();
    try { await cleanup.query('drop table public.watch_test_cutover_commits'); }
    finally { await cleanup.end(); }
  });
  await a.query('begin');
  await b.query('begin');
  const aXid = (await a.query('select pg_current_xact_id()::text as xid')).rows[0].xid;
  const bXid = (await b.query('select pg_current_xact_id()::text as xid')).rows[0].xid;
  const { deal } = await addWatch('Synthetic equal-xmax deal', { subscriber: 'dell', state: 'paused' });
  const cutover = await snapshot(db);
  await a.query('insert into public.watch_test_cutover_commits(id) values(1); commit');
  await b.query('insert into public.watch_test_cutover_commits(id) values(2)');
  const { id } = await addWatch('Synthetic equal-xmax watch', { deal, subscribedAt: '2027-02-01T12:02:00Z' });
  const { rows: [floor] } = await db.query(`
    select snapshot::text as initial, pg_snapshot_xmax(snapshot)=pg_snapshot_xmax($2::pg_snapshot) as same_xmax,
      pg_visible_in_snapshot($3::xid8,snapshot) and not pg_visible_in_snapshot($3::xid8,$2::pg_snapshot) as early_commit,
      $4::xid8 in (select pg_snapshot_xip(snapshot)) as late_pending
    from ops.subject_watch_engine_floor where watch_id=$1
  `, [id, cutover, aXid, bXid]);
  const { initial, ...visibility } = floor;
  assert.deepEqual(visibility, { same_xmax: true, early_commit: true, late_pending: true });

  const moves = {
    1: phaseMove(deal, '1', 1, null, 'touring'),
    2: phaseMove(deal, '2', 1, 'touring', 'negotiation'),
  };
  const requests = [];
  t.mock.method(globalThis, 'fetch', async target => {
    const after = target.searchParams.get('after_snapshot');
    requests.push(after);
    if (after === 'initial') return snapshotResponse(deal, await snapshot(db));
    const { rows: [{ cursor, ids }] } = await db.query(`
      select pg_current_snapshot()::text as cursor, array(
        select id from public.watch_test_cutover_commits
        where $1::pg_snapshot is null or not pg_visible_in_snapshot(xid,$1::pg_snapshot)
      ) as ids
    `, [after]);
    const changes = ids.flatMap(id => moves[id]);
    if (after !== null) return snapshotResponse(deal, cursor, changes);
    const since = Date.parse(target.searchParams.get('since'));
    return engineWatchResponse(deal, changes.filter(change => Date.parse(change.changed_at) >= since));
  });

  await sweep(5, true, cutover);
  assert.deepEqual(requests, ['initial', initial]);
  assert.deepEqual(await engineReceiptKeys(db, id), []);
  await b.query('commit');
  await sweep(10, true, cutover);
  await sweep(15, true, cutover);
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:2']);
});

test('snapshot intake delivers B while A is open and delivers A once after it commits', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  await db.query('create table public.watch_test_commits (id bigint, xid xid8 default pg_current_xact_id())');
  const a = new pg.Client({ connectionString: engineDsn });
  const b = new pg.Client({ connectionString: engineDsn });
  await Promise.all([a.connect(), b.connect()]);
  t.after(async () => {
    await Promise.all([a.end(), b.end()]);
    const cleanup = new pg.Client({ connectionString: engineDsn });
    await cleanup.connect();
    try { await cleanup.query('drop table public.watch_test_commits'); }
    finally { await cleanup.end(); }
  });
  await a.query('begin');
  const { xid: aXid } = (await a.query('select pg_current_xact_id()::text as xid')).rows[0];
  const cutover = await snapshot(db);
  const { id, deal } = await addWatch('Synthetic concurrent phase moves');
  let firstBatchCursor;
  const requests = [];
  const moves = {
    1: phaseMove(deal, '1', -1, 'touring', 'negotiation'),
    2: phaseMove(deal, '2', 0, null, 'touring'),
  };
  t.mock.method(globalThis, 'fetch', async target => {
    const after = target.searchParams.get('after_snapshot');
    requests.push(after);
    if (after === null) return engineWatchResponse(deal, []);
    if (after === 'initial') return snapshotResponse(deal, await snapshot(db));
    const { rows: [{ cursor, ids }] } = await db.query(`
      select pg_current_snapshot()::text as cursor, array(
        select id from public.watch_test_commits where not pg_visible_in_snapshot(xid,$1::pg_snapshot)
      ) as ids
    `, [after]);
    firstBatchCursor ??= cursor;
    return snapshotResponse(deal, cursor, ids.flatMap(id => moves[id]));
  });
  await b.query('begin; insert into public.watch_test_commits(id) values(2); commit');
  await sweep(5, true, cutover);
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:2']);
  assert.ok(requests.includes('initial'));
  assert.ok(firstBatchCursor.split(':')[2].split(',').includes(aXid));

  await a.query('insert into public.watch_test_commits(id) values(1); commit');
  await sweep(10, true, cutover);
  await sweep(15, true, cutover);
  assert.ok(requests.includes(firstBatchCursor));
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:1', 'engine:2']);
});

test('an existing engine watch drains from its timestamp floor, then reads from the configured cutover', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic cutover watch', { beforeSnapshotMigration: true });
  t.mock.method(globalThis, 'fetch', async () =>
    engineWatchResponse(deal, phaseMove(deal, '1', 3, null, 'touring')));
  await sweep(5);
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:1']);
  const cutover = '10:10:';
  const requests = [];
  t.mock.method(globalThis, 'fetch', async target => {
    const after = target.searchParams.get('after_snapshot');
    if (after === null) {
      requests.push(new Date(target.searchParams.get('since')).toISOString());
      return engineWatchResponse(deal, [
        ...phaseMove(deal, '1', 3, null, 'touring'),
        ...phaseMove(deal, '2', 6, 'touring', 'negotiation'),
      ]);
    }
    requests.push(after);
    if (after !== cutover) return snapshotResponse(deal, '12:12:');
    return snapshotResponse(deal, '11:11:', [
      ...phaseMove(deal, '2', 6, 'touring', 'negotiation'),
      ...phaseMove(deal, '3', -2, 'negotiation', 'legal'),
    ]);
  });
  await sweep(10, true, cutover);
  await sweep(15, true, cutover);
  await sweep(20, true, cutover);
  assert.deepEqual(requests, [cutover, '2027-02-01T12:00:00.000Z', cutover, '11:11:']);
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:1', 'engine:2', 'engine:3']);
});

test('a failed second receipt chunk leaves the cursor and retry writes each change once', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic watch with a large snapshot batch');
  t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, []));
  await sweep(1);
  const cutover = '10:10:';
  const complete = '12:12:';
  const changes = Array.from({ length: 101 }, (_, index) =>
    phaseMove(deal, String(index + 1000), 6, 'touring', 'negotiation')).flat();
  const requests = [];
  t.mock.method(globalThis, 'fetch', async target => {
    const after = target.searchParams.get('after_snapshot');
    requests.push(after);
    if (after === null) return engineWatchResponse(deal, []);
    if (after === 'initial' || after === complete) return snapshotResponse(deal, complete);
    return snapshotResponse(deal, complete, changes);
  });
  await db.query(`
    create function ops.watch_test_fail_chunk() returns trigger language plpgsql as $$
    begin
      if new.semantic_key='engine:1100' then raise exception 'synthetic second chunk failure'; end if;
      return new;
    end $$;
    create trigger watch_test_fail_chunk before insert on ops.subject_watch_change
      for each row execute function ops.watch_test_fail_chunk();
  `);
  try {
    await sweep(5, true, cutover);
    await sweep(10, true, cutover);
    assert.equal((await engineReceiptKeys(db, id)).length, 100);
    assert.ok(!requests.includes(complete));
  } finally {
    await db.query('drop trigger watch_test_fail_chunk on ops.subject_watch_change; drop function ops.watch_test_fail_chunk()');
  }
  await sweep(15, true, cutover);
  await sweep(20, true, cutover);
  assert.equal(requests.at(-1), complete);
  assert.deepEqual(await engineReceiptKeys(db, id), Array.from({ length: 101 }, (_, index) => 'engine:' + (index + 1000)));
});

for (const action of ['pause', 'resume', 'delete', 'advance']) {
  test(`an in-flight batch cannot overwrite a watch after ${action}`, async t => {
    const { db, addWatch, sweep } = await engineWatchFixture(t);
    const { id, deal } = await addWatch('Synthetic watch with an in-flight read');
    t.mock.method(globalThis, 'fetch', async () => engineWatchResponse(deal, []));
    await sweep(1);
    const cutover = '10:10:';
    const requests = [];
    let race = false;
    let competing = false;
    t.mock.method(globalThis, 'fetch', async target => {
      const after = target.searchParams.get('after_snapshot');
      requests.push(after);
      if (after === null) return engineWatchResponse(deal, []);
      if (after === 'initial') return snapshotResponse(deal, await snapshot(db));
      if (competing) return snapshotResponse(deal, '20:20:');
      if (!race) return snapshotResponse(deal, '11:11:');
      race = false;
      if (action === 'delete') await db.query('delete from ops.subject_watch_v2_subscription where id=$1', [id]);
      else if (action !== 'advance') {
        await db.query("update ops.subject_watch_v2_subscription set state='paused',lifecycle_version=2 where id=$1", [id]);
        if (action === 'resume') await db.query(
          "update ops.subject_watch_v2_subscription set state='watching',lifecycle_version=3 where id=$1", [id],
        );
      }
      if (action === 'resume' || action === 'advance') {
        competing = true;
        await sweep(20, true, cutover);
        competing = false;
      }
      return snapshotResponse(deal, '99:99:', phaseMove(deal, '1', 6, null, 'touring'));
    });
    await sweep(5, true, cutover);
    await sweep(10, true, cutover);
    race = true;
    await sweep(15, true, cutover);
    assert.equal(race, false);
    assert.deepEqual(await engineReceiptKeys(db, id), []);
    if (action === 'resume' || action === 'advance') {
      await sweep(25, true, cutover);
      assert.equal(requests.at(-1), '20:20:');
    }
  });
}


test('first snapshot activation skips earlier history and keeps a save before the first poll finishes', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t, { activate: false });
  const { id, deal } = await addWatch('Synthetic first activation watch');
  const cutover = await snapshot(db);
  const requests = [];
  t.mock.method(globalThis, 'fetch', async target => {
    const after = target.searchParams.get('after_snapshot');
    requests.push(after);
    if (after === null) return engineWatchResponse(deal, []);
    if (after === 'initial') {
      await db.query('select pg_current_xact_id()');
      return snapshotResponse(deal, await snapshot(db));
    }
    const { rows: [{ activation }] } = await db.query(
      'select snapshot::text as activation from ops.subject_watch_engine_start',
    );
    assert.equal(after, activation);
    assert.notEqual(after, cutover);
    return snapshotResponse(deal, await snapshot(db), phaseMove(deal, '2', 5, 'touring', 'negotiation'));
  });
  await db.query('select pg_current_xact_id()');
  await sweep(5, true, cutover);
  assert.equal(requests.length, 2);
  assert.equal(requests[0], 'initial');
  assert.deepEqual(await engineReceiptKeys(db, id), ['engine:2']);
});


test('reapplying the snapshot migration preserves an established watch cursor', async t => {
  const { db, addWatch, sweep } = await engineWatchFixture(t);
  const { id, deal } = await addWatch('Synthetic migration rerun watch');
  const cutover = await snapshot(db);
  t.mock.method(globalThis, 'fetch', async target => target.searchParams.has('after_snapshot')
    ? snapshotResponse(deal, cutover)
    : engineWatchResponse(deal, []));
  await sweep(5, true, cutover);
  const cursor = async () => (await db.query(`
    select snapshot::text, floor_snapshot::text from ops.subject_watch_engine_delivery where watch_id=$1
  `, [id])).rows[0];
  const before = await cursor();
  assert.equal(before.snapshot, cutover);
  const migration = readFileSync(new URL('../../migrations/1191_subject_watch_snapshot_cursor.sql', import.meta.url), 'utf8');
  await db.query('begin');
  try {
    await db.query(migration);
    await db.query(migration);
    assert.deepEqual(await cursor(), before);
    assert.equal((await db.query('select ops.scac_mutation_catalog_v118_current() as current')).rows[0].current, true);
  } finally {
    await db.query('rollback');
  }
});
