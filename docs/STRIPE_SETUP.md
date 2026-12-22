# Stripe test mode: setup steps (milestone M5)

**Status: not done.** The Stripe wrapper has only been tested with stubs. Rafael does these
steps, because they need an account and keys that only they should enter.

Rules: test keys only (`sk_test_` or `rk_test_`; the code refuses anything else). Type keys
into `.env` yourself. Never paste one into a chat, a commit or a screenshot.

Dashboard and CLI details were checked against docs.stripe.com on 2026-12-22. Menus move, so
trust the linked pages over this file.

## 1. Sandbox and key

1. Create an account at https://dashboard.stripe.com/register . You do not need to
   activate live payments.
2. Click the account picker > **Switch to sandbox** > **Create sandbox**
   (https://docs.stripe.com/sandboxes/dashboard/manage). A banner shows you are in a sandbox.
3. Inside the sandbox, open **Developers > API keys** and reveal the secret key. It must
   start with `sk_test_`. If it starts with `sk_live_`, stop: you are not in the sandbox.
4. Open `.env` in an editor and set:

   ```
   AGENTSPEND_PAYMENT_PROVIDER=stripe
   STRIPE_SECRET_KEY=<paste the test key here yourself>
   ```

5. Check git will not commit it. This must print `.env`:

   ```powershell
   git check-ignore .env
   ```

## 2. The live round-trip test

pytest reads the key from the shell, not from `.env`. This prompt keeps it out of your
command history:

```powershell
$k = Read-Host "Stripe TEST key" -AsSecureString
$env:STRIPE_SECRET_KEY = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($k))
uv run pytest -m stripe_live_test -v
Remove-Item Env:STRIPE_SECRET_KEY
```

Expect 1 passed. It places an £8.50 test hold, repeats it with the same key and gets the
same PaymentIntent back, then captures £7.00.

## 3. The demo against Stripe

Start from a fresh database, because holds made by the fake provider do not exist at Stripe:

```powershell
Remove-Item data\db\agentspend.db* -ErrorAction SilentlyContinue
uv run agentspend seed
uv run agentspend serve
```

`http://127.0.0.1:8000/healthz` should say `"provider":"stripe"`. In a second terminal:

```powershell
uv run agentspend demo --agent-key as_agt_...
```

Expect 12/12. The demo client waits 10 seconds per call; a slow connection could exceed
that. In the sandbox Dashboard under Payments, the £8.50 payment should be **Succeeded** and
the three £13.00 ones **Uncaptured**.

## 4. Webhooks

1. Install the Stripe CLI from https://docs.stripe.com/cli/install and open a new terminal.
2. `stripe login`, and choose the **sandbox** in the browser page that opens.
3. Start forwarding, and leave it running:

   ```powershell
   stripe listen --all-snapshot --forward-to localhost:8000/v1/webhooks/stripe
   ```

   `--all-snapshot` needs CLI v1.51.0 or later; on an older version leave it out. This app
   reads snapshot events (the full object), not thin ones.
4. It prints a secret starting with `whsec_`. Put it in `.env` as `STRIPE_WEBHOOK_SECRET`
   and restart `agentspend serve`; settings are read once, at startup.
5. Send a generic event. The listen window should show `200`:

   ```powershell
   stripe trigger payment_intent.canceled
   ```

   This cancels a payment the CLI makes up, so the app records it and changes nothing.
6. Now the test that matters: cancel one of OUR holds. In the Dashboard open an Uncaptured
   £13.00 payment and cancel it. On the agentspend dashboard that payment should turn
   **voided** and the holds balance should drop by £13.00.

## 5. When it works

- Tick M5 in `docs/PLAN.md` and add a `docs/LOG.md` entry with what you saw.
- Change the "never been run against Stripe" lines in `README.md`.
- Set `AGENTSPEND_PAYMENT_PROVIDER=fake` again for everyday work.

## If something fails

| Symptom | Likely cause |
| --- | --- |
| `STRIPE_SECRET_KEY must be a TEST key` | wrong key; get the one inside the sandbox |
| Webhook returns 400 `bad signature` | the `whsec_` value is not the one from this `stripe listen`, or the server was not restarted |
| Payment `failed`, trace says `provider declined` | hover over the reasons column on the dashboard for the code |
| 503 `provider_outcome_unknown` | a timeout; retry after 2 minutes with the same key, or run `uv run agentspend recover` |
| Error about an unknown parameter | the pinned `stripe` package and the account's API version may disagree; look at `create_hold` in `payments/provider.py` |
