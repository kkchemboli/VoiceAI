-- Atomically claim the next eligible outbound calls for dispatch.
-- This prevents two dispatchers from starting the same call by moving
-- pending/expired rows to queued in a single database statement.
--
-- Apply this migration BEFORE deploying the worker that calls it.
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
    -- Hard ceiling: even a trusted caller cannot drain the whole queue in one call.
    limit least(greatest(coalesce(p_limit, 0), 0), 100)
    for update skip locked
  )
  returning *;
$$;

-- PostgreSQL grants EXECUTE on new functions to PUBLIC by default. Without this,
-- any holder of the publishable/anon key could claim the whole pending queue in
-- one request and read the returned call data. Only the worker's service role
-- may claim calls; keep MAX_CONCURRENT_CALLS at or below the 100-row ceiling above.
revoke all on function public.claim_outbound_calls(integer) from public, anon, authenticated;
grant execute on function public.claim_outbound_calls(integer) to service_role;
