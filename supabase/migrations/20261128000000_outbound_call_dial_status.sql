-- Dial outcome columns for outbound_calls. The worker also writes new status
-- values: answered, busy, no_answer, declined, invalid_number. If the table has
-- a check constraint on status, extend it to allow them before deploying.
alter table public.outbound_calls
  add column if not exists dialed_at timestamptz,
  add column if not exists answered_at timestamptz,
  add column if not exists ended_at timestamptz,
  add column if not exists sip_status text;
