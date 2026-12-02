-- rollback: unset ENGINE_DEAL_WATCH_CUTOVER_SNAPSHOT to use timestamp intake.
-- expand-contract: add snapshot state beside timestamp progress for the rollout.
-- lock-review: add nullable columns to small runtime tables and install subscription triggers.
set local lock_timeout='5s';
set local statement_timeout='30s';

alter table ops.subject_watch_engine_delivery
  add column if not exists snapshot pg_snapshot,
  add column if not exists floor_snapshot pg_snapshot;
alter table ops.subject_watch_engine_start
  add column if not exists snapshot pg_snapshot,
  add column if not exists captured_at timestamptz;

create table if not exists ops.subject_watch_engine_floor (
  watch_id uuid primary key,
  snapshot pg_snapshot not null,
  captured_at timestamptz not null
);
revoke all on ops.subject_watch_engine_floor from public,carr_reader,carr_writer,carr_authority,carr_jobs,dot_reader;

create or replace function ops.capture_subject_watch_engine_floor() returns trigger
language plpgsql security definer set search_path=pg_catalog,pg_temp as $$
begin
  insert into ops.subject_watch_engine_floor(watch_id,snapshot,captured_at)
  values(new.id,pg_current_snapshot(),clock_timestamp())
  on conflict(watch_id) do update set snapshot=excluded.snapshot,captured_at=excluded.captured_at;
  return new;
end $$;
revoke all on function ops.capture_subject_watch_engine_floor() from public,carr_reader,carr_writer,carr_authority,carr_jobs,dot_reader;

create or replace trigger subject_watch_engine_new_floor after insert on ops.subject_watch
for each row when (new.subject_type='deal') execute function ops.capture_subject_watch_engine_floor();
create or replace trigger subject_watch_engine_new_floor after insert on ops.subject_watch_v2_subscription
for each row when (new.subject_type='deal' and new.state='watching') execute function ops.capture_subject_watch_engine_floor();
create or replace trigger subject_watch_engine_next_floor after update on ops.subject_watch_v2_subscription
for each row when (new.subject_type='deal' and new.state='watching' and (old.state<>'watching' or old.id<>new.id))
execute function ops.capture_subject_watch_engine_floor();

create or replace function ops.subject_watch_engine_cursor(p_id uuid)
returns table(floor_snapshot text,prior_snapshot text,initial_snapshot text)
language sql stable set search_path=pg_catalog,pg_temp as $$
  select floor.snapshot,
    case when q.floor_snapshot::text is not distinct from floor.snapshot then q.snapshot::text end,
    case when q.floor_snapshot::text is distinct from floor.snapshot or q.checked_at is null then floor.snapshot end
  from ops.subject_watch_engine_start s
  left join ops.subject_watch_engine_floor f on f.watch_id=p_id
  left join ops.subject_watch_engine_delivery q on q.watch_id=p_id
  cross join lateral (select case when f.captured_at>=s.captured_at or s.captured_at is null
    then f.snapshot::text else s.snapshot::text end as snapshot) floor
$$;
revoke all on function ops.subject_watch_engine_cursor(uuid) from public,carr_reader,carr_writer,carr_authority,carr_jobs,dot_reader;

create or replace function ops.subject_watch_engine_targets()
returns table(watch_id uuid,lifecycle_version integer,deal_id uuid,subscriber text,actor_id uuid,
  include_self boolean,since timestamptz,started_at timestamptz,checked_at timestamptz,
  attempted_at timestamptz,last_emitted_at timestamptz)
language sql stable set search_path=pg_catalog,pg_temp as $$
  select w.id as watch_id,w.lifecycle_version,w.subject_id as deal_id,a.slug as subscriber,w.actor_id,w.include_self,
    greatest(floor.started_at+interval '1 microsecond',q.checked_at-interval '5 minutes'),
    floor.started_at,q.checked_at,q.attempted_at,q.last_emitted_at
  from (
    select id,actor_id,subject_type,subject_id,subscribed_at,1 as lifecycle_version,true as include_self
    from ops.subject_watch
    union all
    select id,actor_id,subject_type,subject_id,subscribed_at,lifecycle_version,
      coalesce((policy->>'include_self_changes')::boolean,true)
    from ops.subject_watch_v2_subscription where state='watching'
  ) w
  join public.actor a on a.id=w.actor_id and a.active and a.kind='human' and a.slug in ('joe','dell')
  left join ops.subject_watch_engine_delivery q on q.watch_id=w.id
  left join ops.subject_watch_engine_resume_floor r on r.watch_id=w.id
  cross join ops.subject_watch_engine_start s
  cross join lateral (select greatest(w.subscribed_at,s.started_at,r.resumed_at) as started_at) floor
  where w.subject_type='deal' and (q.missing_at is null or r.resumed_at>q.missing_at)
$$;
revoke all on function ops.subject_watch_engine_targets() from public,carr_reader,carr_writer,carr_authority,carr_jobs,dot_reader;

create or replace function ops.read_subject_watch_snapshot_batch(
  p_now timestamptz,p_limit integer,p_attempted uuid[]
) returns jsonb
language plpgsql security definer set search_path=pg_catalog,pg_temp as $$
declare batch jsonb;
begin
  if p_now is null or p_limit is null or p_limit not between 1 and 4
    or p_attempted is null or cardinality(p_attempted)>16 then raise exception 'watch_batch_limit'; end if;
  insert into ops.subject_watch_engine_start(started_at,snapshot,captured_at)
  values(p_now,pg_current_snapshot(),clock_timestamp()) on conflict do nothing;

  select coalesce(jsonb_agg(to_jsonb(w)-'attempted_at' order by w.attempted_at nulls first,w.watch_id),'[]') into batch
  from (
    select w.watch_id,w.lifecycle_version,w.deal_id,w.subscriber,w.since,w.attempted_at,c.*
    from ops.subject_watch_engine_targets() w
    cross join lateral ops.subject_watch_engine_cursor(w.watch_id) c
    where w.started_at<=p_now
      and (c.initial_snapshot is not null or (
        (w.checked_at is null or w.checked_at<p_now)
        and (w.last_emitted_at is null or w.last_emitted_at<=p_now-interval '5 minutes')))
      and w.watch_id<>all(p_attempted) and ops.subject_watch_target('deal',w.deal_id) is not null
    order by w.attempted_at nulls first,w.watch_id limit p_limit
  ) w;
  return batch;
end $$;

create or replace function ops.apply_subject_watch_engine_chunk(p_now timestamptz,p_item jsonb)
returns text
language plpgsql security definer set search_path=pg_catalog,pg_temp as $$
declare
  w record; item record; cursor_state record; edit record; revision integer;
  source_id uuid; receipt_id uuid; receipt_ids uuid[]; minted_id uuid; locked_version integer;
  snapshot_mode boolean:=p_item ? 'prior_snapshot';
begin
  select * into item from jsonb_to_record(p_item) as x(watch_id uuid,lifecycle_version integer,status text,changes jsonb,
    prior_snapshot text,floor_snapshot text,next_snapshot pg_snapshot,drain_since timestamptz);
  if not pg_try_advisory_xact_lock(hashtextextended('subject-watch-engine:'||item.watch_id,0)) then return 'stale'; end if;
  if snapshot_mode then
    -- Lifecycle writes and cursor compare-and-swap must share the same transaction.
    begin
      select lifecycle_version into locked_version from ops.subject_watch_v2_subscription
      where id=item.watch_id and state='watching' for no key update nowait;
      if not found then
        select 1 into locked_version from ops.subject_watch where id=item.watch_id for no key update nowait;
      end if;
      if locked_version is distinct from item.lifecycle_version then return 'stale'; end if;
    exception when lock_not_available then return 'stale';
    end;
  end if;
  select * into w from ops.subject_watch_engine_targets() where watch_id=item.watch_id;
  if not found or w.lifecycle_version is distinct from item.lifecycle_version or w.started_at>p_now
    or (not snapshot_mode and (w.checked_at>=p_now or w.last_emitted_at>p_now-interval '5 minutes'))
    then return 'stale'; end if;
  select * into cursor_state from ops.subject_watch_engine_cursor(w.watch_id);
  if snapshot_mode and (item.prior_snapshot is distinct from cursor_state.prior_snapshot
    or item.floor_snapshot is distinct from cursor_state.floor_snapshot) then return 'stale'; end if;
  revision:=(ops.subject_watch_target('deal',w.deal_id)->>'version')::integer;
  if revision is null then return 'stale'; end if;

  insert into ops.subject_watch_engine_delivery(watch_id,attempted_at) values(w.watch_id,p_now)
  on conflict(watch_id) do update set attempted_at=greatest(ops.subject_watch_engine_delivery.attempted_at,p_now);
  begin
    if item.status='retry' then
      update ops.subject_watch_engine_delivery set failure_count=failure_count+1,failure_code='engine_read_failed'
      where watch_id=w.watch_id;
      return 'retry';
    end if;
    if item.status='missing' then
      insert into public.event(occurred_at,actor_id,verb,subject_type,subject_id,cause)
      values(p_now,(select id from public.actor where slug='system' and active),
        'subject-watch-engine-target-missing','system',w.watch_id,'automation_job');
      update ops.subject_watch_engine_delivery set missing_at=p_now,failure_count=0,failure_code=null where watch_id=w.watch_id;
      return 'complete';
    end if;
    if item.status is distinct from 'ok' or jsonb_typeof(item.changes) is distinct from 'array'
      or (snapshot_mode and item.next_snapshot is null) then
      raise exception 'invalid_engine_watch_attempt';
    end if;

    receipt_ids:='{}';
    for edit in
      with fields(table_name,material,required_action) as (values
        ('deal','{owner_user_id,parking_reason}'::text[],null::text),
        ('deal_phase_change','{phase}','insert'), -- happened_at records when the phase moved.
        ('next_step','{status,owner_party_id,due_on,item_title,done_at}',null), -- created_at only dates the insert.
        ('critical_date','{status,kind,due_on}',null),
        ('proposal','{next_step_id,keeps_deal_date,decided_at}',null),
        ('lease_version','{version,executed_on,expiration_on}',null),
        ('lease_option','{kind,notice_on}',null)
      ), material as (
        select 'engine:'||change_id as source_key,actor,for_user,changed_at,
          ops.classify_subject_watch_change(jsonb_object_agg(field,old_value),jsonb_object_agg(field,new_value)) as delta
        from jsonb_to_recordset(item.changes) as x(change_id bigint,table_name text,action text,field text,
          old_value jsonb,new_value jsonb,actor text,for_user text,changed_at timestamptz)
        join fields using (table_name)
        where (case
          when not snapshot_mode then changed_at between w.since and p_now
          -- A delayed sweep must process the full timestamp drain before committing its cursor.
          when item.drain_since is not null then changed_at>=item.drain_since
          else true end)
          and actor<>'old_system' and field=any(fields.material)
          and (required_action is null or action=required_action)
          and (w.include_self or (actor is distinct from w.subscriber and for_user is distinct from w.subscriber))
        group by change_id,actor,for_user,changed_at
      )
      select * from material r where delta<>'[]' and not exists(
        select from ops.subject_watch_change where watch_generation_id=w.watch_id and semantic_key=r.source_key)
      order by changed_at,source_key limit 100
    loop
      insert into public.event(occurred_at,actor_id,verb,subject_type,subject_id,cause,sponsoring_human_slug)
      values(edit.changed_at,coalesce(
        (select id from public.actor where slug=edit.actor and kind='human'),
        (select id from public.actor where slug='system' and active)),
        'subject-watch-engine-change','system',w.watch_id,'automation_job',
        case when edit.for_user in ('joe','dell') then edit.for_user end)
      returning id into source_id;

      -- Only committed, emitted engine receipts enter the shared history.
      insert into ops.subject_watch_change(watch_generation_id,actor_id,subject_type,subject_id,semantic_key,source_event_id,
        source_revision,policy_version,category,changes,evidence_refs,occurred_at,eligible_at,disposition)
      values(w.watch_id,w.actor_id,'deal',w.deal_id,edit.source_key,source_id,revision,w.lifecycle_version,'material_changed',
        edit.delta,jsonb_build_array(jsonb_build_object('event_id',source_id,'activity_id',null)),edit.changed_at,p_now,'emitted')
      returning id into receipt_id;
      receipt_ids:=array_append(receipt_ids,receipt_id);
    end loop;

    if cardinality(receipt_ids)>0 then
      minted_id:=(ops.mint_notification('event',source_id,'deal',w.deal_id::text,
        'Watched deal has '||cardinality(receipt_ids)||' updates to review','action_required','/deals?deal='||w.deal_id,
        'subject-watch:engine:'||w.watch_id||':'||receipt_ids[1],w.subscriber,false,false)->>'notification_id')::uuid;
      if minted_id is null then raise exception 'watch_notification_not_minted'; end if;
      update ops.subject_watch_change set notification_id=minted_id where id=any(receipt_ids);
    end if;

    update ops.subject_watch_engine_delivery set failure_count=0,failure_code=null,missing_at=null,
      last_emitted_at=case when cardinality(receipt_ids)>0 then greatest(last_emitted_at,p_now) else last_emitted_at end,
      checked_at=case when cardinality(receipt_ids)<100 then greatest(checked_at,p_now) else checked_at end,
      floor_snapshot=case when cardinality(receipt_ids)<100 and (snapshot_mode or snapshot is null)
        then cursor_state.floor_snapshot::pg_snapshot else floor_snapshot end,
      snapshot=case when cardinality(receipt_ids)<100 and snapshot_mode then item.next_snapshot else snapshot end
    where watch_id=w.watch_id;
    return case when cardinality(receipt_ids)=100 then 'more' else 'complete' end;
  exception when sqlstate 'SW001' then return 'stale';
  when sqlstate '57014' or others then
    update ops.subject_watch_engine_delivery set failure_count=failure_count+1,failure_code=sqlstate where watch_id=w.watch_id;
    return 'retry';
  end;
end $$;

create or replace function ops.sweep_subject_watch_engine(p_now timestamptz,p_engine jsonb) returns integer
language plpgsql security definer set search_path=pg_catalog,pg_temp as $$
declare item jsonb; failures integer:=0;
begin
  if p_now is null or jsonb_typeof(p_engine) is distinct from 'array' or jsonb_array_length(p_engine)>4 then
    raise exception 'watch_batch_limit';
  end if;
  for item in select value from jsonb_array_elements(p_engine)
  loop
    if ops.apply_subject_watch_engine_chunk(p_now,item)='retry' then failures:=failures+1; end if;
  end loop;
  return failures;
end $$;

revoke all on function ops.read_subject_watch_snapshot_batch(timestamptz,integer,uuid[]),
  ops.apply_subject_watch_engine_chunk(timestamptz,jsonb)
  from public,carr_reader,carr_writer,carr_authority,carr_jobs,dot_reader;
grant execute on function ops.read_subject_watch_snapshot_batch(timestamptz,integer,uuid[]),
  ops.apply_subject_watch_engine_chunk(timestamptz,jsonb) to carr_writer;

do $contract$
declare contract jsonb:=ops.scac_current_grant_contract(); entries jsonb;
begin
  select jsonb_agg(entry order by entry->>'signature') into entries
  from (select jsonb_build_object(
    'grantee','carr_writer','signature',signature,'grantable',false,'privilege','execute',
    'ingress_key','db-function-acl:'||signature||':carr_writer:execute','ingress_kind','db_function_acl',
    'function_kind','f','security_definer',true,'volatility','v','parallel','u',
    'config',jsonb_build_array('search_path=pg_catalog, pg_temp')) as entry
    from (values
      ('ops.read_subject_watch_snapshot_batch(p_now timestamp with time zone, p_limit integer, p_attempted uuid[])'),
      ('ops.apply_subject_watch_engine_chunk(p_now timestamp with time zone, p_item jsonb)')
    ) f(signature)
  ) grants
  where not (contract->'secdef_execute' @> jsonb_build_array(entry));
  if entries is not null then
    contract:=jsonb_set(contract,'{secdef_execute}',(contract->'secdef_execute')||entries);
    execute format('create or replace function ops.scac_current_grant_contract() returns jsonb language sql immutable set search_path=pg_catalog as %L',
      'select '||quote_literal(contract::text)||'::jsonb');
  end if;
end $contract$;
