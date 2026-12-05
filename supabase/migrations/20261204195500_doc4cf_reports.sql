-- Private, immutable Doc4CF results. The API verifies a live session before lookup.
create table public.doc4cf_reports (
    owner_id uuid not null references auth.users(id) on delete cascade,
    cache_key text not null check (cache_key ~ '^[0-9a-f]{64}$'),
    source_digest text not null check (source_digest ~ '^[0-9a-f]{64}$'),
    operation text not null check (operation in ('inventory','validate-tei','site','markdown','analyze')),
    archive_base64 text not null check (octet_length(archive_base64) between 1 and 4000000),
    validation_passed boolean,
    created_at timestamptz not null default now(),
    primary key (owner_id, cache_key)
);
alter table public.doc4cf_reports enable row level security;
revoke all on public.doc4cf_reports from public, anon, authenticated, service_role;
grant select, insert on public.doc4cf_reports to service_role;

-- A crashed worker releases its claim by expiry. Successful retries read the immutable result.
create table public.doc4cf_leases (
    owner_id uuid not null references auth.users(id) on delete cascade,
    cache_key text not null check (cache_key ~ '^[0-9a-f]{64}$'),
    lease uuid not null,
    expires_at timestamptz not null,
    primary key (owner_id, cache_key)
);
alter table public.doc4cf_leases enable row level security;
revoke all on public.doc4cf_leases from public, anon, authenticated, service_role;
grant select, insert, update, delete on public.doc4cf_leases to service_role;

create function public.claim_doc4cf_report(p_owner uuid, p_key text, p_lease uuid)
returns boolean language sql security invoker set search_path = '' as $$
    with claimed as (
        insert into public.doc4cf_leases as existing(owner_id, cache_key, lease, expires_at)
        values (p_owner, p_key, p_lease, now() + interval '5 minutes')
        on conflict (owner_id, cache_key) do update
            set lease = excluded.lease, expires_at = excluded.expires_at
            where existing.expires_at < now()
        returning 1
    ) select exists(select 1 from claimed);
$$;
revoke all on function public.claim_doc4cf_report(uuid,text,uuid) from public, anon, authenticated;
grant execute on function public.claim_doc4cf_report(uuid,text,uuid) to service_role;
