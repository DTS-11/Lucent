# Polar billing setup

Lucent reads entitlements from the `subscriptions` table. There are no Polar
product or price IDs in the application code, so plan changes are made in Polar
and mirrored into the existing numeric `tier` column.

## Products and prices

| Plan | Stored tier | Polar product / price | Cadence |
|---|---:|---|---|
| Free | `0` | No paid product required | — |
| Plus | `1` | **Plus — $7/month** | Monthly |
| Pro | `2` | **Pro — $15/month** | Monthly |

- Rename the existing paid tier-1 product and price from Basic to **Plus** and
  set its price to **$7/month**.
- Set the tier-2 product/price to **Pro — $15/month**.
- Keep the tier values `0` / `1` / `2`. Existing tier-1 subscribers keep their
  entitlement and conceptually become Plus subscribers; no database migration
  or backfill is needed.
- Point checkout/return links at `https://trylucentbot.vercel.app/pricing`
  (configurable in the bot via `UPGRADE_URL`, read in `utils.config.UPGRADE_URL`).

## Subscription fields the bot relies on

`subscriptions` must be populated with:

- `tier` — `0`, `1` or `2`.
- `status` — `active`, `cancelled`/`canceled`, or `expired`.
- `current_period_end` — used to decide whether paid access continues. A
  cancellation **inside** the paid period remains entitled until this timestamp;
  expiration after it falls back to Free.
- `cancel_at_period_end` — informational, shown in `@Lucent premium`.

The companion `lucent-dashboard` exposes `POST /api/webhooks/polar`, which
verifies Standard Webhooks signatures (`webhook-id`, `webhook-timestamp`,
`webhook-signature`) and writes `subscriptions` + `polar_webhook_events`
atomically in a single PostgreSQL transaction (requiring migrations through
`0010_webhook_idempotency_fks_and_dedupe.sql`). Tiers are cached in memory for
five minutes in the bot, so synced changes take effect within that window (or
immediately after a restart). No product-name strings are stored in the database,
so plan renames are display-layer changes only.
