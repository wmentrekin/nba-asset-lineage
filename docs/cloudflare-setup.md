# Cloudflare setup

Runbook for the D1 database and R2 storage behind the Lineage Load workflow.

## 1. Create the D1 database

1. Cloudflare dashboard > Storage & Databases > D1 > Create database (for example `nba-asset-lineage`), or
   `npx wrangler d1 create nba-asset-lineage`.
2. Note the database id (a UUID). It becomes `D1_DATABASE_ID`.
3. Do not create tables by hand; `lineage migrate` applies `migrations/` and records them in
   `schema_migrations`.

## 2. Create the API tokens

- **D1 token** (`CLOUDFLARE_API_TOKEN`): My Profile > API Tokens > Create Token > custom, permission
  `Account > D1 > Edit`, limited to this account.
- **R2 token** (`R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`): R2 > Manage API Tokens > Create, permission
  `Object Read & Write`, scoped to the `nba-asset-lineage` bucket only.
- The account id (`CLOUDFLARE_ACCOUNT_ID`) is on the dashboard's account home or in the R2 overview.

R2 is the dedicated `nba-asset-lineage` bucket. Objects live at the bucket root:
`raw/<source>/<sha256>.json` and `published/{graph.json,graph.svg,meta.json}`. (`R2_PREFIX` is an
optional override, empty by default.)

Follow-up (separate repo): when the personal site starts consuming `published/`, it will need its
own read-only R2 token scoped to this bucket.

## 3. GitHub secrets

Repo > Settings > Secrets and variables > Actions:

| Secret | Value |
| --- | --- |
| `CLOUDFLARE_ACCOUNT_ID` | Cloudflare account id |
| `D1_DATABASE_ID` | D1 database id |
| `CLOUDFLARE_API_TOKEN` | D1 Edit token |
| `R2_BUCKET` | `nba-asset-lineage` |
| `R2_ACCESS_KEY_ID` | R2 token access key id |
| `R2_SECRET_ACCESS_KEY` | R2 token secret access key |

`LINEAGE_BACKEND=cloudflare` is a plain env value in the workflow.

## 4. Run locally

```bash
cp .env.example .env     # fill in the Cloudflare values
mise run check_db        # D1 SELECT 1 + R2 marker put/get/delete
mise run migrate
mise run load
```

For an offline run with no credentials set `LINEAGE_BACKEND=local` (data lives under `.local/`).

## 5. Restore with D1 Time Travel

D1 keeps point-in-time history (30 days on the paid plan, 7 on free).

```bash
npx wrangler d1 time-travel info nba-asset-lineage
npx wrangler d1 time-travel restore nba-asset-lineage --timestamp=<unix-timestamp-or-RFC3339>
npx wrangler d1 time-travel restore nba-asset-lineage --bookmark=<bookmark>
```

Restore overwrites the live database in place; the derived tables are rebuilt by the next `derive`
anyway, and `source_record` rows are re-creatable from the content-addressed blobs in `raw/`.

## 6. Scheduled-workflow auto-disable

GitHub disables scheduled workflows on public repos after 60 days without repository activity. The
owner accepted this. To re-enable, use the Enable workflow button on the Actions tab or the link in
GitHub's warning email.

## 7. Supabase archive and decommission checklist

Do this only after the migration PR is merged and the workflow has run green for at least two weeks.

- [ ] Download the Supabase archive artifact and store it
      somewhere durable.
- [ ] Confirm at least 2 weeks of green scheduled runs and that `published/meta.json` is current.
- [ ] Delete the Supabase project.
- [ ] Remove the `DATABASE_URL` repo secret.
- [ ] Disconnect the Supabase GitHub integration, or remove this repo from the Supabase GitHub App.
- [ ] Drop "Supabase Preview" from required status checks in branch protection.
