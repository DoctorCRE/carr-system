-- rollback: forward-only; stop the Doc Skill service binding before retiring admission. Preserve committed notification history.
-- expand-contract: expands allowed notification destinations and outbox kinds without removing existing values.
-- lock-review: validate the wider outbox CHECK with bounded timeouts. Preserve the notification CHECK's existing NOT VALID state.
set local lock_timeout='5s';
set local statement_timeout='30s';

alter table ops.web_push_outbox
  drop constraint web_push_outbox_target_kind_check,
  add constraint web_push_outbox_target_kind_check check (
    target_kind in ('reply_draft','post_call_review','feedback_event','doc_skill_question','doc_skill_result')
  );

alter table ops.notification
  drop constraint notification_deep_link_check,
  add constraint notification_deep_link_check check (
    length(deep_link)<=301 and (
      deep_link ~ '^/([A-Za-z0-9._~-][A-Za-z0-9._~/-]*)?$'
      or (subject_type='deal' and deep_link='/deals?deal='||subject_ref
        and subject_ref ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
      or (subject_type='lease' and deep_link ~ '^/clients[?]record=[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
      or (subject_type in ('doc_skill_question','doc_skill_result')
        and deep_link ~ '^/(doc-chats|deals|leads|vendors)([?][A-Za-z0-9_-]+=[A-Za-z0-9._~-]+(&[A-Za-z0-9_-]+=[A-Za-z0-9._~-]+)*)?$')
    )
  ) not valid;

-- Engine Home Updates already expose these events to the owner.
create or replace function ops.notification_visible(p_notification uuid)
returns boolean language sql stable set search_path=pg_catalog,ops as $$
  select not exists (select 1 from ops.notification n
    where n.id=p_notification and n.subject_type in ('doc_skill_question','doc_skill_result'))
    and not exists (select 1 from ops.notification_delivery h
      where h.notification_id=p_notification and
        (h.state='suppressed_fulfilled' or (h.state='held_until_morning' and h.held_until>now())))
$$;

create function ops.web_push_admit_doc_skill(
  p_partner text,p_event_key uuid,p_kind text,p_target_id uuid,p_target_ref text,p_deep_link text,p_reason text
) returns jsonb language plpgsql security definer set search_path=pg_catalog,pg_temp as $$
declare
  recipient uuid;
  notification ops.notification;
  admitted integer;
  lifetime integer;
  event_dedupe text:='doc_skill:'||p_event_key::text;
begin
  if p_partner is null or p_partner not in ('joe','dell')
    or p_event_key is null or p_target_id is null
    or p_kind is null or p_kind not in ('doc_skill_question','doc_skill_result')
    or p_target_ref is null or p_target_ref !~ '^al1_[A-Za-z0-9_-]{1,120}$'
    or p_deep_link is null or length(p_deep_link)>301
    or p_deep_link !~ '^/(doc-chats|deals|leads|vendors)([?][A-Za-z0-9_-]+=[A-Za-z0-9._~-]+(&[A-Za-z0-9_-]+=[A-Za-z0-9._~-]+)*)?$'
    or p_reason is null or p_reason !~ '[^[:space:]]' or length(p_reason)>500 then
    raise exception using errcode='22023',message='invalid_doc_skill_push';
  end if;

  perform pg_advisory_xact_lock(hashtextextended('web-push-registry.v1',0));
  select id into recipient from public.actor where slug=p_partner and active and kind='human';
  if not found then raise exception using errcode='22023',message='invalid_doc_skill_push'; end if;
  select lifetime_seconds into strict lifetime from ops.web_push_policy;

  insert into ops.notification(recipient_actor,dedupe_key,subject_type,subject_ref,event_ref,event_source,reason,severity,deep_link)
    values(recipient,event_dedupe,p_kind,p_target_id::text,p_event_key,'event',p_reason,
      case when p_kind='doc_skill_question' then 'action_required' else 'completion' end,p_deep_link)
    on conflict (recipient_actor,dedupe_key) do nothing
    returning * into notification;
  if not found then
    select * into strict notification from ops.notification where recipient_actor=recipient and dedupe_key=event_dedupe;
    if (notification.subject_type,notification.subject_ref,notification.deep_link,notification.reason)
      is distinct from (p_kind,p_target_id::text,p_deep_link,p_reason) then
      raise exception using errcode='22023',message='doc_skill_push_event_conflict';
    end if;
    return jsonb_build_object('ok',true,'notification_id',notification.id,'admitted',0,'replayed',true);
  end if;

  insert into ops.web_push_outbox(notification_id,installation_id,generation,target_kind,target_id,target_ref,expires_at)
    select notification.id,s.installation_id,s.generation,p_kind,p_target_id,p_target_ref,
      clock_timestamp()+make_interval(secs=>lifetime)
    from ops.web_push_subscription s
    join ops.web_push_session w on w.session_hash=s.session_hash and w.actor_id=recipient and not w.closed
    where s.actor_id=recipient and s.state='active'
    on conflict (notification_id,installation_id,generation) do nothing;
  get diagnostics admitted=row_count;
  return jsonb_build_object('ok',true,'notification_id',notification.id,'admitted',admitted);
end $$;

revoke all on function ops.web_push_admit_doc_skill(text,uuid,text,uuid,text,text,text)
  from public,carr_reader,carr_writer,carr_authority,carr_jobs,dot_reader;
grant execute on function ops.web_push_admit_doc_skill(text,uuid,text,uuid,text,text,text)
  to carr_writer,carr_authority;

do $transport$
declare
  definition text:=pg_get_functiondef('ops.web_push_transport(text,jsonb)'::regprocedure);
  marker text:=$old$ elsif d.target_kind='reply_draft' then$old$;
begin
  if strpos(definition,marker)=0 or strpos(substr(definition,strpos(definition,marker)+length(marker)),marker)>0 then
    raise exception 'Doc skill transport source check moved';
  end if;
  execute replace(definition,marker,$new$ elsif d.target_kind in ('doc_skill_question','doc_skill_result') then
  if not exists(select 1 from public.actor where id=n.recipient_actor and active and kind='human' and slug in ('joe','dell'))
    then result:='"source_unavailable"'; end if;
 elsif d.target_kind='reply_draft' then$new$);
end $transport$;

do $grant_contract$
declare
  contract jsonb:=ops.scac_current_grant_contract();
  entries jsonb;
  signature text:='ops.web_push_admit_doc_skill(p_partner text, p_event_key uuid, p_kind text, p_target_id uuid, p_target_ref text, p_deep_link text, p_reason text)';
begin
  select jsonb_agg(jsonb_build_object('grantee',grantee,'signature',signature,'grantable',false,'privilege','execute',
    'ingress_key','db-function-acl:'||signature||':'||grantee||':execute','ingress_kind','db_function_acl',
    'function_kind','f','security_definer',true,'volatility','v','parallel','u',
    'config',jsonb_build_array('search_path=pg_catalog, pg_temp')))
  into entries from (values('carr_writer'),('carr_authority')) roles(grantee);
  contract:=jsonb_set(contract,'{secdef_execute}',(contract->'secdef_execute')||entries);
  execute format('create or replace function ops.scac_current_grant_contract() returns jsonb language sql immutable set search_path=pg_catalog as %L',
    'select '||quote_literal(contract::text)||'::jsonb');
end $grant_contract$;
