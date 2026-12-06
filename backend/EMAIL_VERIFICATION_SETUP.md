# Rohence Verify setup

RohenceFlow includes its own native email verification engine. No Reacher URL,
API key, third-party verification API, or per-email API subscription is needed.

## How verification works

1. Syntax validation normalizes and checks the address.
2. DNS/MX lookup checks whether the domain can receive mail (including implicit MX fallback).
3. Disposable and role-based addresses are flagged as risky.
4. SMTP checks connect to the recipient domain and issue EHLO, MAIL FROM, and RCPT TO commands. No message body is sent and no email is delivered.
5. A random recipient probe helps identify catch-all domains. Catch-all addresses are marked risky; ambiguous provider responses are marked unknown.

SMTP checks are best-effort. Providers may block probes, rate-limit connections, use catch-all behavior, or deliberately hide mailbox existence. A "safe" result means the server accepted the recipient probe and did not accept the random catch-all probe; it is not a guarantee of inbox ownership or future delivery.

## Network requirements

The backend host must allow outbound DNS (UDP/TCP 53) and SMTP to recipient mail servers (TCP 25). Some cloud platforms block outbound port 25. If the backend cannot reach recipient MX servers, results will be unknown/risky; do not interpret that as invalid. Confirm outbound SMTP access before relying on this feature at scale.

Use conservative verification volume and concurrency. SMTP checks are not message sends, but repeated probing can trigger provider defenses. Increase concurrency only after observing provider responses and host limits.

## Upload and retention behavior

- CSV uploads are limited to 15 MB and 25,000 unique email addresses.
- The CSV must contain an Email column.
- The original upload is stored in MongoDB GridFS and remains available until the user explicitly chooses **Delete uploaded file**.
- Deleting the uploaded CSV removes only its GridFS file. Job history, verification results, and CRM leads remain.
- Completed jobs can be exported as a CSV containing email, validation status, and checked timestamp.
- Normal CRM imports do not automatically run verification; a user must upload a verification CSV.

## Status meanings

- **Safe:** SMTP accepted the address and did not accept the random catch-all probe.
- **Invalid:** syntax/domain failure or a clear mailbox-not-found SMTP response.
- **Risky:** role-based, disposable, catch-all, or SMTP policy-rejected.
- **Unknown:** SMTP/DNS checks were blocked, timed out, or inconclusive.

The disposable-domain list is a starter list maintained in `backend/services/email_verifier.py`; keep it updated as providers change.
