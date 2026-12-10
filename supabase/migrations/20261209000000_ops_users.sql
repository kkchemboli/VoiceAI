-- Per-user identities for the shared sign-in gate (ops-login).
-- Roles:
--   admin  - dashboard + admin/ops surfaces (Grafana, Alertmanager)
--   viewer - dashboard only
--
-- Password hashes are PBKDF2-SHA256 in the format:
--   pbkdf2_sha256$<iterations>$<salt_b64url>$<digest_b64url>
--
-- Generate a hash (run inside the backend container or any Python env with this repo code):
--   python -c "from ops_login import hash_password; print(hash_password('CHANGE-ME'))"

create table if not exists public.ops_users (
  username text primary key check (length(trim(username)) > 0),
  password_hash text not null check (length(password_hash) > 0),
  role text not null check (role in ('admin', 'viewer')),
  is_active boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists ops_users_role_idx on public.ops_users (role);

-- Example (replace hashes/usernames before applying in production):
-- insert into public.ops_users (username, password_hash, role) values
--   ('admin',  'pbkdf2_sha256$200000$<salt>$<digest>', 'admin'),
--   ('viewer', 'pbkdf2_sha256$200000$<salt>$<digest>', 'viewer');

alter table public.ops_users enable row level security;

do $$
begin
  if exists (select 1 from pg_roles where rolname = 'anon') then
    execute 'revoke all on public.ops_users from anon';
  end if;
  if exists (select 1 from pg_roles where rolname = 'authenticated') then
    execute 'revoke all on public.ops_users from authenticated';
  end if;
end
$$;
-- No policies on purpose: only the service/secret key (used by ops-login) can read ops_users.
