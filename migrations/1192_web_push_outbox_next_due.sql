-- rollback: old Workers ignore next_due. Preserve outbox rows and attempt history.
-- expand-contract: add a read to the existing transport command without changing delivery policy.
-- lock-review: index only in-flight attempts with a bounded write lock on the outbox.
set local lock_timeout='5s';
set local statement_timeout='30s';

create index web_push_lease_due on ops.web_push_outbox(lease_until) where state='submitting';

do $transport$
declare
  definition text:=pg_get_functiondef('ops.web_push_transport(text,jsonb)'::regprocedure);
  marker text:=$old$ if p_op='status' then$old$;
begin
  if strpos(definition,marker)=0 or strpos(substr(definition,strpos(definition,marker)+length(marker)),marker)>0 then
    raise exception 'Web push transport status check moved';
  end if;
  execute replace(definition,marker,$new$ if p_op='next_due' then
  return to_jsonb(floor(extract(epoch from least(
   (select min(due_at) from ops.web_push_outbox where state in ('pending','held')),
   (select min(lease_until) from ops.web_push_outbox where state='submitting')
  ))*1000)::bigint);
 end if;
 if p_op='status' then$new$);
end $transport$;
