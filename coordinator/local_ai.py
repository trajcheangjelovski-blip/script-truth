"""Durable single-worker Ollama gateway. No cloud fallback or platform posting.

Run one process only: python local_ai.py. Bind to loopback/private network.
Clients submit idempotent jobs and poll; disconnecting never loses a request.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import requests
from jsonschema import Draft202012Validator

LOG = logging.getLogger("local_ai")
MAX_BODY = 256_000


def private_url(url: str) -> str:
    """Reject public destinations, credentials, redirects and unexpected URL paths."""
    u = urlparse(url)
    if u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError("Use an HTTP(S) private-network URL without credentials")
    for address in socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80)):
        ip = ipaddress.ip_address(address[4][0])
        if not (ip.is_loopback or ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")) or ip.is_unspecified:
            raise ValueError("Public AI destinations are disabled")
    return url.rstrip("/")


def normalize(payload: dict, mode: str, model: str, context: int) -> tuple[dict, dict | None]:
    if payload.get("model") and payload["model"] != model:
        raise ValueError("Requested model does not match the single configured local model")
    if mode not in {"chat", "responses"} or payload.get("stream"):
        raise ValueError("Only non-streaming text requests are supported")
    if mode == "responses":
        if not isinstance(payload.get("input"), str):
            raise ValueError("Responses input must be text")
        messages = [{"role": "system", "content": str(payload.get("instructions", ""))},
                    {"role": "user", "content": payload["input"]}]
        fmt = (payload.get("text") or {}).get("format") or {}
        schema = fmt.get("schema") if fmt.get("type") == "json_schema" else None
    else:
        messages = payload.get("messages")
        fmt = payload.get("response_format") or {}
        schema = (fmt.get("json_schema") or {}).get("schema") if fmt.get("type") == "json_schema" else None
    if not isinstance(messages, list) or not messages or len(messages) > 32:
        raise ValueError("A bounded message list is required")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"system", "user", "assistant"} or not isinstance(message.get("content"), str):
            raise ValueError("Text messages only; images require a separately configured rights workflow")
    if schema is not None:
        if not isinstance(schema, dict):
            raise ValueError("Invalid JSON schema")
        # Schemas are supplied by applications; never retrieve external references.
        if '"$ref"' in json.dumps(schema):
            raise ValueError("Schema references are disabled")
        Draft202012Validator.check_schema(schema)
    output = min(4096, max(64, int(payload.get("max_completion_tokens") or payload.get("max_output_tokens") or payload.get("max_tokens") or 3072)))
    # Conservative byte bound: do not silently truncate evidence. Tune from benchmark data.
    input_bytes = len(json.dumps(messages, ensure_ascii=False).encode()) + len(json.dumps(schema).encode())
    if input_bytes > (context - output - 512) * 2:
        raise ValueError("Input exceeds context budget; reduce source excerpts or configure a tested larger context")
    native = {"model": model, "messages": messages, "stream": False, "think": False,
              "keep_alive": "5m", "options": {"num_ctx": context, "num_predict": output, "temperature": 0.2}}
    if schema is not None:
        native["format"] = schema
    elif fmt.get("type") == "json_object":
        native["format"] = "json"
    return native, schema


def completion(data: dict, schema: dict | None, mode: str) -> dict:
    content = (data.get("message") or {}).get("content", "")
    if data.get("done") is not True or data.get("done_reason") != "stop" or not isinstance(content, str) or not content.strip():
        raise ValueError("Incomplete or empty model response")
    # Thinking is a separate Ollama field; never accept leaked reasoning as prose.
    if "<think>" in content or "</think>" in content:
        raise ValueError("Reasoning leaked into final content")
    if schema is not None:
        Draft202012Validator(schema).validate(json.loads(content))
    metrics = {k: data.get(k, 0) for k in ("total_duration", "load_duration", "prompt_eval_count", "prompt_eval_duration", "eval_count", "eval_duration")}
    result = {"model": data.get("model"), "provider": "ollama", "metrics": metrics,
              "usage": {"prompt_tokens": data.get("prompt_eval_count", 0), "completion_tokens": data.get("eval_count", 0)}}
    if mode == "chat":
        result["choices"] = [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}]
    else:
        result.update({"status": "completed", "output_text": content, "output": [{"type": "message", "content": [{"type": "output_text", "text": content}]}]})
    return result


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class Store:
    def __init__(self, path: str | Path, capacity: int = 200):
        self.path, self.capacity = str(path), capacity
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS ai_jobs (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, payload TEXT NOT NULL,
                    mode TEXT NOT NULL, lane TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, result TEXT, error TEXT);
                CREATE INDEX IF NOT EXISTS ai_jobs_ready ON ai_jobs(state, available_at, lane);
                CREATE TABLE IF NOT EXISTS ai_worker (id INTEGER PRIMARY KEY CHECK(id=1), heartbeat REAL, status TEXT);
            """)

    def connect(self):
        con = sqlite3.connect(self.path, timeout=30, factory=ClosingConnection)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=30000")
        return con

    def submit(self, key: str, payload: dict, mode: str, lane: str) -> str:
        if not key or len(key) > 200 or lane not in {"urgent", "news", "social"}:
            raise ValueError("Invalid idempotency key or lane")
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        fingerprint = hashlib.sha256((mode + raw).encode()).hexdigest()
        job_id = hashlib.sha256(key.encode()).hexdigest()
        now = time.time()
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute("SELECT fingerprint FROM ai_jobs WHERE id=?", (job_id,)).fetchone()
            if existing:
                if existing[0] != fingerprint:
                    raise ValueError("Idempotency key reused with different input")
                return job_id
            if con.execute("SELECT count(*) FROM ai_jobs WHERE state IN ('queued','running')").fetchone()[0] >= self.capacity:
                raise OverflowError("AI queue full; retry later with the same key")
            con.execute("INSERT INTO ai_jobs(id,fingerprint,payload,mode,lane,available_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                        (job_id, fingerprint, raw, mode, lane, now, now, now))
        return job_id

    def get(self, job_id: str) -> dict | None:
        with self.connect() as con:
            row = con.execute("SELECT id,state,attempts,created_at,updated_at,result,error FROM ai_jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            return None
        out = dict(row)
        out["result"] = json.loads(out["result"]) if out["result"] else None
        return out

    def recover(self):
        # Called only after obtaining the exclusive process lock.
        with self.connect() as con:
            con.execute("UPDATE ai_jobs SET state='queued',available_at=?,error='worker restarted' WHERE state='running'", (time.time(),))

    def claim(self, lane: str | None = None) -> dict | None:
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM ai_jobs WHERE state='queued' AND available_at<=? "
                              + ("AND lane=? " if lane else "")
                              + "ORDER BY CASE lane WHEN 'urgent' THEN 0 WHEN 'news' THEN 1 ELSE 2 END,created_at LIMIT 1",
                              (time.time(), lane) if lane else (time.time(),)).fetchone()
            if row:
                con.execute("UPDATE ai_jobs SET state='running',updated_at=? WHERE id=?", (time.time(), row["id"]))
                return dict(row)
        return None

    def finish(self, job_id: str, *, result: dict | None = None, error: str | None = None, transient: bool = False):
        with self.connect() as con:
            attempts = con.execute("SELECT attempts FROM ai_jobs WHERE id=?", (job_id,)).fetchone()[0] + 1
            state = "done" if result is not None else ("queued" if transient else "failed")
            delay = min(900, 5 * 2 ** min(attempts, 8)) + secrets.randbelow(5)
            con.execute("UPDATE ai_jobs SET state=?,attempts=?,result=?,error=?,available_at=?,updated_at=? WHERE id=?",
                        (state, attempts, json.dumps(result) if result is not None else None, error,
                         time.time() + delay, time.time(), job_id))

    def health(self) -> dict:
        with self.connect() as con:
            counts = dict(con.execute("SELECT state,count(*) FROM ai_jobs GROUP BY state").fetchall())
            worker = con.execute("SELECT * FROM ai_worker WHERE id=1").fetchone()
            failed = [dict(r) for r in con.execute("SELECT id,error,updated_at FROM ai_jobs WHERE state='failed' ORDER BY updated_at DESC LIMIT 12")]
        return {"provider": "ollama", "queue": counts, "worker": dict(worker) if worker else None, "failed_jobs": failed}

    def retry_failed(self, job_id: str) -> bool:
        with self.connect() as con:
            return con.execute("UPDATE ai_jobs SET state='queued',available_at=?,updated_at=?,error=NULL WHERE id=? AND state='failed'",
                               (time.time(), time.time(), job_id)).rowcount == 1


class Worker:
    def __init__(self, store: Store, url: str, model: str, context: int = 16384):
        self.store, self.url, self.model, self.context = store, private_url(url), model, context
        if urlparse(self.url).path not in {"", "/"} or ":cloud" in model or model.endswith("-cloud"):
            raise ValueError("Only local Ollama models and a base URL are allowed")
        self.session = requests.Session()
        self.session.trust_env = False  # never proxy private evidence through host proxy settings
        self.turn = 0

    def step(self) -> bool:
        # 4 urgent/news jobs, then a regular-news turn and a social turn if present.
        preferred = {4: "news", 5: "social"}.get(self.turn % 6)
        job = (self.store.claim(preferred) if preferred else None) or self.store.claim()
        if not job:
            return False
        self.turn += 1
        try:
            payload = json.loads(job["payload"])
            native, schema = normalize(payload, job["mode"], self.model, self.context)
            headers = {}
            if os.getenv("OLLAMA_TOKEN"):
                headers["Authorization"] = "Bearer " + os.environ["OLLAMA_TOKEN"]
            response = self.session.post(self.url + "/api/chat", json=native, headers=headers,
                                         timeout=(10, 900), allow_redirects=False)
            if response.status_code == 429 or response.status_code >= 500:
                self.store.finish(job["id"], error=f"Ollama HTTP {response.status_code}", transient=True)
            elif response.status_code != 200:
                self.store.finish(job["id"], error=f"Ollama HTTP {response.status_code}; check model and configuration")
            else:
                result = completion(response.json(), schema, job["mode"])
                self.store.finish(job["id"], result=result)
                LOG.info(json.dumps({"event": "ai_completed", "job": job["id"], "model": self.model, "metrics": result["metrics"]}))
        except (requests.ConnectionError, requests.Timeout):
            self.store.finish(job["id"], error="Local worker unavailable; retry scheduled", transient=True)
        except Exception as exc:
            # Never log source text, generated output, secrets or HTTP response bodies.
            self.store.finish(job["id"], error=f"Invalid AI response/configuration ({type(exc).__name__}); review required")
        return True


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, *_args):
        pass

    def send(self, data: dict, status: int = 200):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self) -> bool:
        expected = "Bearer " + self.server.token
        if not hmac.compare_digest(self.headers.get("Authorization", ""), expected):
            self.send({"error": "Unauthorized"}, 401)
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        if self.path == "/health":
            return self.send(self.server.store.health() | {"model": self.server.model})
        if self.path.startswith("/v1/jobs/"):
            row = self.server.store.get(self.path.rsplit("/", 1)[-1])
            return self.send(row or {"error": "Not found"}, 200 if row else 404)
        self.send({"error": "Not found"}, 404)

    def do_POST(self):
        if not self.authorized():
            return
        if self.path.startswith("/v1/jobs/") and self.path.endswith("/retry"):
            job_id = self.path.split("/")[-2]
            updated = self.server.store.retry_failed(job_id)
            return self.send({"retried": updated}, 200 if updated else 409)
        if self.path != "/v1/jobs":
            return self.send({"error": "Not found"}, 404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                return self.send({"error": "Request too large or empty"}, 413)
            body = json.loads(self.rfile.read(length))
            normalize(body["payload"], body["mode"], self.server.model, self.server.context)
            job_id = self.server.store.submit(self.headers.get("Idempotency-Key", ""), body["payload"], body["mode"], body.get("lane", "news"))
            self.send({"id": job_id}, 202)
        except OverflowError:
            self.send({"error": "Queue full; retry later"}, 429)
        except Exception as exc:
            self.send({"error": f"Invalid request ({type(exc).__name__})"}, 422)


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    token = os.environ.get("LOCAL_AI_TOKEN", "")
    if len(token) < 32:
        raise SystemExit("Set LOCAL_AI_TOKEN to a random secret of at least 32 characters")
    path = Path(os.environ.get("LOCAL_AI_DB", str(Path(__file__).with_name("local_ai.db"))))
    # Cross-platform exclusive lock is released by the OS on process death.
    import portalocker
    with portalocker.Lock(str(path) + ".lock", timeout=0):
        store = Store(path, int(os.environ.get("LOCAL_AI_QUEUE_CAPACITY", "200")))
        store.recover()
        worker = Worker(store, os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
                        os.environ.get("OLLAMA_MODEL", "qwen3.5:9b"), int(os.environ.get("OLLAMA_CONTEXT_LENGTH", "16384")))
        def heartbeat():
            while True:
                status = {"gateway": "running", "ollama_reachable": False, "loaded_models": []}
                try:
                    with requests.Session() as probe:
                        probe.trust_env = False
                        headers = {"Authorization": "Bearer " + os.environ["OLLAMA_TOKEN"]} if os.getenv("OLLAMA_TOKEN") else {}
                        result = probe.get(worker.url + "/api/ps", headers=headers, timeout=(3, 5), allow_redirects=False)
                        result.raise_for_status()
                        status.update(ollama_reachable=True, loaded_models=[{k: m.get(k) for k in ("name", "size", "size_vram", "context_length")} for m in result.json().get("models", [])])
                except Exception:
                    pass
                with store.connect() as con:
                    con.execute("INSERT OR REPLACE INTO ai_worker VALUES(1,?,?)", (time.time(), json.dumps(status)))
                time.sleep(10)
        def loop():
            while True:
                if not worker.step():
                    time.sleep(1)
        threading.Thread(target=loop, daemon=True).start()
        threading.Thread(target=heartbeat, daemon=True).start()
        server = ThreadingHTTPServer((os.environ.get("LOCAL_AI_BIND", "127.0.0.1"), int(os.environ.get("LOCAL_AI_PORT", "8091"))), Handler)
        server.token, server.store, server.model, server.context = token, store, worker.model, worker.context
        server.serve_forever()


if __name__ == "__main__":
    main()
