-- Atomically claim the next eligible outbound calls for dispatch.
-- This prevents two dispatchers from starting the same call by moving
-- pending/expired rows to queued in a single database statement.
create or replace function public.claim_outbound_calls(p_limit integer default 1)
returns setof public.outbound_calls
language sql
as $$
  update public.outbound_calls
  set status = 'queued',
      queued_at = now()
  where id in (
    select id
    from public.outbound_calls
    where status in ('pending', 'expired')
    order by created_at
    limit greatest(coalesce(p_limit, 0), 0)
    for update skip locked
  )
  returning *;
$$;
