-- Link 369: tabele dla monitora kick.com/tsxnine
-- Supabase -> SQL Editor -> wklej calosc -> Run

-- 1) Aktualny status kanalu (jeden wiersz na kanal)
create table if not exists public.channel_status (
  channel      text primary key,
  is_live      boolean not null default false,
  title        text,
  category     text,
  viewers      int,
  started_at   timestamptz,
  stream_id    bigint,
  thumbnail    text,
  live_url     text,
  checked_at   timestamptz not null default now(),
  last_ok_at   timestamptz,
  last_error   text
);

-- 2) Kazdy stream: link live (w trakcie) i link master VOD (po streamie)
create table if not exists public.streams (
  stream_id      bigint primary key,
  channel        text not null,
  title          text,
  category       text,
  started_at     timestamptz,
  duration_min   int,
  is_live        boolean default false,
  thumbnail      text,
  vod_uuid       text,
  vod_page       text,
  vod_url        text,
  vod_found_at   timestamptz,
  live_url       text,
  updated_at     timestamptz default now()
);

create index if not exists streams_started_idx on public.streams (started_at desc);

-- Strona moze tylko czytac. Zapisuje wylacznie monitor (klucz secret).
alter table public.channel_status enable row level security;
alter table public.streams        enable row level security;

drop policy if exists "read status"  on public.channel_status;
drop policy if exists "read streams" on public.streams;
create policy "read status"  on public.channel_status for select to anon, authenticated using (true);
create policy "read streams" on public.streams        for select to anon, authenticated using (true);

grant select on public.channel_status, public.streams to anon, authenticated;
