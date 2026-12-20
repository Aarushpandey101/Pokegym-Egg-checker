# gym-watch

Polls the Pokemon GO map API for one gym and alerts when an egg spawns and
again when it hatches. Authenticated ntfy is the primary channel; Resend email
via HTTPS is attempted immediately if ntfy fails.

## Deploy on Render

1. Deploy the repository as a Python web service using the existing
   `render.yaml` configuration.
2. Create an ntfy.sh account, create a topic, and generate an access token.
3. Set `NTFY_TOPIC` and `NTFY_TOKEN` in Render. Subscribe to the topic in
   the ntfy app while signed into the same ntfy account.
4. Create a Resend account, verify a sender domain/address, and create an API key.
   Set RESEND_API_KEY, RESEND_FROM, and MAIL_TO in Render so email can act as
   the immediate HTTPS fallback if ntfy returns an error or is rate-limited.
5. Open `https://<your-app>.onrender.com/test`. It returns success only when
   ntfy or Resend accepts the test alert.
6. Use `/check` to poll once by hand and inspect the latest result.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `NTFY_TOPIC` | — | ntfy topic name |
| `NTFY_TOKEN` | — | ntfy access token; required for authenticated ntfy delivery |
| `RESEND_API_KEY` | — | Resend API key |
| `RESEND_FROM` | — | Verified sender, e.g. alerts@your-verified-domain.com |
| `MAIL_TO` | — | Destination email address |
| `TARGET_LAT` / `TARGET_LNG` | gym coordinates | Gym coordinates |
| `GYM_ID` | configured gym ID | Exact gym match |
| `GYM_NAME` | — | Optional name filter if the ID stops matching |
| `MAX_MATCH_M` | 150 | Proximity fallback radius |
| `POLL_SECONDS` | 60 | Poll interval |
| `ACTIVE_START_HOUR` / `ACTIVE_END_HOUR` | 5 / 23 | Local hours to alert |
| `MIN_TIER` | 1 | Ignore eggs below this tier |

## Delivery and expiry

- ntfy is tried first. On any ntfy failure, Resend email over HTTPS is attempted immediately.
- If ntfy returns HTTP 429, its Retry-After value is respected for the
  lifetime of the running process; attempts during that cooldown go directly
  to Resend. If both providers fail, the next normal poll retries while the
  alert is still relevant. There is no delayed queue.
- Egg alerts expire at the egg's hatch time. Hatch alerts expire at raid end
  (`hatchTime + RAID_LENGTH_MIN`). An expired alert is never sent later.
- An event is marked delivered only after ntfy or Resend accepts it. This
  confirms provider acceptance, not that a phone or inbox displayed it.
- Render's local JSON state may be lost on a redeploy, so an already-sent
  alert can occasionally be repeated after a restart.
- The free tier may sleep after inactivity; the app pings itself every
  10 minutes to help keep the service awake.
- If Niantic renames a GraphQL field, the app falls back to a smaller query
  and the hatch message may say "boss unknown" instead of the species.
