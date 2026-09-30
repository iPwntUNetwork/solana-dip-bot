# Panel Security (HTTPS, headers, exposure)

The dashboard is an **authenticated control surface for real money**. Treat it
like an admin console, not a public site.

## What the app already does

- Session cookies: `HttpOnly`, `SameSite=Lax`, `Secure` when `COOKIE_SECURE=true`.
- **No wildcard CORS** — only echoes `ALLOWED_ORIGIN` if you set one.
- Security headers on every response: `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`,
  and a restrictive `Content-Security-Policy` (`frame-ancestors 'none'`,
  `object-src 'none'`, `base-uri 'self'`).
- `Strict-Transport-Security` when `COOKIE_SECURE=true` or `ENABLE_HSTS=true`.
- Optional User-Agent gate (`REQUIRE_UA`) to hide the panel from scanners.
- Login rate-limiting + lockout.

## Required: serve over HTTPS

Never expose the panel over plain HTTP. Put it behind a TLS-terminating reverse
proxy (Caddy is simplest) and bind the app to localhost only.

**Caddy** (`/etc/caddy/Caddyfile`):

```
panel.example.com {
    reverse_proxy 127.0.0.1:62500
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Content-Type-Options "nosniff"
        X-Frame-Options "DENY"
        Referrer-Policy "no-referrer"
    }
}
```

Then set in `.env`:

```sh
COOKIE_SECURE=true
ENABLE_HSTS=true
ALLOWED_ORIGIN=https://panel.example.com
```

## Network exposure

- **Bind to localhost** (`app.run(host="127.0.0.1")`) and let the proxy face the
  internet — or keep it on a VPN/Tailscale and don't expose it at all.
- Firewall: allow 443 only from your IPs if possible; never expose the raw port.
- The `/healthz` endpoint is intentionally reachable without auth (minimal
  payload) so uptime monitors work — it leaks no secrets.

## Checklist

- [ ] Panel served over HTTPS (valid cert, auto-renew)
- [ ] `COOKIE_SECURE=true` and `ENABLE_HSTS=true`
- [ ] App bound to `127.0.0.1`, proxy terminates TLS
- [ ] `ALLOWED_ORIGIN` set to the exact panel origin (or left empty)
- [ ] Strong `ADMIN_PASSWORD`; login lockout verified
- [ ] `REQUIRE_UA` set if you want the panel hidden from scanners
- [ ] Firewall restricts 443 to known IPs where practical
- [ ] `curl -sI https://panel.example.com | grep -i strict-transport` shows HSTS
