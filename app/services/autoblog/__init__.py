"""True Tool-Grounded RAG Autoblog Pipeline for Toolpika.

Six nodes:
  1. rag_indexer      - Pick an uncovered live tool from registry.ts
  2. researcher       - Tavily + Google Autocomplete keyword/fact research
  3. writer           - Multi-LLM SEO/AEO/GEO/SXO article generation
  4. visual_architect - Inline SVG diagrams + branded OG cover (R2)
  5. quality_gate     - 0-100 scoring + auto-repair
  6. publisher        - Supabase upsert + frontend revalidation webhook
"""

from __future__ import annotations
