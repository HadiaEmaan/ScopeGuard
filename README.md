# ScopeGuard

ScopeGuard helps agencies and independent service teams catch unpriced client requests, use a small goodwill allowance intentionally, and get client approval for paid additions.

## Run locally

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000). The app creates `scopeguard.db` on first run.

The login screen lists the judging accounts and their credentials. These shared demo passwords are intentionally public for the hackathon; change them before production deployment.

The demo account is seeded with a realistic project, scope clauses, goodwill allowance, and example requests. Register to create a separate account.

## Platform super-admin

From the project directory, create the platform owner using the local Flask CLI:

```powershell
python -m flask --app app create-super-admin scopeguard@gmail.com
```

Fresh databases seed the judging super-admin as `scopeguard@gmail.com` with password `SuperAdmin123!`; the login screen displays this demo credential. The CLI command remains available to create or reset an account and prompts securely for a password (minimum 12 characters). Super-admin access is not granted by registering a matching email. Replace the shared judging password before production deployment.

Agency and client accounts use the same `/login` page. Open a project workspace to copy its client sign-in link; the link scopes sign-in to that agency’s client accounts. Client passwords are hashed and cannot be viewed again after creation.

## How it works

1. Create a project, add the contract scope one clause per line, and assign a client email and password.
2. Open the project’s **Client portal access** page and share its sign-in link with the client. They use the same login page as the agency; their portal shows only projects assigned to that account.
3. Clients can send written requests with an optional microphone recording or audio attachment. The agency sees the request, playable voice note, clause match, estimate, goodwill use, margin impact, and reply drafts in the project workspace.
4. Send a warm, balanced, or firm reply draft—or write a custom reply—and deliver it with an approval link directly to the portal. Clients can approve the add-on, trade an existing scope item, or defer it from the portal conversation.
5. Approved request value appears as protected revenue; pending add-ons appear as at-risk value. Portal delivery is in-app and does not send email.

The local heuristic analyzer works without external services. To enable optional OpenAI-compatible analysis, set `LLM_API_KEY` and optionally `LLM_BASE_URL` and `LLM_MODEL` in the environment. If the provider is unavailable or returns invalid data, the built-in analyzer remains in use.

## Deployment

Deploy with a Python 3.10+ runtime and the included `Procfile`. Configure a persistent disk/volume and set `DATABASE_PATH` to a file on it if your host has ephemeral storage. Set a long random `SECRET_KEY`; set `COOKIE_SECURE=1` when serving exclusively over HTTPS. Optional LLM settings are documented in `.env.example`.

### Vercel

Vercel detects the Flask entrypoint in `app.py`; the `Procfile` is for other hosts. Vercel serves the app images from `public/static/`. On Vercel, ScopeGuard places its SQLite database and uploaded audio under the function's temporary directory to avoid read-only filesystem errors. That storage is ephemeral and is not shared reliably between serverless instances, so this setup is for a judge/demo deployment only. Use a host with a persistent volume or move to managed database and file storage before production use. Configure a stable, random `SECRET_KEY` in Vercel's project environment variables.

## Verification checklist

- [ ] Login with the one-click demo button.
- [ ] Open the seeded project and try each sample message.
- [ ] Analyze a paid feature; confirm a shareable approval URL and pending history row.
- [ ] Open the link in a private browser window, approve the add-on, and check dashboard protected revenue.
- [ ] Repeat with swap and defer; confirm the selected outcome in request history.
- [ ] Register a new account, create a project, and analyze a request.
- [ ] Create a project with client credentials; copy the sign-in link from its Client portal access page and confirm client sign-in works on `/login`.
- [ ] Sign in as the seeded super-admin, add an agency admin, and confirm the platform-wide account and revenue totals.
- [ ] Reset a client password from its project workspace and confirm the new password works on the shared login page.
- [ ] Sign in with the demo client credentials, send a written request and a voice note, and play the recording from both portals.
- [ ] Send a reply and approval link from the agency workspace; confirm both appear in the client conversation and test approve, swap, and defer.
