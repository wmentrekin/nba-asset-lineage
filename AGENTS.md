# AGENTS.md

## Shared Workflow Framework

This repo imports a shared agent workflow at `.agents/` (git subtree). Read `.agents/AGENTS.md`
before starting substantial work; invoke it with `/work`.

## Purpose

This repository builds a simple, working Memphis Grizzlies asset-lineage pipeline: opening
night 2024-25 through today. The prior multi-season, multi-table implementation was
deleted in a reset (it remains in git history on `main`). Complexity gets added later, only once
this smaller scope is proven correct.

## Scope rules

- Memphis only.
- Window: 2024-25 opening night (2024-10-23) through the most recent load date. The
  2025-26 opening-night snapshot is a checkpoint that `validate` (E9) checks the graph against.
- Node kinds: trade, signing, waiver/release, two-way signing, two-way conversion, ten-day or
  Exhibit-10 signing, draft selection, plus the virtual `baseline` opening-night node.
- Assets (strands): players and Memphis-owned future draft picks.
- Not in scope: G League moves, swap rights/cash/trade exceptions as strands, history before
  2024-25 opening night, any frontend.

## Architecture

- A single Python package, `src/lineage/`.
- CLI verbs: `migrate`, `fetch`, `derive`, `validate`, `export`, `render`, `publish`, `check-db`,
  `load`.
- Storage is Cloudflare D1 (SQL, via the REST API) and R2 (blobs, via S3), behind thin
  `Database` and `BlobStore` protocols. `LINEAGE_BACKEND=local` uses sqlite plus a directory
  under `LINEAGE_LOCAL_DIR` for offline development and tests.
- R2 is the dedicated `nba-asset-lineage` bucket; layout at the bucket root (optional `R2_PREFIX`
  override, empty by default): `raw/<source>/<sha256>.json` (raw feed payloads,
  stored verbatim and indexed in `source_record`) and `published/` (`graph.json`, `graph.svg`,
  `meta.json`).
- `derive` is a pure function of raw payloads + `data/*.json` + code. It rebuilds all derived
  tables with a child-first `DELETE` plus re-insert in one batch request, with fully
  deterministic row ordering.
- The Lineage Load workflow runs weekly (Mondays, cron) and on manual dispatch; `tests.yml` runs pytest
  on push and pull request.
- Strands (per-asset holder timelines) are computed on demand by `lineage/timeline.py`; they are
  never stored.

## Rules

- Never hand-edit derived tables. Fix bad input via `data/corrections.json` and re-run `derive`.
- Unparseable pick text in a transaction description fails the load loudly — it does not get
  silently dropped or guessed at.
- Escalate before any destructive database operation. The one sanctioned exception is `derive`'s
  child-first `DELETE` and reload of the derived tables.
- Python only, managed with `uv`. No Node, no frontend.
- Keep the schema at five data tables (plus the `schema_migrations` bookkeeping table) unless the
  user explicitly agrees to add one.
- Docs live in `README.md`; keep it current when behavior changes.

## Commands

Use `mise` tasks:

```bash
mise run setup      # uv sync
mise run check_db   # confirm D1 and R2 connectivity
mise run migrate    # apply pending migrations
mise run fetch      # pull and store the raw feed
mise run derive     # rebuild derived tables
mise run validate   # check graph invariants
mise run export     # write graph.json
mise run render     # draw graph.svg
mise run publish    # upload graph.json, graph.svg, meta.json to R2
mise run load       # fetch + derive + validate + export + render + publish
mise run test       # run the offline pytest suite
```

## Definition of done

A task is done only when:

- The offline pytest suite passes.
- The Lineage Load workflow (migrate, fetch, derive, validate, export, render, publish) is green in CI.
- README.md reflects any changed behavior or commands.
