import json
import math
import os
import re
import secrets
import sqlite3
import tempfile
import urllib.error
import urllib.request
import uuid
import click
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import (
    Flask, abort, flash, g, redirect, render_template, request, send_from_directory,
    session, url_for
)
from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
VERCEL_RUNTIME = (
    os.environ.get("VERCEL", "").lower() in ("1", "true", "yes")
    or bool(os.environ.get("VERCEL_ENV"))
)


def runtime_path(env_name, local_default):
    configured = os.environ.get(env_name)
    if not VERCEL_RUNTIME:
        return Path(configured) if configured else local_default
    if configured and Path(configured).is_absolute():
        return Path(configured)
    return Path(tempfile.gettempdir()) / (configured or local_default.name)


DATABASE = str(runtime_path("DATABASE_PATH", ROOT / "scopeguard.db"))
UPLOAD_FOLDER = runtime_path("UPLOAD_FOLDER", ROOT / "uploads" / "audio")
app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0").lower() in ("1", "true", "yes"),
    MAX_CONTENT_LENGTH=16 * 1024 * 1024,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    is_super_admin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS client_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agency_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(agency_user_id, email)
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    client_name TEXT NOT NULL,
    original_budget REAL NOT NULL,
    hourly_rate REAL NOT NULL,
    target_margin_pct REAL NOT NULL,
    goodwill_allowance REAL NOT NULL DEFAULT 0,
    goodwill_used REAL NOT NULL DEFAULT 0,
    scope_clauses TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    client_message TEXT NOT NULL,
    verdict TEXT NOT NULL,
    matched_clause TEXT NOT NULL,
    estimated_hours REAL NOT NULL,
    extra_cost REAL NOT NULL,
    timeline_days INTEGER NOT NULL,
    margin_after_pct REAL NOT NULL,
    goodwill_cost REAL NOT NULL DEFAULT 0,
    token TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending',
    swap_clause TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS portal_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sender_role TEXT NOT NULL CHECK(sender_role IN ('agency', 'client')),
    sender_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'reply' CHECK(kind IN ('reply', 'approval', 'request')),
    request_id INTEGER REFERENCES requests(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);
"""

DEMO_EMAIL = "demo@scopeguard.app"
DEMO_PASSWORD = "demo1234"
DEMO_SUPER_ADMIN_EMAIL = "scopeguard@gmail.com"
DEMO_SUPER_ADMIN_PASSWORD = "SuperAdmin123!"


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db():
    if "db" not in g:
        db_path = Path(DATABASE)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(str(db_path), timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        g.db.execute("PRAGMA journal_mode = WAL")
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def seed_demo(db):
    user = db.execute("SELECT id FROM users WHERE email = ?", (DEMO_EMAIL,)).fetchone()
    if user:
        return
    cur = db.execute(
        "INSERT INTO users(email, password_hash, created_at) VALUES (?, ?, ?)",
        (DEMO_EMAIL, generate_password_hash(DEMO_PASSWORD), utcnow()),
    )
    user_id = cur.lastrowid
    cur = db.execute(
        """INSERT INTO projects
        (user_id,title,client_name,original_budget,hourly_rate,target_margin_pct,
         goodwill_allowance,goodwill_used,scope_clauses,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (user_id, "Northstar Studio Website", "Northstar Studio", 12000, 125, 40,
         300, 75,
         "Design and build up to 8 responsive marketing pages\n"
         "One initial visual direction and up to 2 revision rounds per page\n"
         "Contact form integrated with the client's existing email platform\n"
         "Launch support and bug fixes for 14 days after delivery",
         utcnow()),
    )
    project_id = cur.lastrowid
    samples = [
        ("Could you make the headline a little shorter on the home page?", "goodwill", "One initial visual direction and up to 2 revision rounds per page", 0.6, 75, 0, 39.6, 75),
        ("Can we add a searchable directory with filters for all our partner locations?", "out_of_scope", "No contract clause covers a searchable partner directory or filtering feature.", 12, 1500, 2, 32.5, 0),
        ("Please connect the contact form to our existing email platform as planned.", "in_scope", "Contact form integrated with the client's existing email platform", 0.5, 0, 0, 40.0, 0),
    ]
    for message, verdict, clause, hours, cost, days, margin, goodwill in samples:
        db.execute(
            """INSERT INTO requests(project_id,client_message,verdict,matched_clause,
            estimated_hours,extra_cost,timeline_days,margin_after_pct,goodwill_cost,
            token,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (project_id, message, verdict, clause, hours, cost, days, margin, goodwill,
             secrets.token_urlsafe(24), "pending" if verdict == "out_of_scope" else "analyzed", utcnow()),
        )
    db.commit()


def seed_demo_portal(db):
    agency = db.execute("SELECT id FROM users WHERE email=?", (DEMO_EMAIL,)).fetchone()
    if not agency:
        return
    project = db.execute(
        "SELECT * FROM projects WHERE user_id=? ORDER BY id LIMIT 1", (agency["id"],)
    ).fetchone()
    if not project:
        return
    email = "client@northstar.studio"
    client = db.execute(
        "SELECT id FROM client_users WHERE agency_user_id=? AND email=?",
        (agency["id"], email),
    ).fetchone()
    if client:
        client_user_id = client["id"]
    else:
        cur = db.execute(
            """INSERT INTO client_users(agency_user_id,email,password_hash,created_at)
            VALUES (?,?,?,?)""",
            (agency["id"], email, generate_password_hash("client1234"), utcnow()),
        )
        client_user_id = cur.lastrowid
    if not project["client_user_id"]:
        db.execute(
            "UPDATE projects SET client_user_id=? WHERE id=?",
            (client_user_id, project["id"]),
        )
    samples = db.execute(
        "SELECT id,client_message,token,verdict FROM requests WHERE project_id=?",
        (project["id"],),
    ).fetchall()
    for item in samples:
        existing = db.execute(
            """SELECT 1 FROM portal_messages
            WHERE project_id=? AND request_id=? AND sender_role='client' AND kind='request'""",
            (project["id"], item["id"]),
        ).fetchone()
        if not existing:
            db.execute(
                """INSERT INTO portal_messages(project_id,sender_role,sender_id,body,kind,
                request_id,created_at) VALUES (?,?,?,?,?,?,?)""",
                (project["id"], "client", client_user_id, item["client_message"],
                 "request", item["id"], utcnow()),
            )
        if item["verdict"] == "out_of_scope":
            existing_approval = db.execute(
                """SELECT 1 FROM portal_messages WHERE project_id=? AND request_id=?
                AND sender_role='agency' AND kind='approval'""",
                (project["id"], item["id"]),
            ).fetchone()
            if not existing_approval:
                db.execute(
                    """INSERT INTO portal_messages(project_id,sender_role,sender_id,body,kind,
                    request_id,created_at) VALUES (?,?,?,?,?,?,?)""",
                    (project["id"], "agency", agency["id"],
                     "We reviewed this add-on. Please choose whether to approve it, swap a feature, or defer it.",
                     "approval", item["id"], utcnow()),
                )
    db.commit()


def seed_demo_super_admin(db):
    account = db.execute(
        "SELECT id FROM users WHERE email=?", (DEMO_SUPER_ADMIN_EMAIL,)
    ).fetchone()
    if account is None:
        db.execute(
            """INSERT INTO users(email,password_hash,created_at,is_super_admin)
            VALUES (?,?,?,1)""",
            (
                DEMO_SUPER_ADMIN_EMAIL,
                generate_password_hash(DEMO_SUPER_ADMIN_PASSWORD),
                utcnow(),
            ),
        )
        db.commit()


def init_db():
    db = get_db()
    db.executescript(SCHEMA)
    user_columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
    if "is_super_admin" not in user_columns:
        db.execute(
            "ALTER TABLE users ADD COLUMN is_super_admin INTEGER NOT NULL DEFAULT 0"
        )
    project_columns = {row["name"] for row in db.execute("PRAGMA table_info(projects)")}
    if "client_user_id" not in project_columns:
        db.execute(
            "ALTER TABLE projects ADD COLUMN client_user_id INTEGER REFERENCES client_users(id) ON DELETE SET NULL"
        )
    request_columns = {row["name"] for row in db.execute("PRAGMA table_info(requests)")}
    if "audio_filename" not in request_columns:
        db.execute("ALTER TABLE requests ADD COLUMN audio_filename TEXT")
    db.commit()
    seed_demo(db)
    seed_demo_super_admin(db)
    seed_demo_portal(db)


with app.app_context():
    init_db()


def csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.cli.command("create-super-admin")
@click.argument("email")
def create_super_admin(email):
    """Create or reset a platform super-admin account."""
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise click.ClickException("Enter a valid email address.")
    password = click.prompt(
        "Super-admin password", hide_input=True, confirmation_prompt=True
    )
    if len(password) < 12:
        raise click.ClickException("Use a password with at least 12 characters.")

    password_hash = generate_password_hash(password)
    db = get_db()
    account = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if account:
        db.execute(
            "UPDATE users SET password_hash=?,is_super_admin=1 WHERE id=?",
            (password_hash, account["id"]),
        )
    else:
        db.execute(
            """INSERT INTO users(email,password_hash,created_at,is_super_admin)
            VALUES (?,?,?,1)""",
            (email, password_hash, utcnow()),
        )
    db.commit()
    click.echo(f"Super-admin account ready for {email}.")


@app.before_request
def protect_post_requests():
    if request.method == "POST":
        supplied = request.form.get("_csrf_token", "")
        expected = session.get("_csrf_token", "")
        if not expected or not secrets.compare_digest(supplied, expected):
            abort(400, description="Your form session expired. Please reload and try again.")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def super_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login", next=request.path))
        account = get_db().execute(
            "SELECT is_super_admin FROM users WHERE id=?", (session["user_id"],)
        ).fetchone()
        if not account or not account["is_super_admin"]:
            abort(403)
        session["is_super_admin"] = True
        return view(*args, **kwargs)
    return wrapped


def client_login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("client_user_id") or not session.get("client_agency_id"):
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def owned_project(project_id):
    project = get_db().execute(
        """SELECT p.*,cu.email AS client_email FROM projects p
        LEFT JOIN client_users cu ON cu.id=p.client_user_id
        WHERE p.id=? AND p.user_id=?""",
        (project_id, session["user_id"]),
    ).fetchone()
    if project is None:
        abort(404)
    return project


def owned_client_project(project_id):
    project = get_db().execute(
        """SELECT p.*, cu.email AS client_email
        FROM projects p
        JOIN client_users cu ON cu.id=p.client_user_id
        WHERE p.id=? AND p.user_id=? AND p.client_user_id=?""",
        (project_id, session["client_agency_id"], session["client_user_id"]),
    ).fetchone()
    if project is None:
        abort(404)
    return project


def tokenize(text):
    ignored = {
        "about", "after", "also", "and", "are", "can", "could", "for", "from",
        "have", "into", "just", "like", "need", "our", "please", "that", "the",
        "this", "with", "would", "you", "your", "will", "want", "make", "add",
        "get", "has", "its", "per", "all", "one", "two", "up", "to", "of",
    }
    return {word for word in re.findall(r"[a-z0-9]+", text.lower()) if len(word) > 2 and word not in ignored}


def heuristic_analysis(message, project):
    clauses = [line.strip() for line in project["scope_clauses"].splitlines() if line.strip()]
    terms = tokenize(message)
    ranked = []
    for clause in clauses:
        clause_terms = tokenize(clause)
        overlap = terms & clause_terms
        score = len(overlap) / max(1, len(terms))
        ranked.append((score, len(overlap), clause, overlap))
    ranked.sort(reverse=True, key=lambda row: (row[0], row[1]))
    score, overlap_count, best_clause, overlap = ranked[0] if ranked else (0, 0, "", set())

    paid_cues = {
        "add", "build", "create", "dashboard", "directory", "filter", "integration",
        "integrate", "new", "payment", "portal", "search", "searchable", "feature",
        "functionality", "booking", "automation", "additional", "extra", "another",
        "redesign", "animation", "reporting", "role",
    }
    minor_cues = {
        "adjust", "alignment", "color", "colour", "copy", "font", "headline",
        "minor", "small", "spacing", "text", "tweak", "typo", "wording",
    }
    exact_in_scope = overlap_count >= 2 and score >= 0.24
    new_feature = bool(terms & paid_cues) or bool(
        re.search(r"\b(add|build|create|new|another|additional)\s+(?:a\s+)?(?:landing\s+)?pages?\b", message.lower())
    )
    clearly_minor = bool(terms & minor_cues) and not new_feature

    estimated_hours = estimate_hours(message, terms)
    cost = round(estimated_hours * float(project["hourly_rate"]), 2)
    remaining = max(0, float(project["goodwill_allowance"]) - float(project["goodwill_used"]))
    if exact_in_scope:
        verdict = "in_scope"
        clause_text = best_clause
        cost = 0.0
        estimated_hours = min(estimated_hours, 2.0)
        days = 0
    elif clearly_minor and cost <= remaining:
        verdict = "goodwill"
        clause_text = "Goodwill allowance: this minor polish request is covered by the project's remaining free buffer."
        days = 0
    else:
        verdict = "out_of_scope"
        clause_text = (
            f"No contract clause covers this new request. Closest clause: “{best_clause}”"
            if best_clause and overlap_count
            else "No matching clause found in the agreed project scope."
        )
        days = max(1, int((estimated_hours + 5) // 6))

    margin_after = calculate_margin_after(project, cost if verdict != "in_scope" else 0)
    return {
        "verdict": verdict,
        "matched_clause": clause_text,
        "estimated_hours": round(estimated_hours, 1),
        "extra_cost": round(cost, 2),
        "timeline_days": days,
        "margin_after_pct": round(margin_after, 1),
        "goodwill_cost": round(cost, 2) if verdict == "goodwill" else 0.0,
    }


def calculate_margin_after(project, additional_unbilled_value):
    budget = float(project["original_budget"])
    target_margin = float(project["target_margin_pct"])
    baseline_cost = budget * (1 - target_margin / 100)
    additional_delivery_cost = additional_unbilled_value * (1 - target_margin / 100)
    return round(max(0.0, min(100.0, (budget - baseline_cost - additional_delivery_cost) /
                              max(1.0, budget) * 100)), 1)


def estimate_hours(message, terms):
    size_hours = max(0.5, min(2.0, len(message.split()) / 24))
    feature_weights = {
        "dashboard": 12, "directory": 12, "searchable": 8, "integration": 8,
        "integrate": 6, "payment": 10, "portal": 10, "automation": 8,
        "booking": 10, "filter": 4, "search": 5, "redesign": 8, "animation": 4,
        "page": 3, "pages": 3, "reporting": 6,
    }
    page_addition = bool(re.search(
        r"\b(add|build|create|new|another|additional)\s+(?:a\s+)?(?:landing\s+)?pages?\b",
        message.lower(),
    ))
    matched = [
        weight for cue, weight in feature_weights.items()
        if cue in terms and (cue not in ("page", "pages") or page_addition)
    ]
    return max(0.5, float(max(matched)) if matched else size_hours)


def llm_refine(message, project, result):
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key or result["verdict"] == "goodwill":
        return result
    base_url = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    payload = {
        "model": os.environ.get("LLM_MODEL", "gpt-4o-mini"),
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": (
                "Classify the client's request against the contract. Return JSON only with "
                "verdict (in_scope or out_of_scope), matched_clause (one exact clause or "
                "a short explanation), estimated_hours (number), timeline_days (integer). "
                "Do not classify new features as in-scope just because they share a word."
            )},
            {"role": "user", "content": json.dumps({
                "contract_clauses": project["scope_clauses"].splitlines(),
                "request": message,
                "heuristic": result,
            })},
        ],
    }
    req = urllib.request.Request(
        base_url + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("provider returned no valid analysis choice")
        message_data = choices[0].get("message")
        content = message_data.get("content") if isinstance(message_data, dict) else None
        if not isinstance(content, str):
            raise ValueError("provider returned no structured analysis")
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("provider analysis was not a JSON object")
        verdict = parsed.get("verdict")
        if verdict not in ("in_scope", "out_of_scope"):
            raise ValueError("provider returned an unsupported verdict")
        requested_hours = float(parsed.get("estimated_hours", result["estimated_hours"]))
        if not math.isfinite(requested_hours):
            raise ValueError("provider returned an invalid effort estimate")
        hours = max(0.5, min(200.0, requested_hours))
        requested_days = float(parsed.get("timeline_days", result["timeline_days"]))
        if not math.isfinite(requested_days):
            raise ValueError("provider returned an invalid timeline estimate")
        result.update(
            verdict=verdict,
            matched_clause=str(parsed.get("matched_clause", result["matched_clause"]))[:500],
            estimated_hours=round(hours, 1),
            extra_cost=round(hours * float(project["hourly_rate"]), 2) if verdict == "out_of_scope" else 0.0,
            timeline_days=max(0, min(90, int(requested_days))) if verdict == "out_of_scope" else 0,
            goodwill_cost=0.0,
        )
        result["margin_after_pct"] = calculate_margin_after(
            project, result["extra_cost"] if verdict == "out_of_scope" else 0
        )
    except (OSError, ValueError, KeyError, IndexError, TypeError, urllib.error.URLError) as exc:
        app.logger.warning("Optional LLM analysis unavailable; retaining heuristic result: %s", exc)
    return result


def reply_drafts(message, analysis, project):
    if analysis["verdict"] == "in_scope":
        return {
            "Warm": "Absolutely — this is included in our agreed scope. We’ll take care of it.",
            "Balanced": "Yes, this is covered by the current agreement. We’ll include it in the planned work.",
            "Firm": "Confirmed: this request is within the agreed scope, so there’s no change to the project fee.",
        }
    if analysis["verdict"] == "goodwill":
        return {
            "Warm": "Happy to take care of this small polish as part of our goodwill buffer. No extra charge.",
            "Balanced": "We can cover this tweak using the project’s goodwill allowance. I’ll keep you posted as we use that buffer.",
            "Firm": "This is outside the written scope, but we can absorb it within the remaining goodwill allowance at no charge.",
        }
    url = url_for("approve_request", token=analysis["token"], _external=True)
    cost = "${:,.0f}".format(analysis["extra_cost"])
    days = analysis["timeline_days"]
    link = url
    return {
        "Warm": f"That sounds like a valuable addition. It’s beyond the current scope, so I’ve prepared a simple approval with the estimate ({cost}, about {days} extra day(s)): {link}",
        "Balanced": f"This request falls outside our agreed scope. The add-on is estimated at {cost} and adds about {days} day(s). You can approve, swap a feature, or defer here: {link}",
        "Firm": f"To protect the agreed delivery and quality, new work needs approval before we start. This is estimated at {cost} (+{days} day(s)). Please choose an option here: {link}",
    }


@app.route("/")
def home():
    if session.get("user_id"):
        destination = "super_admin_dashboard" if session.get("is_super_admin") else "dashboard"
        return redirect(url_for(destination))
    if session.get("client_user_id"):
        return redirect(url_for("client_portal"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    agency_id = request.values.get("agency_id", type=int)
    if agency_id is not None and agency_id < 1:
        abort(404)
    if session.get("user_id") and agency_id is None:
        destination = "super_admin_dashboard" if session.get("is_super_admin") else "dashboard"
        return redirect(url_for(destination))
    if session.get("client_user_id") and (
        agency_id is None or session.get("client_agency_id") == agency_id
    ):
        return redirect(url_for("client_portal"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        db = get_db()
        if agency_id is not None:
            client_candidates = db.execute(
                "SELECT * FROM client_users WHERE agency_user_id=? AND email=?",
                (agency_id, email),
            ).fetchall()
            client_matches = [
                account for account in client_candidates
                if check_password_hash(account["password_hash"], password)
            ]
            if len(client_matches) == 1:
                account = client_matches[0]
                session.clear()
                session["client_user_id"] = account["id"]
                session["client_agency_id"] = account["agency_user_id"]
                session["client_email"] = account["email"]
                return redirect(url_for("client_portal"))

        user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            session["email"] = user["email"]
            session["is_super_admin"] = bool(user["is_super_admin"])
            destination = "super_admin_dashboard" if user["is_super_admin"] else "dashboard"
            return redirect(url_for(destination))
        if agency_id is None:
            candidates = db.execute(
                "SELECT * FROM client_users WHERE email=?", (email,)
            ).fetchall()
        else:
            candidates = []
        matches = [
            account for account in candidates
            if check_password_hash(account["password_hash"], password)
        ]
        if len(matches) == 1:
            account = matches[0]
            session.clear()
            session["client_user_id"] = account["id"]
            session["client_agency_id"] = account["agency_user_id"]
            session["client_email"] = account["email"]
            return redirect(url_for("client_portal"))
        if len(matches) > 1:
            flash("Use the client sign-in link shared by your agency to select the right workspace.", "error")
        else:
            flash("Email or password wasn’t recognized.", "error")
    return render_template("login.html", mode="login", agency_id=agency_id)


@app.route("/register", methods=["GET", "POST"])
def register():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            flash("Enter a valid email address.", "error")
        elif len(password) < 8:
            flash("Use a password with at least 8 characters.", "error")
        else:
            try:
                cur = get_db().execute(
                    "INSERT INTO users(email,password_hash,created_at) VALUES (?,?,?)",
                    (email, generate_password_hash(password), utcnow()),
                )
                get_db().commit()
                session.clear()
                session["user_id"] = cur.lastrowid
                session["email"] = email
                return redirect(url_for("dashboard"))
            except sqlite3.IntegrityError:
                flash("An account with that email already exists. Please log in.", "error")
    return render_template("login.html", mode="register")


@app.post("/demo-login")
def demo_login():
    demo = get_db().execute(
        "SELECT id,email,is_super_admin FROM users WHERE email=?", (DEMO_EMAIL,)
    ).fetchone()
    if not demo:
        abort(503, description="Demo account is not available.")
    session.clear()
    session["user_id"] = demo["id"]
    session["email"] = demo["email"]
    session["is_super_admin"] = bool(demo["is_super_admin"])
    destination = "super_admin_dashboard" if demo["is_super_admin"] else "dashboard"
    return redirect(url_for(destination))


@app.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/dashboard", methods=["GET", "POST"])
@login_required
def dashboard():
    db = get_db()
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        client = request.form.get("client_name", "").strip()
        client_email = request.form.get("client_email", "").strip().lower()
        client_password = request.form.get("client_password", "")
        clauses = request.form.get("scope_clauses", "").strip()
        try:
            budget = float(request.form.get("original_budget", ""))
            rate = float(request.form.get("hourly_rate", ""))
            margin = float(request.form.get("target_margin_pct", "40"))
            goodwill = float(request.form.get("goodwill_allowance", "150"))
        except ValueError:
            flash("Enter valid numbers for budget, rate, margin, and goodwill.", "error")
        else:
            if not title or not client or not clauses or not client_email:
                flash("Add a project title, client name, client email, and at least one scope clause.", "error")
            elif budget <= 0 or rate <= 0 or goodwill < 0 or not 0 <= margin < 100:
                flash("Budget and rate must be positive; goodwill must be non-negative and margin under 100%.", "error")
            elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", client_email):
                flash("Enter a valid client portal email address.", "error")
            elif len(client_password) < 8:
                flash("Set a client portal password with at least 8 characters.", "error")
            else:
                client_account = db.execute(
                    "SELECT id,password_hash FROM client_users WHERE agency_user_id=? AND email=?",
                    (session["user_id"], client_email),
                ).fetchone()
                portal_valid = True
                if client_account and not check_password_hash(client_account["password_hash"], client_password):
                    flash("That client email already has a portal account. Enter its current password to assign another project.", "error")
                    portal_valid = False
                elif client_account:
                    client_user_id = client_account["id"]
                else:
                    account = db.execute(
                        """INSERT INTO client_users(agency_user_id,email,password_hash,created_at)
                        VALUES (?,?,?,?)""",
                        (session["user_id"], client_email, generate_password_hash(client_password), utcnow()),
                    )
                    client_user_id = account.lastrowid
                if portal_valid:
                    cur = db.execute(
                        """INSERT INTO projects(user_id,title,client_name,original_budget,hourly_rate,
                        target_margin_pct,goodwill_allowance,scope_clauses,client_user_id,created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (session["user_id"], title, client, budget, rate, margin, goodwill,
                         clauses, client_user_id, utcnow()),
                    )
                    db.commit()
                    flash(f"Client portal assigned to {client_email}. Share the sign-in link on this page.", "success")
                    return redirect(url_for("client_access", project_id=cur.lastrowid))
    projects = db.execute(
        """SELECT p.*, cu.email AS client_email
        FROM projects p LEFT JOIN client_users cu ON cu.id=p.client_user_id
        WHERE p.user_id=? ORDER BY p.created_at DESC""",
        (session["user_id"],),
    ).fetchall()
    totals = db.execute(
        """SELECT
        (SELECT COALESCE(SUM(original_budget),0) FROM projects WHERE user_id=?) original_value,
        COALESCE(SUM(CASE WHEN r.verdict='out_of_scope' THEN 1 ELSE 0 END),0) creep_count,
        COALESCE(SUM(CASE WHEN r.status='approved' THEN r.extra_cost ELSE 0 END),0) protected,
        COALESCE(SUM(CASE WHEN r.status='pending' AND r.verdict='out_of_scope' THEN r.extra_cost ELSE 0 END),0) at_risk
        FROM projects p LEFT JOIN requests r ON r.project_id=p.id WHERE p.user_id=?""",
        (session["user_id"], session["user_id"]),
    ).fetchone()
    return render_template("dashboard.html", projects=projects, totals=totals, email=session.get("email"))


@app.route("/super-admin", methods=["GET", "POST"])
@super_admin_required
def super_admin_dashboard():
    db = get_db()
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirmation = request.form.get("confirm_password", "")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            flash("Enter a valid admin email address.", "error")
        elif len(password) < 8 or len(password) > 128:
            flash("Use an admin password between 8 and 128 characters.", "error")
        elif password != confirmation:
            flash("The admin passwords do not match.", "error")
        else:
            try:
                db.execute(
                    """INSERT INTO users(email,password_hash,created_at,is_super_admin)
                    VALUES (?,?,?,0)""",
                    (email, generate_password_hash(password), utcnow()),
                )
                db.commit()
            except sqlite3.IntegrityError:
                flash("An account with that email already exists.", "error")
            else:
                flash(f"Agency admin account created for {email}.", "success")
                return redirect(url_for("super_admin_dashboard"))

    totals = db.execute(
        """SELECT
        (SELECT COUNT(*) FROM users) AS admin_count,
        (SELECT COUNT(*) FROM client_users) AS client_count,
        (SELECT COUNT(*) FROM projects) AS project_count,
        (SELECT COUNT(*) FROM requests) AS change_count,
        (SELECT COALESCE(SUM(extra_cost),0) FROM requests WHERE status='approved') AS protected_revenue,
        (SELECT COALESCE(SUM(extra_cost),0) FROM requests
         WHERE status='pending' AND verdict='out_of_scope') AS at_risk
        """
    ).fetchone()
    accounts = db.execute(
        """SELECT u.id,u.email,u.created_at,u.is_super_admin,
        (SELECT COUNT(*) FROM projects p WHERE p.user_id=u.id) AS project_count,
        (SELECT COUNT(*) FROM client_users c WHERE c.agency_user_id=u.id) AS client_count,
        (SELECT COUNT(*) FROM requests r JOIN projects p ON p.id=r.project_id
         WHERE p.user_id=u.id) AS change_count,
        (SELECT COALESCE(SUM(r.extra_cost),0) FROM requests r
         JOIN projects p ON p.id=r.project_id
         WHERE p.user_id=u.id AND r.status='approved') AS protected_revenue,
        (SELECT COALESCE(SUM(r.extra_cost),0) FROM requests r
         JOIN projects p ON p.id=r.project_id
         WHERE p.user_id=u.id AND r.status='pending' AND r.verdict='out_of_scope') AS at_risk
        FROM users u ORDER BY u.is_super_admin DESC,u.created_at"""
    ).fetchall()
    recent_changes = db.execute(
        """SELECT r.id,r.client_message,r.verdict,r.status,r.extra_cost,r.created_at,
        p.title AS project_title,u.email AS agency_email
        FROM requests r JOIN projects p ON p.id=r.project_id
        JOIN users u ON u.id=p.user_id
        ORDER BY r.created_at DESC LIMIT 12"""
    ).fetchall()
    return render_template(
        "super_admin_dashboard.html", totals=totals, accounts=accounts,
        recent_changes=recent_changes, email=session.get("email"),
    )


@app.get("/project/<int:project_id>/client-access")
@login_required
def client_access(project_id):
    project = owned_project(project_id)
    if not project["client_user_id"]:
        abort(404)
    return render_template("client_access.html", project=project, email=session.get("email"))


@app.route("/project/<int:project_id>", methods=["GET", "POST"])
@login_required
def project_workspace(project_id):
    db = get_db()
    project = owned_project(project_id)
    if request.method == "POST":
        message = request.form.get("client_message", "").strip()
        if not message:
            flash("Paste the client’s request before analyzing.", "error")
        elif len(message) > 4000:
            flash("Keep the request under 4,000 characters.", "error")
        else:
            result = heuristic_analysis(message, project)
            result = llm_refine(message, project, result)
            token = secrets.token_urlsafe(24)
            cur = db.execute(
                """INSERT INTO requests(project_id,client_message,verdict,matched_clause,
                estimated_hours,extra_cost,timeline_days,margin_after_pct,goodwill_cost,
                token,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (project_id, message, result["verdict"], result["matched_clause"],
                 result["estimated_hours"], result["extra_cost"], result["timeline_days"],
                 result["margin_after_pct"], result["goodwill_cost"], token,
                 "pending" if result["verdict"] == "out_of_scope" else "analyzed", utcnow()),
            )
            if result["goodwill_cost"]:
                db.execute(
                    "UPDATE projects SET goodwill_used=goodwill_used+? WHERE id=?",
                    (result["goodwill_cost"], project_id),
                )
            db.commit()
            return redirect(url_for("project_workspace", project_id=project_id, request_id=cur.lastrowid))
    requests = db.execute(
        "SELECT * FROM requests WHERE project_id=? ORDER BY created_at DESC",
        (project_id,),
    ).fetchall()
    messages = db.execute(
        """SELECT m.*, r.token, r.audio_filename, r.verdict, r.status AS request_status
        FROM portal_messages m LEFT JOIN requests r ON r.id=m.request_id
        WHERE m.project_id=? ORDER BY m.id""",
        (project_id,),
    ).fetchall()
    selected = None
    request_id = request.args.get("request_id", type=int)
    if request_id:
        selected = db.execute(
            "SELECT * FROM requests WHERE id=? AND project_id=?", (request_id, project_id)
        ).fetchone()
    drafts = reply_drafts(selected["client_message"], selected, project) if selected else None
    return render_template(
        "project.html", project=project, requests=requests, messages=messages,
        selected=selected, drafts=drafts,
        remaining=max(0, project["goodwill_allowance"] - project["goodwill_used"]),
        clauses=[line.strip() for line in project["scope_clauses"].splitlines() if line.strip()],
    )


@app.post("/project/<int:project_id>/reset-client-password")
@login_required
def reset_client_password(project_id):
    project = owned_project(project_id)
    request_id = request.form.get("request_id", type=int)
    if not project["client_user_id"]:
        flash("This project does not have an assigned client account.", "error")
    else:
        password = request.form.get("new_password", "")
        confirmation = request.form.get("confirm_password", "")
        if len(password) < 8 or len(password) > 128:
            flash("Use a client password between 8 and 128 characters.", "error")
        elif password != confirmation:
            flash("The new client passwords do not match.", "error")
        else:
            cursor = get_db().execute(
                """UPDATE client_users SET password_hash=?
                WHERE id=? AND agency_user_id=?""",
                (generate_password_hash(password), project["client_user_id"], session["user_id"]),
            )
            if cursor.rowcount != 1:
                abort(404)
            get_db().commit()
            flash("Client portal password reset. Share the new password with the client securely.", "success")
    return redirect(url_for("project_workspace", project_id=project_id, request_id=request_id))


@app.post("/project/<int:project_id>/send-reply/<int:request_id>")
@login_required
def send_portal_reply(project_id, request_id):
    project = owned_project(project_id)
    if not project["client_user_id"]:
        flash("Assign a client portal to this project before sending a reply.", "error")
        return redirect(url_for("project_workspace", project_id=project_id, request_id=request_id))
    item = get_db().execute(
        "SELECT id FROM requests WHERE id=? AND project_id=?", (request_id, project_id)
    ).fetchone()
    if item is None:
        abort(404)
    body = request.form.get("message", "").strip()
    if not body or len(body) > 4000:
        flash("The reply must be between 1 and 4,000 characters.", "error")
    else:
        get_db().execute(
            """INSERT INTO portal_messages(project_id,sender_role,sender_id,body,kind,
            request_id,created_at) VALUES (?,?,?,?,?,?,?)""",
            (project_id, "agency", session["user_id"], body, "reply", request_id, utcnow()),
        )
        get_db().commit()
        flash("Reply sent to the client portal.", "success")
    return redirect(url_for("project_workspace", project_id=project_id, request_id=request_id))


@app.post("/project/<int:project_id>/send-approval/<int:request_id>")
@login_required
def send_portal_approval(project_id, request_id):
    project = owned_project(project_id)
    if not project["client_user_id"]:
        flash("Assign a client portal to this project before sending an approval link.", "error")
        return redirect(url_for("project_workspace", project_id=project_id, request_id=request_id))
    item = get_db().execute(
        """SELECT id,verdict,status FROM requests WHERE id=? AND project_id=?""",
        (request_id, project_id),
    ).fetchone()
    if item is None:
        abort(404)
    if item["verdict"] != "out_of_scope" or item["status"] != "pending":
        flash("Only pending out-of-scope requests need an approval link.", "error")
    else:
        get_db().execute(
            """INSERT INTO portal_messages(project_id,sender_role,sender_id,body,kind,
            request_id,created_at) VALUES (?,?,?,?,?,?,?)""",
            (project_id, "agency", session["user_id"],
             "Please review this add-on and choose to approve it, swap a feature, or defer it.",
             "approval", request_id, utcnow()),
        )
        get_db().commit()
        flash("Approval link sent to the client portal.", "success")
    return redirect(url_for("project_workspace", project_id=project_id, request_id=request_id))


@app.route("/client/login", defaults={"agency_id": None}, methods=["GET", "POST"])
@app.route("/client/login/<int:agency_id>", methods=["GET", "POST"])
def client_login(agency_id):
    target = url_for("login", agency_id=agency_id) if agency_id is not None else url_for("login")
    return redirect(target)


@app.post("/client/logout")
@client_login_required
def client_logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/client/portal")
@client_login_required
def client_portal():
    projects = get_db().execute(
        """SELECT p.*,
        (SELECT COUNT(*) FROM requests r WHERE r.project_id=p.id) AS request_count,
        (SELECT COUNT(*) FROM portal_messages m WHERE m.project_id=p.id) AS message_count
        FROM projects p WHERE p.user_id=? AND p.client_user_id=?
        ORDER BY p.created_at DESC""",
        (session["client_agency_id"], session["client_user_id"]),
    ).fetchall()
    if not projects:
        abort(404)
    return render_template("client_portal.html", projects=projects)


@app.route("/client/project/<int:project_id>", methods=["GET", "POST"])
@client_login_required
def client_project_portal(project_id):
    db = get_db()
    project = owned_client_project(project_id)
    if request.method == "POST":
        message = request.form.get("client_message", "").strip()
        audio = request.files.get("voice_recording")
        if audio and not audio.filename:
            audio = None
        allowed_audio = {
            "audio/webm": ".webm",
            "audio/ogg": ".ogg",
            "audio/mp4": ".m4a",
            "audio/wav": ".wav",
            "audio/x-wav": ".wav",
            "audio/mpeg": ".mp3",
        }
        if not message:
            flash("Add a short note or transcript so the team can analyze your request.", "error")
        elif len(message) > 4000:
            flash("Keep your request under 4,000 characters.", "error")
        elif audio and audio.mimetype not in allowed_audio:
            flash("Use a supported audio recording format (WebM, Ogg, MP4, WAV, or MP3).", "error")
        else:
            audio_filename = None
            if audio:
                UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
                audio_filename = uuid.uuid4().hex + allowed_audio[audio.mimetype]
                audio.save(UPLOAD_FOLDER / audio_filename)
            analysis = heuristic_analysis(message, project)
            analysis = llm_refine(message, project, analysis)
            cur = db.execute(
                """INSERT INTO requests(project_id,client_message,verdict,matched_clause,
                estimated_hours,extra_cost,timeline_days,margin_after_pct,goodwill_cost,
                token,status,created_at,audio_filename)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (project_id, message, analysis["verdict"], analysis["matched_clause"],
                 analysis["estimated_hours"], analysis["extra_cost"], analysis["timeline_days"],
                 analysis["margin_after_pct"], analysis["goodwill_cost"],
                 secrets.token_urlsafe(24),
                 "pending" if analysis["verdict"] == "out_of_scope" else "analyzed",
                 utcnow(), audio_filename),
            )
            if analysis["goodwill_cost"]:
                db.execute(
                    "UPDATE projects SET goodwill_used=goodwill_used+? WHERE id=?",
                    (analysis["goodwill_cost"], project_id),
                )
            db.execute(
                """INSERT INTO portal_messages(project_id,sender_role,sender_id,body,kind,
                request_id,created_at) VALUES (?,?,?,?,?,?,?)""",
                (project_id, "client", session["client_user_id"], message, "request",
                 cur.lastrowid, utcnow()),
            )
            db.commit()
            flash("Your request was sent to the project team.", "success")
            return redirect(url_for("client_project_portal", project_id=project_id))
    messages = db.execute(
        """SELECT m.*, r.token, r.audio_filename, r.verdict, r.status AS request_status,
        r.extra_cost, r.timeline_days
        FROM portal_messages m LEFT JOIN requests r ON r.id=m.request_id
        WHERE m.project_id=? ORDER BY m.id""",
        (project_id,),
    ).fetchall()
    return render_template(
        "client_portal.html", project=project, messages=messages,
        email=session.get("client_email"),
    )


@app.get("/request-audio/<int:request_id>")
def request_audio(request_id):
    row = get_db().execute(
        """SELECT r.audio_filename,p.user_id,p.client_user_id
        FROM requests r JOIN projects p ON p.id=r.project_id WHERE r.id=?""",
        (request_id,),
    ).fetchone()
    if not row or not row["audio_filename"]:
        abort(404)
    agency_access = session.get("user_id") == row["user_id"]
    client_access = session.get("client_user_id") == row["client_user_id"]
    if not agency_access and not client_access:
        abort(404)
    return send_from_directory(
        str(UPLOAD_FOLDER), row["audio_filename"], as_attachment=False, conditional=True
    )


@app.route("/approve/<token>", methods=["GET", "POST"])
def approve_request(token):
    db = get_db()
    item = db.execute(
        """SELECT r.*,p.title AS project_title,p.client_name,p.scope_clauses
        FROM requests r JOIN projects p ON p.id=r.project_id WHERE r.token=?""",
        (token,),
    ).fetchone()
    if item is None:
        abort(404)
    if request.method == "POST":
        action = request.form.get("action")
        if item["status"] != "pending":
            flash("This request has already been resolved.", "error")
        elif action == "approve":
            db.execute(
                "UPDATE requests SET status='approved',resolved_at=? WHERE id=? AND status='pending'",
                (utcnow(), item["id"]),
            )
            db.commit()
            flash("Approved. The agency can now schedule this add-on.", "success")
        elif action == "swap":
            selected_clause = request.form.get("swap_clause", "").strip()
            allowed = [line.strip() for line in item["scope_clauses"].splitlines() if line.strip()]
            if selected_clause not in allowed:
                flash("Choose an existing contract feature to trade off.", "error")
            else:
                db.execute(
                    """UPDATE requests SET status='swapped',swap_clause=?,resolved_at=?
                    WHERE id=? AND status='pending'""",
                    (selected_clause, utcnow(), item["id"]),
                )
                db.commit()
                flash("Swap recorded. The selected scope item will be traded for this request.", "success")
        elif action == "defer":
            db.execute(
                "UPDATE requests SET status='deferred',resolved_at=? WHERE id=? AND status='pending'",
                (utcnow(), item["id"]),
            )
            db.commit()
            flash("Deferred to Phase 2. No add-on is scheduled for this phase.", "success")
        else:
            abort(400, description="Unknown approval action.")
        return redirect(url_for("approve_request", token=token))
    clauses = [line.strip() for line in item["scope_clauses"].splitlines() if line.strip()]
    return render_template("approve.html", item=item, clauses=clauses)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
