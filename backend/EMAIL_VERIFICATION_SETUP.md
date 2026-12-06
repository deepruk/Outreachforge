# CRM email verification setup

RohenceFlow uses a Reacher HTTP API from the backend. The Reacher service must be reachable **from the deployed backend**, not only from a developer's laptop.

Set these backend environment variables:

- `REACHER_BASE_URL`: Base URL of the Reacher service, without the API path (for example, `http://reacher:8080` on a private service network).
- `REACHER_API_VERSION`: Optional; defaults to `v1`. Set to `v0` only when using an older Reacher server that exposes `/v0/check_email`.
- `REACHER_API_KEY`: Optional for a self-hosted Reacher instance; set the API token when using an authenticated Reacher endpoint.

The worker calls `POST /{version}/check_email` with one address at a time. It uses a small bounded concurrency and saves progress/results in MongoDB. Jobs are resumed after backend restarts. No verification is run automatically on ordinary CRM imports.

## Upload and retention behavior

- CSV uploads are limited to 15 MB and 25,000 unique email addresses.
- The CSV must contain an Email column.
- The original upload is stored in MongoDB GridFS and remains available until the user explicitly chooses **Delete uploaded file**.
- Deleting the uploaded CSV removes only its GridFS file. Job history, verification results, and CRM leads remain.
- Completed jobs can be exported as a CSV containing email, validation status, and checked timestamp.

## Deployment note

A Reacher server running at `localhost` on a personal computer is not reachable by a cloud-hosted RohenceFlow backend. Use a reachable private service URL or a secured, stable hosted endpoint. Keep API credentials in backend environment variables; never expose them in frontend code.
