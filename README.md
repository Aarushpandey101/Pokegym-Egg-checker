# gym-watch

Polls the Pokemon GO map API for one gym and pushes an alert to your phone
when an egg spawns and again when it hatches.

## Deploy on Render

1. Push these four files to a GitHub repo.
2. Render → New → Blueprint → pick the repo → Apply. (Or New → Web Service,
   Python, build `pip install -r requirements.txt`, start the gunicorn line
   from render.yaml.)
3. Set `NTFY_TOPIC` to a random string, e.g. `pogo-9f2k3x`.
4. Open `https://ntfy.sh/pogo-9f2k3x` in the ntfy app on your phone
   (iOS/Android) and subscribe.
5. Hit `https://<your-app>.onrender.com/test` — you should get a phone push.
6. Hit `/check` to poll once by hand and see the raw result.

## Env vars

| var | default | meaning |
| --- | --- | --- |
| `NTFY_TOPIC` | — | required for phone push |
| `TARGET_LAT` / `TARGET_LNG` | your gym | coordinates |
| `GYM_ID` | your gym's fort id | exact gym match |
| `GYM_NAME` | — | optional name filter if the id stops matching |
| `MAX_MATCH_M` | 150 | proximity fallback radius |
| `POLL_SECONDS` | 60 | poll interval |
| `ACTIVE_START_HOUR` / `ACTIVE_END_HOUR` | 5 / 23 | local hours to alert |
| `MIN_TIER` | 1 | ignore eggs below this tier |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | — | optional |
| `SMTP_HOST` / `SMTP_USER` / `SMTP_PASS` / `MAIL_TO` | — | optional email |
| `WEBHOOK_URL` | — | optional generic POST |

## Notes

- Free tier sleeps after 15 min idle; the app pings itself every 10 min to stay awake.
- State is a local JSON file, so a redeploy can re-send an alert that was already sent. Harmless.
- Eggs live ~20 min, so a 60s poll catches every one.
- If Niantic renames a GraphQL field, the app silently falls back to the smaller query and the hatch message says "boss unknown" instead of the species.