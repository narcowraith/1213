# Lovense Discord Bot

Everything is done inside Discord: QR pairing, control panels, patterns, presets,
permission requests and approvals.

## One-time setup (the only things outside Discord)
1. **Discord**: create an application + bot at the Discord Developer Portal, copy the token, invite it with the `bot` and `applications.commands` scopes.
2. **Lovense**: create a developer account, get your **developer token**, and set the **callback URL** to
   `https://YOUR_DOMAIN/lovense/callback/YOUR_CALLBACK_KEY`
   (the bot listens on `PORT`; put it behind HTTPS, e.g. a reverse proxy, Cloudflare Tunnel or ngrok for testing).
3. `cp .env.example .env`, fill it in, then:
   ```
   pip install -r requirements.txt
   export $(grep -v '^#' .env | xargs)
   python bot.py
   ```
4. In your server run `/lovense_hub` once to post the permanent menu (or anyone can use `/lovense`).

## Using it
- **Connect my toys**: scan the QR in the embed with the Lovense Remote app (phone must stay on with the toys connected).
- **My toys / /control**: toy picker, function picker, 0–20 intensity, ➖/➕, Stop, Timing modal (duration + on/off loop), Pattern modal, Presets (pulse/wave/fireworks/earthquake).
- **Control someone**: pick a user. If they haven't allowed you, you can send a request; they approve in a modal with their own limits.
- **Permissions**: add/revoke controllers, set max intensity, max minutes per command and expiry, and lock all control instantly.
- `/stop` always works for you.

## Notes
- Presets can't be intensity-capped by the API, so they're hidden from limited controllers.
- Battery/status shown is whatever Lovense last reported via the callback.
- Custom pattern limits (step count etc.) follow Lovense's API; check their current docs if a pattern is rejected.
