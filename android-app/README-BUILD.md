# MafiaBOT — Android app build guide

A biometric-locked viewer for your private DipBot panel. It sends the exact
required User-Agent, stores your server URL + login encrypted on-device, and
auto-logs-in to the panel. No data ever goes anywhere except your server.

## Build it (10 min, one time)

1. Install **Android Studio** (any recent version) on any computer.
2. Copy this `android-app` folder to that computer.
3. Open Android Studio → **Open** → select the `android-app` folder.
4. Let Gradle sync finish (downloads dependencies automatically).
5. Plug in your phone with **USB debugging** on (or create an emulator), then
   press **Run ▶** — the app installs directly. Or build an APK to keep:
   **Build → Build App Bundle(s) / APK(s) → Build APK(s)**, then find it at
   `app/build/outputs/apk/debug/app-debug.apk` and send it to your phone.

## First run

1. Open the app → enter your panel URL, e.g. `http://YOUR-VPS-IP:8000`
   (use `https://...` once you're behind Tailscale/HTTPS — see below).
2. Enter the `ADMIN_USER` / `ADMIN_PASS` from your server's `.env`.
3. Save → authenticate with fingerprint/PIN → panel loads, already logged in.

Menu (⋮): **Settings** to change URL/creds, **Log out** to kill the session.

## Security notes (read before real money)

- The app is only as secure as the connection: over plain `http://`, your
  password travels unencrypted (fine on trusted networks, bad on public Wi-Fi).
- **Recommended:** install **Tailscale** on the VPS + your phone (free, 5 min).
  Then bind the panel to localhost, and point the app at the Tailscale
  `https://vps-name:8000` URL — WireGuard-encrypted, zero public ports.
- Alternative: Caddy/nginx + a domain with Let's Encrypt, and set
  `COOKIE_SECURE=true` in `.env`.
- Auto-login only fires on your exact saved host — creds can't leak elsewhere.
- `allowBackup=false`: encrypted creds never leave the device via backups.
