# Toolpika — AI Research Scout

A deliberately small FastAPI service. It scouts Reddit, Hacker News,
Stack Overflow and Quora for repeated tool requests, asks a research LLM
chain for 3-5 micro-tool ideas, and stores them in `tool_ideas` for manual
admin review.

**It does not generate tool code, ToolSpecs, QA results or translations.**

Every shipped tool (`data/tools_registry.json`, 100 live tools) and every idea
already in the inbox are passed to the model as a strict exclusion list, so
the scout can never propose a variant, synonym or wrapper of something that
already exists. Ideas rated `High` competition are discarded.

---

## Quick start

```bash
cd backend
cp .env.example .env          # fill in the keys
pip install -r requirements.txt
python -m pytest -q
bash scripts/run_server.sh    # http://localhost:8000/docs
```

Apply `database/003_cleanup_and_ideas.sql` then `database/004_strategy_engine.sql`
in the Supabase SQL editor. They create the `tool_ideas` inbox and add the
report/stat columns used by the strategist.

---

## Environment

| Variable | Required | Purpose |
| :--- | :---: | :--- |
| `SUPABASE_URL` | ✅ | Supabase project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | ✅ | Server-side DB access |
| `RESEARCHER_TAVILY_API_KEY` | ✅ | Web search |
| `RESEARCHER_GEMINI_API_KEY` | ✅ | Idea analysis (primary) |
| `RESEARCHER_GROQ_API_KEY` | ✅ | Idea analysis (fallback) |
| `RESEARCHER_NVIDIA_API_KEY` | ✅ | Idea analysis (fallback) |
| `RESEARCHER_*_MODEL`, `RESEARCHER_*_BASE_URL` | — | Per-provider model and endpoint overrides |
| `CRON_RESEARCH_ENABLED`, `CRON_RESEARCH_SCHEDULE` | — | Daily job (default `0 3 * * *` UTC) |
| `APP_ENV`, `APP_HOST`, `APP_PORT`, `LOG_LEVEL` | — | Runtime |

The research LLM chain fails over in order: Gemini (`gemini-3.8-flash`) → Groq
(`qwen/qwen3.8-27b`) → Nvidia (`nvidia/nemotron-3.5-super-vl-120b-a12b`).

---

## API

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/health`, `/ready` | Liveness / provider config |
| `GET` | `/api/admin/status` | Provider + registry status for the dashboard |
| `POST` | `/api/admin/chat` | RAG strategist chat; research commands trigger the scout |
| `POST` | `/api/pipeline/research` | Run the scout now (optional `{"topic": "..."}`) |
| `GET` | `/api/admin/ideas` | All ideas, newest first |
| `PATCH` | `/api/admin/ideas/{id}` | `{"status": "new|reviewed|rejected|building"}` |

The admin UI lives at `/admin/ideas` in the frontend repo. It reads the saved
ideas straight from Supabase and only uses this service for the chat.

---

## Daily job

`app/pipelines/cron_scheduler.py` registers one APScheduler cron job at 03:00
UTC that calls `research_scout.run_research_scout()`. The focus area rotates
over the underserved categories (`file`, `converter`, `calculator`, `security`,
`image`, `code`) so each day looks at a different corner of the catalogue.
There are no build, QA, retry or translation jobs.
