# Sign-in and remote access

## Sign-in

One operator account per install. Its password is `KRIFLOW_PASSWORD`: at every start the api
stores a scrypt hash of it (a salt of its own, in `swarmify.db`) unless the stored hash already
matches, so changing it in `.env` and restarting changes the password and signs every browser
out. Once stored, the variable may be dropped natively and the password stays; with none set or
stored there is no sign-in, which is right only on `127.0.0.1`.

- The skin shows a sign-in page that asks only for the password. `POST /api/session`
  (`{"password"}`) sets the session cookie, a random id signed with the install's secret, valid
  30 days on that browser: HttpOnly, SameSite Lax, and Secure when the request came over https
  (directly or with `X-Forwarded-Proto: https` from a proxy). `GET /api/session` says whether
  the browser is signed in; `DELETE /api/session` signs out, which ends that session on the
  server too. Ten wrong passwords within 15 minutes are answered 429 with `Retry-After` until the
  oldest leaves the window.
- Every other `/api` path and `/mcp` answers 401 without a session; the skin's static files and
  `/api/health` stay open.
- API tokens are for the MCP server and scripts, so tools never hold the password. The API
  tokens row of any world's Settings page (tokens are the install's, not the world's) creates
  one with a name and shows it once (`POST /api/tokens`); only its SHA-256 is kept. The Sign-in
  row below it signs the browser out. `GET /api/tokens` lists them without secrets,
  `DELETE /api/tokens/<id>` revokes one at once. A token opens only the MCP server over HTTP,
  `/mcp` (Streamable HTTP, stateless, the same tools as `kriflow-mcp`), sent as
  `Authorization: Bearer <token>`; the rest of the API refuses it, but for `/api/drain` (the
  deploy command) and `/api/skill-packs` (the operator's install and pin commands), which a
  token of the whole server reaches. For Claude Code:
  `claude mcp add --transport http kriflow http://<host>:8000/mcp --header "Authorization: Bearer swm_..."`.
- Upgrading from basic auth needs no step: the `KRIFLOW_PASSWORD` already in `.env` becomes the
  operator password on the first start, and the browser asks for it once on the new sign-in page
  (no user name).

### Reaching an install over Tailscale

Tailscale puts your devices on a private network, so a phone away from home reaches the install
without opening a port on the router.

1. Install Tailscale on the host and on each device you use, signed in to the same tailnet
   (`curl -fsSL https://tailscale.com/install.sh | sh`, then `sudo tailscale up` on Debian; the
   app on a Mac or phone).
2. The install is now at `http://<host name>:8000` from those devices (MagicDNS), as on the LAN.
3. For https, turn on HTTPS certificates in the tailnet's admin console and run
   `sudo tailscale serve --bg 8000` on the host: the install is at
   `https://<host name>.<tailnet>.ts.net` with a real certificate, and the session cookie is
   Secure there. `tailscale serve status` shows it, `tailscale serve --https=443 off` stops it.
4. To keep it off the LAN, set `KRIFLOW_BIND=127.0.0.1` in `.env`: only `tailscale serve` on the
   host reaches it then.

Do not use `tailscale funnel`, which publishes the install to the whole internet. Set
`KRIFLOW_BASE_URL` to the address you open, so Slack links point there. Push notifications need
this https address ([Push notifications](notifications.md#push-notifications)).

Back to the [README](../README.md).
