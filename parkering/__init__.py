"""Parkering – meld inn dårlig parkerte biler i gruppen."""
import hmac
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

import requests
import segno
from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   send_file, session, url_for)
from markupsafe import Markup
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.middleware.proxy_fix import ProxyFix

ROLE_LABELS = {"member": "Medlem", "supreme": "Supermedlem", "admin": "Admin"}
AUTO_APPROVED = {"supreme", "admin"}  # trenger ikke godkjenning

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL UNIQUE,
  nickname TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL,
  location TEXT NOT NULL DEFAULT '',
  comment TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | rejected
  fb_url TEXT NOT NULL DEFAULT '',
  fb_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  decided_at TEXT
);
"""


def env(name, default=""):
    return os.environ.get(name, default).strip()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_app():
    data_dir = Path(env("DATA_DIR", "./data")).resolve()
    uploads = data_dir / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)

    cfg = {
        "CODE_MEMBER": env("CODE_MEMBER"),
        "CODE_SUPREME": env("CODE_SUPREME"),
        "CODE_ADMIN": env("CODE_ADMIN"),
        "BASE_URL": env("BASE_URL", "https://parkering.ostor.no").rstrip("/"),
        "FACEBOOK_MODE": env("FACEBOOK_MODE", "manual").lower(),  # manual | page
        "FB_PAGE_ID": env("FB_PAGE_ID"),
        "FB_PAGE_TOKEN": env("FB_PAGE_TOKEN"),
        "FB_GRAPH_VERSION": env("FB_GRAPH_VERSION"),  # tom = Facebooks standardversjon
        "QR_INCLUDE_CODE": env("QR_INCLUDE_CODE", "false").lower() == "true",
    }
    codes = [cfg[k] for k in ("CODE_MEMBER", "CODE_SUPREME", "CODE_ADMIN")]
    if not all(codes) or len(set(codes)) != 3:
        raise SystemExit("Sett tre ulike koder i .env: CODE_MEMBER, CODE_SUPREME, CODE_ADMIN")

    secret = env("SECRET_KEY")
    if not secret:  # fallback: lag en nøkkel som overlever restart
        key_file = data_dir / ".secret_key"
        if not key_file.exists():
            key_file.write_text(secrets.token_hex(32))
        secret = key_file.read_text().strip()

    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config.update(
        SECRET_KEY=secret,
        MAX_CONTENT_LENGTH=15 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=env("COOKIE_SECURE", "true").lower() == "true",
        PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
    )

    # ---------- database ----------
    def get_db():
        if "db" not in g:
            g.db = sqlite3.connect(data_dir / "parkering.db")
            g.db.row_factory = sqlite3.Row
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    with sqlite3.connect(data_dir / "parkering.db") as con:
        con.executescript(SCHEMA)

    def image_path(code):
        return uploads / f"{code}.jpg"

    def get_case(code):
        code = "".join(ch for ch in (code or "") if ch.isdigit())
        if len(code) != 6:
            return None
        return get_db().execute("SELECT * FROM cases WHERE code=?", (code,)).fetchone()

    # ---------- enkel rate limiting ----------
    hits, lock = {}, threading.Lock()

    def too_many(key, limit, window=600):
        t = time.time()
        with lock:
            hits[key] = [x for x in hits.get(key, []) if t - x < window]
            return len(hits[key]) >= limit

    def record_fail(key):
        with lock:
            hits.setdefault(key, []).append(time.time())

    # ---------- innlogging / CSRF ----------
    def safe_next(target):
        return target if target and target.startswith("/") and not target.startswith("//") else None

    def login_required(roles=None):
        def deco(f):
            @wraps(f)
            def wrapper(*a, **k):
                role = session.get("role")
                if not role:
                    return redirect(url_for("login", next=request.full_path.rstrip("?")))
                if roles and role not in roles:
                    abort(403)
                return f(*a, **k)
            return wrapper
        return deco

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    @app.before_request
    def check_csrf():
        if request.method == "POST" and request.endpoint != "yourcar":
            sent = request.form.get("csrf", "")
            if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
                abort(400, "Ugyldig skjema. Last siden på nytt og prøv igjen.")

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    # ---------- Facebook ----------
    def post_text(case):
        lines = [f"🚗 Dårlig parkert! (sak {case['code']})"]
        if case["location"]:
            lines.append(f"📍 {case['location']}")
        if case["comment"]:
            lines.append(case["comment"])
        if case["nickname"]:
            lines.append(f"Meldt av {case['nickname']}")
        return "\n".join(lines)

    def fb_post_photo(case):
        version = f"/{cfg['FB_GRAPH_VERSION']}" if cfg["FB_GRAPH_VERSION"] else ""
        with open(image_path(case["code"]), "rb") as fh:
            r = requests.post(
                f"https://graph.facebook.com{version}/{cfg['FB_PAGE_ID']}/photos",
                data={"caption": post_text(case), "published": "true",
                      "access_token": cfg["FB_PAGE_TOKEN"]},
                files={"source": fh}, timeout=60)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code != 200 or "error" in data:
            raise RuntimeError(data.get("error", {}).get("message", f"HTTP {r.status_code}"))
        return f"https://www.facebook.com/{data.get('post_id') or data['id']}"

    def publish(case):
        """Poster til Facebook-siden hvis FACEBOOK_MODE=page. I manual-modus gjør admin det selv."""
        if cfg["FACEBOOK_MODE"] != "page":
            return
        db = get_db()
        try:
            url = fb_post_photo(case)
            db.execute("UPDATE cases SET fb_url=?, fb_error='' WHERE id=?", (url, case["id"]))
        except Exception as exc:  # noqa: BLE001
            db.execute("UPDATE cases SET fb_error=? WHERE id=?", (str(exc)[:300], case["id"]))
        db.commit()

    # ---------- bilde ----------
    def save_image(storage, dest):
        try:
            img = ImageOps.exif_transpose(Image.open(storage.stream)).convert("RGB")
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
            return False
        img.thumbnail((1600, 1600))
        img.save(dest, "JPEG", quality=85, optimize=True)  # lagres uten EXIF/GPS
        return True

    app.jinja_env.globals.update(
        csrf_token=csrf_token, post_text=post_text, ROLE_LABELS=ROLE_LABELS,
        facebook_mode=cfg["FACEBOOK_MODE"])

    # ---------- sider ----------
    @app.route("/", methods=["GET", "POST"])
    def login():
        if session.get("role") and request.method == "GET":
            return redirect(url_for("new_case"))
        if request.method == "POST":
            ip = request.remote_addr or "?"
            if too_many("login:" + ip, 5):
                abort(429)
            code = request.form.get("kode", "").strip()
            name = " ".join(request.form.get("navn", "").split())[:30]
            role = None
            for r, key in (("admin", "CODE_ADMIN"), ("supreme", "CODE_SUPREME"), ("member", "CODE_MEMBER")):
                if hmac.compare_digest(code.encode(), cfg[key].encode()):
                    role = r
            if not name:
                flash("Skriv inn navnet ditt.")
            elif not role:
                record_fail("login:" + ip)
                flash("Feil gruppekode.")
            else:
                session.clear()
                session.permanent = True
                session["role"], session["name"] = role, name
                return redirect(safe_next(request.args.get("next")) or url_for("new_case"))
        return render_template("login.html")

    @app.route("/logg-ut")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/ny", methods=["GET", "POST"])
    @login_required()
    def new_case():
        if request.method == "POST":
            f = request.files.get("bilde")
            if not f or not f.filename:
                flash("Velg et bilde først.")
                return render_template("new.html")
            db = get_db()
            role = session["role"]
            status = "approved" if role in AUTO_APPROVED else "pending"
            for _ in range(20):
                code = str(secrets.randbelow(900000) + 100000)
                try:
                    db.execute(
                        "INSERT INTO cases (code, nickname, role, location, comment, status, created_at, decided_at)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (code, session["name"], role, request.form.get("sted", "").strip()[:120],
                         request.form.get("kommentar", "").strip()[:500], status, now(),
                         now() if status == "approved" else None))
                    break
                except sqlite3.IntegrityError:
                    continue
            else:
                abort(500)
            if not save_image(f, image_path(code)):
                db.execute("DELETE FROM cases WHERE code=?", (code,))
                db.commit()
                flash("Filen ble ikke gjenkjent som et bilde.")
                return render_template("new.html")
            db.commit()
            if status == "approved":
                publish(get_case(code))
            return redirect(url_for("case_page", code=code))
        return render_template("new.html")

    @app.route("/sak/<code>")
    @login_required()
    def case_page(code):
        case = get_case(code) or abort(404)
        return render_template("case.html", case=case)

    @app.route("/kort/<code>")
    @login_required()
    def card(code):
        case = get_case(code) or abort(404)
        path = "/yourcar/" + case["code"] if cfg["QR_INCLUDE_CODE"] else "/yourcar"
        qr = segno.make(cfg["BASE_URL"] + path, error="m").svg_inline(scale=6, border=1, dark="#111", light="#fff")
        return render_template("card.html", case=case, qr=Markup(qr), url=cfg["BASE_URL"] + path)

    @app.route("/bilde/<code>")
    @login_required()
    def image(code):
        case = get_case(code) or abort(404)
        if not image_path(case["code"]).exists():
            abort(404)
        return send_file(image_path(case["code"]), mimetype="image/jpeg", max_age=0)

    @app.route("/yourcar", methods=["GET", "POST"])
    @app.route("/yourcar/<code>")
    def yourcar(code=None):
        if request.method == "POST":
            code = request.form.get("kode", "")
        if not code:
            return render_template("yourcar.html")
        key = "code:" + (request.remote_addr or "?")
        if too_many(key, 10):
            abort(429)
        case = get_case(code)
        if not case or case["status"] == "rejected":
            record_fail(key)
            return render_template("yourcar.html", message="Fant ingen sak med den koden. Sjekk tallet på lappen."), 404
        if case["status"] == "pending":
            return render_template("yourcar.html", message="Saken venter på godkjenning. Prøv igjen litt senere.")
        if not case["fb_url"]:
            return render_template("yourcar.html", message="Innlegget er ikke publisert ennå. Prøv igjen litt senere.")
        return redirect(case["fb_url"])

    # ---------- admin ----------
    @app.route("/approve")
    @login_required({"admin"})
    def approve():
        db = get_db()
        q = lambda where, lim=100: db.execute(  # noqa: E731
            f"SELECT * FROM cases WHERE {where} ORDER BY id DESC LIMIT {lim}").fetchall()
        return render_template(
            "approve.html",
            pending=q("status='pending'"),
            unposted=q("status='approved' AND fb_url=''"),
            done=q("(status='approved' AND fb_url!='') OR status='rejected'", 20))

    def admin_case(code):
        return get_case(code) or abort(404)

    @app.post("/approve/<code>/godkjenn")
    @login_required({"admin"})
    def approve_yes(code):
        case = admin_case(code)
        get_db().execute("UPDATE cases SET status='approved', decided_at=? WHERE id=?", (now(), case["id"]))
        get_db().commit()
        publish(get_case(code))
        flash(f"Sak {code} er godkjent.")
        return redirect(url_for("approve"))

    @app.post("/approve/<code>/avvis")
    @login_required({"admin"})
    def approve_no(code):
        case = admin_case(code)
        get_db().execute("UPDATE cases SET status='rejected', decided_at=? WHERE id=?", (now(), case["id"]))
        get_db().commit()
        image_path(case["code"]).unlink(missing_ok=True)  # avviste bilder slettes
        flash(f"Sak {code} er avvist og bildet er slettet.")
        return redirect(url_for("approve"))

    @app.post("/approve/<code>/lenke")
    @login_required({"admin"})
    def approve_link(code):
        case = admin_case(code)
        url = request.form.get("url", "").strip()
        if not url.startswith("https://"):
            flash("Lenken må starte med https://")
        else:
            get_db().execute("UPDATE cases SET fb_url=?, fb_error='' WHERE id=?", (url[:500], case["id"]))
            get_db().commit()
            flash(f"Sak {code}: lenken er lagret.")
        return redirect(url_for("approve"))

    @app.post("/approve/<code>/publiser")
    @login_required({"admin"})
    def approve_retry(code):
        publish(admin_case(code))
        flash(f"Forsøkte å publisere sak {code} på nytt.")
        return redirect(url_for("approve"))

    @app.post("/approve/<code>/slett")
    @login_required({"admin"})
    def approve_delete(code):
        case = admin_case(code)
        get_db().execute("DELETE FROM cases WHERE id=?", (case["id"],))
        get_db().commit()
        image_path(case["code"]).unlink(missing_ok=True)
        flash(f"Sak {code} er slettet.")
        return redirect(url_for("approve"))

    @app.route("/health")
    def health():
        return "ok"

    # ---------- feilsider ----------
    messages = {
        400: "Noe gikk galt med skjemaet. Last siden på nytt og prøv igjen.",
        403: "Du har ikke tilgang til denne siden.",
        404: "Fant ikke siden.",
        413: "Bildet er for stort. Maks 15 MB.",
        429: "For mange forsøk. Vent ti minutter og prøv igjen.",
        500: "Noe gikk galt hos oss. Prøv igjen.",
    }
    for status_code, text in messages.items():
        app.register_error_handler(
            status_code, lambda e, c=status_code, t=text: (render_template("error.html", code=c, text=t), c))

    return app
