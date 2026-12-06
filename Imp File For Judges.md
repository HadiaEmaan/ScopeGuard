# ScopeGuard

ScopeGuard helps agencies and independent service teams catch unpriced client requests, use a small goodwill allowance intentionally, and get client approval for paid additions.

## Demo Credentials

Use the **One-Click Demo Agency Login** button on `/login`, or sign in manually with any of the accounts below:

| Role | Email | Password | Notes |
| :--- | :--- | :--- | :--- |
| **Agency Admin** | `demo@scopeguard.app` | `demo1234` | Pre-seeded project, scope clauses, goodwill buffer, analyzer & reply drafts |
| **Client Portal** | `client@northstar.studio` | `client1234` | Client portal to submit requests/voice notes and Approve, Swap, or Defer |
| **Platform Super-Admin** | `scopeguard@gmail.com` | `ScopeGuard@2026` | Create via local CLI command below before signing in on `/login` |

## Run locally

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python app.py