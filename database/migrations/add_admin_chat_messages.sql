-- 24-hour conversational memory for the admin Ultron chat.
-- Only the service role reads/writes this table; RLS blocks anon access.
--
-- Apply this in the Supabase SQL editor. Until it is applied, the backend
-- keeps the same data in a private Storage bucket instead, so the chat
-- memory works either way.

create table if not exists public.admin_chat_messages (
  id uuid default gen_random_uuid() primary key,
  session_id text not null,
  user_id text,
  role text not null check (role in ('user', 'assistant')),
  content text not null,
  metadata jsonb default '{}'::jsonb,
  created_at timestamptz default now()
);

create index if not exists idx_admin_chat_messages_session_created
  on public.admin_chat_messages(session_id, created_at desc);

create index if not exists idx_admin_chat_messages_created
  on public.admin_chat_messages(created_at desc);

alter table public.admin_chat_messages enable row level security;

comment on table public.admin_chat_messages is
  'Short-lived Ultron chat turns. Rows older than 24 hours are expired by the client and ignored by the backend.';
