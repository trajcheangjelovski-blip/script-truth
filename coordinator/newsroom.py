"""Profile-specific, human-reviewed social outbox. Never calls Truth Social."""
from __future__ import annotations
import hashlib
import hmac
import html
import json
import os
import re
import time
from urllib.parse import parse_qs, urlparse


def init(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS newsroom_tasks (
            event_id TEXT PRIMARY KEY, article_id TEXT NOT NULL, profile TEXT NOT NULL,
            article_url TEXT NOT NULL, title TEXT NOT NULL, caption TEXT NOT NULL,
            fingerprint TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending_review',
            external_url TEXT, error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            UNIQUE(article_url,profile));
        CREATE TABLE IF NOT EXISTS newsroom_history (
            id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, status TEXT NOT NULL,
            note TEXT NOT NULL, created_at REAL NOT NULL);
    """)


def submit(con, data: dict, key: str, allowed_hosts: set[str]) -> dict:
    event_id = str(data.get("event_id") or "")
    profile = str(data.get("profile") or "")
    url = str(data.get("article_url") or "")
    u = urlparse(url)
    if len(event_id) != 64 or any(c not in "0123456789abcdef" for c in event_id) or not hmac.compare_digest(event_id, key):
        raise ValueError("Invalid event idempotency key")
    if u.scheme != "https" or u.hostname not in allowed_hosts or u.username or u.password or u.fragment or u.port not in {None, 443}:
        raise ValueError("Article URL must belong to a configured newsroom HTTPS host")
    account = con.execute("SELECT * FROM accounts WHERE account_name=?", (profile,)).fetchone()
    if not account or not account["enabled"]:
        raise ValueError("Destination must be an enabled coordinator profile")
    title = str(data.get("title") or "").strip()
    caption = str(data.get("caption") or "").strip()
    if not title or len(title) > 500 or not caption or len(caption) > 1000 or len(url) > 2000:
        raise ValueError("Invalid caption, title or URL length")
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False)
    fingerprint = hashlib.sha256(raw.encode()).hexdigest()
    now = time.time()
    con.execute("BEGIN IMMEDIATE")
    existing = con.execute("SELECT * FROM newsroom_tasks WHERE event_id=? OR (article_url=? AND profile=?)", (event_id, url, profile)).fetchone()
    if existing:
        if existing["fingerprint"] != fingerprint:
            raise ValueError("Conflicting publication event; review the original task")
        return {"ok": True, "event_id": existing["event_id"], "status": existing["status"]}
    con.execute("INSERT INTO newsroom_tasks(event_id,article_id,profile,article_url,title,caption,fingerprint,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (event_id, str(data.get("article_id") or ""), profile, url, title, caption, fingerprint, now, now))
    con.execute("INSERT INTO newsroom_history(event_id,status,note,created_at) VALUES(?,?,?,?)", (event_id, "pending_review", "Website publication received", now))
    return {"ok": True, "event_id": event_id, "status": "pending_review"}


def transition(con, event_id: str, status: str, external_url: str = "", note: str = ""):
    con.execute("BEGIN IMMEDIATE")
    row = con.execute("SELECT * FROM newsroom_tasks WHERE event_id=?", (event_id,)).fetchone()
    allowed = {"pending_review": {"approved", "rejected"}, "approved": {"published", "failed", "rejected"}, "failed": {"approved", "rejected"}}
    if not row or status not in allowed.get(row["status"], set()):
        raise ValueError("Invalid review transition")
    if status == "published":
        u = urlparse(external_url)
        if u.scheme != "https" or u.hostname != "truthsocial.com" or u.username or u.password or u.port not in {None, 443} or not re.fullmatch(r"/@[^/]+/(?:posts/)?[A-Za-z0-9]+/?", u.path):
            raise ValueError("Record the actual Truth Social post URL after manually publishing")
    now = time.time()
    con.execute("UPDATE newsroom_tasks SET status=?,external_url=?,error=?,updated_at=? WHERE event_id=?", (status, external_url or None, note[:1000] or None, now, event_id))
    con.execute("INSERT INTO newsroom_history(event_id,status,note,created_at) VALUES(?,?,?,?)", (event_id, status, note[:1000], now))


def csrf(handler) -> str:
    return hmac.new(str(handler.cfg["admin_password"]).encode(), b"newsroom-review-v1", hashlib.sha256).hexdigest()


def handle(handler, path: str, db) -> bool:
    if not (path.startswith("/api/v1/newsroom/") or path == "/newsroom"):
        return False
    if path.startswith("/api/"):
        token = os.environ.get("TRUTH_NEWSROOM_TOKEN", "")
        if len(token) < 32 or not hmac.compare_digest(handler.headers.get("Authorization", ""), "Bearer " + token):
            handler.send_json({"error": "Unauthorized"}, 401)
            return True
        try:
            with db() as con:
                if path == "/api/v1/newsroom/articles" and handler.command == "POST":
                    if not 0 < int(handler.headers.get("Content-Length", "0")) <= 16000:
                        raise ValueError("Invalid body length")
                    hosts = {x.strip().lower() for x in os.environ.get("NEWSROOM_ALLOWED_HOSTS", "").split(",") if x.strip()}
                    result = submit(con, handler.read_json(), handler.headers.get("Idempotency-Key", ""), hosts)
                    con.commit()  # acknowledge only after the durable write succeeds
                    handler.send_json(result, 200)
                elif path.startswith("/api/v1/newsroom/tasks/") and handler.command == "GET":
                    row = con.execute("SELECT event_id,status,external_url,error FROM newsroom_tasks WHERE event_id=?", (path.rsplit("/",1)[-1],)).fetchone()
                    handler.send_json(dict(row) if row else {"error": "Not found"}, 200 if row else 404)
                else:
                    handler.send_json({"error": "Not found"}, 404)
        except (ValueError, TypeError, KeyError):
            handler.send_json({"error": "Invalid or conflicting newsroom request"}, 422)
        return True
    if not handler.admin_auth():
        return True
    if handler.command == "POST":
        try:
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= 8000:
                raise ValueError("Invalid form")
            form = {k: v[0] for k,v in parse_qs(handler.rfile.read(length).decode()).items()}
            if not hmac.compare_digest(form.get("csrf", ""), csrf(handler)):
                raise ValueError("Invalid CSRF token")
            with db() as con:
                transition(con, form.get("event_id", ""), form.get("status", ""), form.get("external_url", ""), form.get("note", ""))
            handler.send_response(303)
            handler.send_header("Location", "/newsroom")
            handler.end_headers()
        except ValueError as exc:
            handler.send_html("<p>" + html.escape(str(exc)) + "</p><a href='/newsroom'>Return</a>", 422)
        return True
    with db() as con:
        rows = con.execute("SELECT * FROM newsroom_tasks ORDER BY created_at DESC LIMIT 200").fetchall()
    cards = []
    esc = html.escape
    for row in rows:
        actions = {"pending_review": ["approved", "rejected"], "approved": ["published", "failed", "rejected"], "failed": ["approved", "rejected"]}.get(row["status"], [])
        buttons = "".join(f"<button name='status' value='{x}'>{esc(x.title())}</button>" for x in actions)
        body = row["caption"] + "\n\n" + row["article_url"]
        cards.append(f"""<article><h2>{esc(row['title'])}</h2><p>Profile: <strong>{esc(row['profile'])}</strong> · {esc(row['status'])}</p>
        <textarea readonly rows='5'>{esc(body)}</textarea><p><a href='{esc(row['article_url'],quote=True)}' target='_blank' rel='noopener'>Read article</a></p>
        <form method='post'><input type='hidden' name='csrf' value='{csrf(handler)}'><input type='hidden' name='event_id' value='{esc(row['event_id'])}'>
        <label>Published post URL <input name='external_url' type='url' value='{esc(row['external_url'] or '',quote=True)}'></label>
        <label>Review/failure note <input name='note' maxlength='1000'></label>{buttons}</form></article>""")
    handler.send_html("""<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
    <title>Newsroom review queue</title><style>body{font:16px system-ui;max-width:980px;margin:32px auto;padding:0 16px;background:#f6f7f9;color:#142033}article{background:white;padding:24px;margin:20px 0;border:1px solid #ddd;border-radius:10px}textarea,input{box-sizing:border-box;width:100%;padding:10px}button{padding:10px 16px;margin:12px 8px 0 0}label{display:block;margin:10px 0}</style>
    <a href='/'>Coordinator dashboard</a><h1>Newsroom review queue</h1><p>Review the exact caption, destination and article. Approve, copy the text, publish manually in Truth Social, then record the real post URL. Approval alone does not post anything.</p>""" + ("".join(cards) or "<p>No article tasks yet.</p>"))
    return True
