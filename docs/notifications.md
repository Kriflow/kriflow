# Notifications

## Notifications

Each world has at most one Channel: a Slack incoming webhook, set on the world's settings page
(`/worlds/<id>/settings`). A Notification goes out when a gate opens (a budget pause is a gate of
kind `budget`), on `budget.warning` at 80 percent, and when a run is done, failed or aborted. Each
message carries a deep link: gates to `/gates`, everything else to the run timeline.

- `KRIFLOW_BASE_URL` (default `http://localhost:8000`) is where the links point; set it to the
  address you open the app at, such as `http://mac-mini.local:8000`.
- `GET` and `PUT /api/worlds/<id>/notifications` (`{"slack_webhook": "https://hooks.slack.com/..."}`,
  blank removes it) read and set the webhook. The URL is a credential: it is returned only as
  scheme, host and its last four characters. `POST /api/worlds/<id>/notifications/test` posts a
  test message (409 with no webhook, 502 when Slack refuses).
- `packages/notifications` holds `Notifications`, the Slack adapter of the Runs Notifier port, and
  `FakeSlack`, a real HTTP server on localhost that tests point the webhook at. A Slack outage is
  logged and never fails a run; the event is still on the world's stream.
- To get a webhook: create a Slack app at api.slack.com/apps, turn on Incoming Webhooks, add one
  to your channel and paste its URL into the settings page.

### Push notifications

Web Push is the second adapter of the same Notifier port: every browser the operator turns it on
in (Settings, Notifications) gets a system notification when a gate opens (title: the run's
name, body: the gate's ask, a tap opens the gate), when a run fails, when a budget warns or is
spent, and for each new Needs-you notice (sign-in, outcomes, visibility, network; checked every
minute). One notification per gate; a later one for the same gate or run replaces it. Each device
switches the four kinds (gates, failures, budget, notices) on or off.

- Needs https (the Tailscale address in [Sign-in](sign-in.md#reaching-an-install-over-tailscale)) or `localhost`. On an iPhone or iPad it works only in
  the installed app (Share, Add to Home Screen, iOS 16.4 or later); Settings says so there.
- The server signs pushes with a VAPID key pair. Without env it makes one on first start and keeps
  it in `<data_dir>/vapid.json` (mode 600); the private key never leaves the server. To pin a pair
  instead, `uv run python tools/vapid_keys.py` prints `KRIFLOW_VAPID_PUBLIC_KEY`,
  `KRIFLOW_VAPID_PRIVATE_KEY` and `KRIFLOW_VAPID_SUBJECT` lines for `.env`. Changing the pair
  ends every subscription; each device turns it on again.
- `KRIFLOW_VAPID_SUBJECT` is the contact push services may write to, `mailto:you@example.com`
  or an https URL. Unset, it is the https origin of `KRIFLOW_BASE_URL`, else a localhost
  placeholder Apple may refuse: set it for iPhones.
- `GET /api/push/key` is the public key; `GET`, `POST /api/push/subscriptions` and
  `PATCH`, `DELETE /api/push/subscriptions/<id>` list, add (the browser's `PushSubscription` and a
  label), switch kinds and remove devices; `POST /api/push/test/<id>` sends a test (404 when the
  browser has dropped it, 502 when the push service refuses). A 404 or 410 from the push service
  deletes the subscription. Endpoints, keys and payloads are never returned or logged.

Back to the [README](../README.md).
