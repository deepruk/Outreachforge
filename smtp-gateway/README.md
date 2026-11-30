# Rohenceflow Gmail SMTP Gateway

A small Cloudflare Worker that proxies authenticated HTTPS send/test requests to Gmail SMTP over an outbound TLS TCP socket. It does not store Gmail credentials or message content.

## Prerequisites

- A Cloudflare account with Workers enabled.
- A Gmail or Google Workspace account where 2-Step Verification and App Passwords are available.
- A Worker runtime that permits outbound TCP sockets to `smtp.gmail.com:465`. Cloudflare's TCP sockets API documents port 25 as blocked; this implementation uses implicit TLS on 465.
- A shared random gateway token configured as a Worker secret and as a Render backend environment variable.

## Deploy

From this directory:

```bash
npm install
npx wrangler secret put GATEWAY_TOKEN
npm run deploy
```

Use a long random secret (at least 32 random bytes). Do not commit it.

Verify:

```bash
curl https://<worker-name>.<account-subdomain>.workers.dev/health
```

## API

All POST routes require `Authorization: Bearer <GATEWAY_TOKEN>`.

### Test SMTP authentication

`POST /v1/test`

```json
{
  "email": "sender@gmail.com",
  "app_password": "16-character-app-password"
}
```

### Send a message

`POST /v1/send`

```json
{
  "email": "sender@gmail.com",
  "app_password": "16-character-app-password",
  "to": "recipient@example.com",
  "raw_message_b64": "<base64-encoded RFC 5322 message>",
  "message_id": "<message-id>"
}
```

The Worker only connects to `smtp.gmail.com:465`; callers cannot select arbitrary hosts or ports. It uses SMTP AUTH LOGIN, MAIL FROM, RCPT TO, DATA, and QUIT. It does not retry a send when SMTP acceptance is uncertain.

## Render backend configuration

Set these on the existing FastAPI web service:

- `SMTP_GATEWAY_URL`: the Worker origin, e.g. `https://rohenceflow-gmail-smtp-gateway.<subdomain>.workers.dev`
- `SMTP_GATEWAY_TOKEN`: exactly the same random token set as Worker secret `GATEWAY_TOKEN`

The backend sends credentials to the Worker over HTTPS per request. The Worker does not persist them. Keep existing IMAP settings and reply sync on Render.

## Security and operational notes

- Never place Gmail App Passwords in Worker variables, source code, logs, URLs, or frontend code.
- The Render backend remains responsible for user authorization and selecting the sender record belonging to the authenticated user.
- Use encrypted-at-rest storage for SMTP and IMAP passwords in MongoDB. This Worker does not solve encryption of credentials already stored by the application.
- Configure a Cloudflare rate limit for the Worker endpoint if available on the account plan.
- Start with one test mailbox and a single test email. Validate actual delivery before enabling campaigns.
- The current gateway enforces a 5 MiB raw-message limit. It is intended for text/HTML campaign emails, not large attachments.
- Cloudflare Worker free quotas, SMTP socket support, and Gmail account limits apply. Free hosting is not a guarantee of unlimited sending.
