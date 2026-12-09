-- =====================================================================
-- Smart Kitchen Assistant — skema database Supabase (PostgreSQL)
-- Jalankan seluruh file ini di Supabase Dashboard → SQL Editor → Run.
-- Aman dijalankan ulang (idempotent).
-- =====================================================================

create extension if not exists "pgcrypto";

-- ---------------------------------------------------------------------
-- Fungsi bantu: perbarui kolom updated_at otomatis
-- ---------------------------------------------------------------------
create or replace function public.set_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

-- =====================================================================
-- 1. user_profile (per pengguna)
-- =====================================================================
create table if not exists public.user_profile (
  user_id     uuid primary key default auth.uid() references auth.users (id) on delete cascade,
  alergi      text[] not null default '{}',
  pantangan   text   not null default '',
  alat_masak  text[] not null default '{}',
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now()
);
-- keterbatasan memasak (mis. "Tidak punya oven"); menggantikan daftar alat_masak (kolom lama dibiarkan)
alter table public.user_profile add column if not exists keterbatasan text[] not null default '{}';

drop trigger if exists trg_user_profile_updated on public.user_profile;
create trigger trg_user_profile_updated
  before update on public.user_profile
  for each row execute function public.set_updated_at();

-- =====================================================================
-- 2. pantry (per pengguna)
--    bahan masak (protein, sayur_buah, karbohidrat): wajib jumlah + satuan
--    bumbu (bumbu_rempah, pelengkap_saus)          : wajib status_bumbu
-- =====================================================================
create table if not exists public.pantry (
  id                   uuid primary key default gen_random_uuid(),
  user_id              uuid not null default auth.uid() references auth.users (id) on delete cascade,
  nama                 text not null check (length(trim(nama)) > 0),
  kategori             text not null
                         check (kategori in ('protein', 'sayur_buah', 'karbohidrat', 'bumbu_rempah', 'pelengkap_saus')),
  jumlah               numeric(12, 2) check (jumlah is null or jumlah >= 0),
  satuan               text check (satuan in ('g', 'ml', 'pcs')),
  status_bumbu         text check (status_bumbu in ('ada', 'hampir habis', 'habis')),
  tanggal_kedaluwarsa  date,
  catatan              text,
  info_produk          jsonb,
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  constraint pantry_stok_sesuai_kategori check (
    (
      kategori in ('protein', 'sayur_buah', 'karbohidrat')
      and jumlah is not null
      and satuan is not null
      and status_bumbu is null
    )
    or
    (
      kategori in ('bumbu_rempah', 'pelengkap_saus')
      and status_bumbu is not null
      and jumlah is null
      and satuan is null
    )
  )
);

create index if not exists idx_pantry_user on public.pantry (user_id);
create index if not exists idx_pantry_user_kategori on public.pantry (user_id, kategori);

drop trigger if exists trg_pantry_updated on public.pantry;
create trigger trg_pantry_updated
  before update on public.pantry
  for each row execute function public.set_updated_at();

-- =====================================================================
-- 3. shopping_list (per pengguna)
-- =====================================================================
create table if not exists public.shopping_list (
  id                 uuid primary key default gen_random_uuid(),
  user_id            uuid not null default auth.uid() references auth.users (id) on delete cascade,
  nama               text not null check (length(trim(nama)) > 0),
  kategori           text not null
                       check (kategori in ('protein', 'sayur_buah', 'karbohidrat', 'bumbu_rempah', 'pelengkap_saus')),
  jumlah             numeric(12, 2) check (jumlah is null or jumlah > 0),
  satuan             text check (satuan in ('g', 'ml', 'pcs')),
  estimasi_harga_rp  numeric(14, 2) not null default 0 check (estimasi_harga_rp >= 0),
  alasan             text,
  sumber_resep       text,
  sudah_dibeli       boolean not null default false,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  constraint shopping_jumlah_satuan_berpasangan check ((jumlah is null) = (satuan is null))
);

create index if not exists idx_shopping_user on public.shopping_list (user_id);
-- kemasan beli (mis. "2 ikat") & kebutuhan resep sebenarnya (jumlah = kebutuhan dibulatkan ke kemasan)
alter table public.shopping_list add column if not exists kemasan text;
alter table public.shopping_list add column if not exists kebutuhan numeric(12, 2);

drop trigger if exists trg_shopping_updated on public.shopping_list;
create trigger trg_shopping_updated
  before update on public.shopping_list
  for each row execute function public.set_updated_at();

-- =====================================================================
-- 4. recipe_history (per pengguna)
-- =====================================================================
create table if not exists public.recipe_history (
  id               uuid primary key default gen_random_uuid(),
  user_id          uuid not null default auth.uid() references auth.users (id) on delete cascade,
  nama_resep       text not null,
  cuisine          text,
  porsi            integer check (porsi between 1 and 20),
  mode_bahan       text,
  input_pengguna   jsonb not null default '{}'::jsonb,
  resep            jsonb not null,
  nutrisi          jsonb,
  biaya            jsonb,
  food_safety      jsonb,
  shopping_list    jsonb,
  pantry_check     jsonb,
  peringatan       jsonb,
  created_at       timestamptz not null default now()
);

create index if not exists idx_history_user_created on public.recipe_history (user_id, created_at desc);
-- versi baru: tombol favorit (resep favorit tampil paling atas di Riwayat)
alter table public.recipe_history add column if not exists favorit boolean not null default false;

-- =====================================================================
-- 5. price_cache (BERSAMA, tanpa user_id) — hasil Firecrawl, berlaku 7 hari
-- =====================================================================
create table if not exists public.price_cache (
  id                       bigserial primary key,
  nama_bahan               text not null unique,
  nama_tampil              text,
  satuan                   text not null check (satuan in ('g', 'ml', 'pcs')),
  jumlah_per_satuan_harga  numeric(12, 2) not null check (jumlah_per_satuan_harga > 0),
  harga_rp                 numeric(14, 2) not null check (harga_rp >= 0),
  sumber                   text not null default 'firecrawl',
  url_sumber               text,
  created_at               timestamptz not null default now(),
  expires_at               timestamptz not null default (now() + interval '7 days')
);

create index if not exists idx_price_cache_expires on public.price_cache (expires_at);

-- =====================================================================
-- 5b. user_prices (per pengguna): harga yang benar-benar dibayar saat item shopping list
--     ditandai sudah dibeli. Dipakai sebagai harga PERTAMA saat menghitung biaya berikutnya.
-- =====================================================================
create table if not exists public.user_prices (
  user_id     uuid not null default auth.uid() references auth.users (id) on delete cascade,
  nama_bahan  text not null,
  satuan      text not null check (satuan in ('g', 'ml', 'pcs')),
  jumlah      numeric(12, 2) not null check (jumlah > 0),
  harga_rp    numeric(14, 2) not null check (harga_rp >= 0),
  updated_at  timestamptz not null default now(),
  primary key (user_id, nama_bahan)
);

-- =====================================================================
-- 5c. generated_recipes (per pengguna): setiap hasil Generate Resep disimpan otomatis, walau belum
--     dikonfirmasi, agar tetap ada setelah logout/refresh dan bisa dibaca Asisten Dapur (LLM).
--     Hanya 20 hasil terbaru per pengguna yang disimpan (dibersihkan oleh aplikasi).
-- =====================================================================
create table if not exists public.generated_recipes (
  id            uuid primary key default gen_random_uuid(),
  user_id       uuid not null default auth.uid() references auth.users (id) on delete cascade,
  nama_resep    text not null,
  hasil         jsonb not null,                    -- resep, input, nutrisi, biaya, food safety, belanja
  status        jsonb not null default '{}'::jsonb, -- tahap konfirmasi yang sudah dijalankan
  dikonfirmasi  boolean not null default false,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);
create index if not exists idx_generated_user_created on public.generated_recipes (user_id, created_at desc);

-- =====================================================================
-- 6. Riwayat Asisten Dapur (checkpoint LangGraph, per pengguna)
--    Diisi oleh database/chat_checkpointer.py. Isi kolom checkpoint/value = state agent yang
--    diserialisasi LangGraph (base64). Hanya checkpoint terbaru per pengguna yang disimpan.
-- =====================================================================
create table if not exists public.chat_checkpoints (
  user_id              uuid not null default auth.uid() references auth.users (id) on delete cascade,
  thread_id            text not null,
  checkpoint_ns        text not null default '',
  checkpoint_id        text not null,
  parent_checkpoint_id text,
  checkpoint_type      text not null,
  checkpoint           text not null,
  metadata_type        text not null,
  metadata             text not null,
  created_at           timestamptz not null default now(),
  primary key (user_id, thread_id, checkpoint_ns, checkpoint_id)
);

create table if not exists public.chat_checkpoint_writes (
  user_id        uuid not null default auth.uid() references auth.users (id) on delete cascade,
  thread_id      text not null,
  checkpoint_ns  text not null default '',
  checkpoint_id  text not null,
  task_id        text not null,
  idx            integer not null,
  channel        text not null,
  value_type     text not null,
  value          text not null,
  task_path      text not null default '',
  created_at     timestamptz not null default now(),
  primary key (user_id, thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

-- =====================================================================
-- ROW LEVEL SECURITY
-- =====================================================================
alter table public.user_profile   enable row level security;
alter table public.pantry         enable row level security;
alter table public.shopping_list  enable row level security;
alter table public.recipe_history enable row level security;
alter table public.price_cache    enable row level security;
alter table public.chat_checkpoints       enable row level security;
alter table public.user_prices            enable row level security;
alter table public.generated_recipes      enable row level security;
alter table public.chat_checkpoint_writes enable row level security;

-- ---------- user_profile
drop policy if exists "user_profile_select_own" on public.user_profile;
drop policy if exists "user_profile_insert_own" on public.user_profile;
drop policy if exists "user_profile_update_own" on public.user_profile;
drop policy if exists "user_profile_delete_own" on public.user_profile;

create policy "user_profile_select_own" on public.user_profile
  for select to authenticated using ((select auth.uid()) = user_id);
create policy "user_profile_insert_own" on public.user_profile
  for insert to authenticated with check ((select auth.uid()) = user_id);
create policy "user_profile_update_own" on public.user_profile
  for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "user_profile_delete_own" on public.user_profile
  for delete to authenticated using ((select auth.uid()) = user_id);

-- ---------- pantry
drop policy if exists "pantry_select_own" on public.pantry;
drop policy if exists "pantry_insert_own" on public.pantry;
drop policy if exists "pantry_update_own" on public.pantry;
drop policy if exists "pantry_delete_own" on public.pantry;

create policy "pantry_select_own" on public.pantry
  for select to authenticated using ((select auth.uid()) = user_id);
create policy "pantry_insert_own" on public.pantry
  for insert to authenticated with check ((select auth.uid()) = user_id);
create policy "pantry_update_own" on public.pantry
  for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "pantry_delete_own" on public.pantry
  for delete to authenticated using ((select auth.uid()) = user_id);

-- ---------- shopping_list
drop policy if exists "shopping_select_own" on public.shopping_list;
drop policy if exists "shopping_insert_own" on public.shopping_list;
drop policy if exists "shopping_update_own" on public.shopping_list;
drop policy if exists "shopping_delete_own" on public.shopping_list;

create policy "shopping_select_own" on public.shopping_list
  for select to authenticated using ((select auth.uid()) = user_id);
create policy "shopping_insert_own" on public.shopping_list
  for insert to authenticated with check ((select auth.uid()) = user_id);
create policy "shopping_update_own" on public.shopping_list
  for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "shopping_delete_own" on public.shopping_list
  for delete to authenticated using ((select auth.uid()) = user_id);

-- ---------- recipe_history
drop policy if exists "history_select_own" on public.recipe_history;
drop policy if exists "history_insert_own" on public.recipe_history;
drop policy if exists "history_update_own" on public.recipe_history;
drop policy if exists "history_delete_own" on public.recipe_history;

create policy "history_select_own" on public.recipe_history
  for select to authenticated using ((select auth.uid()) = user_id);
create policy "history_insert_own" on public.recipe_history
  for insert to authenticated with check ((select auth.uid()) = user_id);
create policy "history_update_own" on public.recipe_history
  for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "history_delete_own" on public.recipe_history
  for delete to authenticated using ((select auth.uid()) = user_id);

-- ---------- generated_recipes (hasil Generate Resep, termasuk yang belum dikonfirmasi)
drop policy if exists "generated_select_own" on public.generated_recipes;
drop policy if exists "generated_insert_own" on public.generated_recipes;
drop policy if exists "generated_update_own" on public.generated_recipes;
drop policy if exists "generated_delete_own" on public.generated_recipes;

create policy "generated_select_own" on public.generated_recipes
  for select to authenticated using ((select auth.uid()) = user_id);
create policy "generated_insert_own" on public.generated_recipes
  for insert to authenticated with check ((select auth.uid()) = user_id);
create policy "generated_update_own" on public.generated_recipes
  for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "generated_delete_own" on public.generated_recipes
  for delete to authenticated using ((select auth.uid()) = user_id);

-- ---------- user_prices (harga beli pengguna)
drop policy if exists "user_prices_select_own" on public.user_prices;
drop policy if exists "user_prices_insert_own" on public.user_prices;
drop policy if exists "user_prices_update_own" on public.user_prices;
drop policy if exists "user_prices_delete_own" on public.user_prices;

create policy "user_prices_select_own" on public.user_prices
  for select to authenticated using ((select auth.uid()) = user_id);
create policy "user_prices_insert_own" on public.user_prices
  for insert to authenticated with check ((select auth.uid()) = user_id);
create policy "user_prices_update_own" on public.user_prices
  for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "user_prices_delete_own" on public.user_prices
  for delete to authenticated using ((select auth.uid()) = user_id);

-- ---------- chat_checkpoints & chat_checkpoint_writes (riwayat Asisten Dapur)
drop policy if exists "chat_ckpt_select_own" on public.chat_checkpoints;
drop policy if exists "chat_ckpt_insert_own" on public.chat_checkpoints;
drop policy if exists "chat_ckpt_update_own" on public.chat_checkpoints;
drop policy if exists "chat_ckpt_delete_own" on public.chat_checkpoints;

create policy "chat_ckpt_select_own" on public.chat_checkpoints
  for select to authenticated using ((select auth.uid()) = user_id);
create policy "chat_ckpt_insert_own" on public.chat_checkpoints
  for insert to authenticated with check ((select auth.uid()) = user_id);
create policy "chat_ckpt_update_own" on public.chat_checkpoints
  for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "chat_ckpt_delete_own" on public.chat_checkpoints
  for delete to authenticated using ((select auth.uid()) = user_id);

drop policy if exists "chat_writes_select_own" on public.chat_checkpoint_writes;
drop policy if exists "chat_writes_insert_own" on public.chat_checkpoint_writes;
drop policy if exists "chat_writes_update_own" on public.chat_checkpoint_writes;
drop policy if exists "chat_writes_delete_own" on public.chat_checkpoint_writes;

create policy "chat_writes_select_own" on public.chat_checkpoint_writes
  for select to authenticated using ((select auth.uid()) = user_id);
create policy "chat_writes_insert_own" on public.chat_checkpoint_writes
  for insert to authenticated with check ((select auth.uid()) = user_id);
create policy "chat_writes_update_own" on public.chat_checkpoint_writes
  for update to authenticated using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);
create policy "chat_writes_delete_own" on public.chat_checkpoint_writes
  for delete to authenticated using ((select auth.uid()) = user_id);

-- ---------- price_cache (tabel bersama: semua pengguna yang login boleh baca & menulis cache)
drop policy if exists "price_cache_select_auth" on public.price_cache;
drop policy if exists "price_cache_insert_auth" on public.price_cache;
drop policy if exists "price_cache_update_auth" on public.price_cache;
drop policy if exists "price_cache_delete_expired" on public.price_cache;

create policy "price_cache_select_auth" on public.price_cache
  for select to authenticated using (true);
create policy "price_cache_insert_auth" on public.price_cache
  for insert to authenticated with check (true);
create policy "price_cache_update_auth" on public.price_cache
  for update to authenticated using (true) with check (true);
-- hanya baris yang sudah kedaluwarsa yang boleh dihapus (pembersihan cache)
create policy "price_cache_delete_expired" on public.price_cache
  for delete to authenticated using (expires_at < now());

-- ---------------------------------------------------------------------
-- Hak akses dasar untuk role authenticated (anon tidak diberi akses tabel)
-- ---------------------------------------------------------------------
grant usage on schema public to authenticated;
grant select, insert, update, delete on public.user_profile, public.pantry, public.shopping_list,
  public.recipe_history, public.price_cache, public.chat_checkpoints, public.chat_checkpoint_writes,
  public.user_prices, public.generated_recipes to authenticated;
grant usage, select on sequence public.price_cache_id_seq to authenticated;
revoke all on public.user_profile, public.pantry, public.shopping_list,
  public.recipe_history, public.price_cache, public.chat_checkpoints, public.chat_checkpoint_writes,
  public.user_prices, public.generated_recipes from anon;
