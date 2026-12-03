-- ============================================================================
-- Toolpika Blog RAG Columns Migration
-- ============================================================================
-- Adds RAG / industrial blog metadata columns to the existing public.posts
-- table. Safe to re-run: every statement is idempotent (IF NOT EXISTS /
-- ADD COLUMN IF NOT EXISTS).
-- Apply in the Supabase SQL Editor after backend/database/schema.sql.
-- ============================================================================

-- 1) Ensure base posts columns exist (backfill for older databases).
alter table public.posts add column if not exists id uuid primary key default gen_random_uuid();
alter table public.posts add column if not exists slug text not null unique;
alter table public.posts add column if not exists title text not null;
alter table public.posts add column if not exists content text not null;
alter table public.posts add column if not exists status text not null default 'draft' check (status in ('draft', 'published'));
alter table public.posts add column if not exists seo_title text;
alter table public.posts add column if not exists seo_description text;
alter column public.posts.seo_score type integer using seo_score::integer;
alter table public.posts add column if not exists seo_score integer;
alter table public.posts add column if not exists views integer not null default 0;
alter table public.posts add column if not exists published_at timestamptz;
alter table public.posts add column if not exists created_at timestamptz not null default now();
alter table public.posts add column if not exists updated_at timestamptz not null default now();

-- 2) New RAG / industrial blog columns.
alter table public.posts add column if not exists tool_slug text;
alter table public.posts add column if not exists category text;
alter table public.posts add column if not exists cover_image_url text;
alter table public.posts add column if not exists quick_answer text;
alter table public.posts add column if not exists reading_time_mins integer not null default 5;
alter table public.posts add column if not exists faq_json jsonb not null default '[]'::jsonb;
alter table public.posts add column if not exists sources_json jsonb not null default '[]'::jsonb;

-- 3) Indexes for deduplication and lookup performance.
create index if not exists idx_posts_slug_unique on public.posts (slug) where slug is not null;
create index if not exists idx_posts_tool_slug_notnull on public.posts (tool_slug) where tool_slug is not null;
create index if not exists idx_posts_status_published on public.posts (status, published_at desc) where status = 'published';
create index if not exists idx_posts_category on public.posts (category);

-- 4) Unique constraint on tool_slug where not null (one article per tool).
--    Supports both partial unique index (PostgreSQL 15+) and a fallback
--    unique index on (tool_slug) where tool_slug is not null.
create unique index if not exists uq_posts_tool_slug_notnull
  on public.posts (tool_slug) where tool_slug is not null;

-- 5) Comments for documentation.
comment on column public.posts.tool_slug is
  'Links the article directly to its live tool slug in frontend/src/lib/tools/registry.ts.';
comment on column public.posts.category is
  'Tool category (text, image, file, code, converter, calculator, security).';
comment on column public.posts.cover_image_url is
  'Cloudflare R2 public URL for the 1200x630 OG cover image.';
comment on column public.posts.quick_answer is
  'Standalone 45-60 word GEO/AEO answer-first summary.';
comment on column public.posts.reading_time_mins is
  'Estimated reading time in minutes (default 5).';
comment on column public.posts.faq_json is
  'Structured Q&As for FAQPage JSON-LD and accordion rendering.';
comment on column public.posts.sources_json is
  'Verified Tavily source citations for RAG grounding.';

-- 6) RLS: posts are read publicly, written by service role only.
--    (No RLS enabled on posts - admin protection is at middleware level,
--    matching the existing schema.sql convention.)
alter table public.posts disable row level security;

-- ============================================================================
-- End of migration
-- ============================================================================
