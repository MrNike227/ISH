-- MoyaIshka 4.3.3: shared public knowledge catalogue.
-- Run in Supabase SQL Editor. Never add private chats, memories, user settings or credentials.
create extension if not exists pgcrypto;

create table if not exists public.shared_knowledge (
    id uuid primary key default gen_random_uuid(),
    owner_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
    title text not null check (char_length(title) between 20 and 180),
    content text not null check (char_length(content) between 20 and 12000),
    source_url text not null check (source_url ~ '^https://'),
    category text not null default 'general' check (char_length(category) <= 32),
    language text not null default 'ru' check (language in ('ru','en','nl','de','fr','es','other')),
    content_hash text not null check (content_hash ~ '^[0-9a-f]{64}$'),
    status text not null default 'pending' check (status in ('pending','approved','rejected')),
    moderation_note text not null default '',
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    constraint shared_knowledge_owner_hash_unique unique (owner_id, content_hash)
);

create index if not exists shared_knowledge_status_created_idx
    on public.shared_knowledge (status, created_at desc);
create index if not exists shared_knowledge_content_fts_idx
    on public.shared_knowledge using gin (
        to_tsvector('simple', coalesce(title,'') || ' ' || coalesce(content,''))
    );

alter table public.shared_knowledge enable row level security;
alter table public.shared_knowledge force row level security;

drop policy if exists "approved knowledge is readable by signed-in users" on public.shared_knowledge;
create policy "approved knowledge is readable by signed-in users"
    on public.shared_knowledge for select to authenticated
    using (status = 'approved' or owner_id = auth.uid());

drop policy if exists "users may submit pending knowledge only" on public.shared_knowledge;
create policy "users may submit pending knowledge only"
    on public.shared_knowledge for insert to authenticated
    with check (owner_id = auth.uid() and status = 'pending');

drop policy if exists "owners may delete their pending submissions" on public.shared_knowledge;
create policy "owners may delete their pending submissions"
    on public.shared_knowledge for delete to authenticated
    using (owner_id = auth.uid() and status = 'pending');

-- No UPDATE policy: clients cannot approve, edit or publish submissions.
revoke all on public.shared_knowledge from anon;
grant select, insert, delete on public.shared_knowledge to authenticated;
grant usage on schema public to authenticated;

comment on table public.shared_knowledge is
'Community knowledge only. Personal conversations, memories, files, settings and credentials are prohibited.';
