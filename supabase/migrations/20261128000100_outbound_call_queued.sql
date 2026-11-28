-- The dispatcher moves pending -> queued (queued_at) when it sends the dial task,
-- and queued -> expired when that task was never picked up. If the table has a
-- check constraint on status, extend it to allow "queued" and "expired".
alter table public.outbound_calls
  add column if not exists queued_at timestamptz;
