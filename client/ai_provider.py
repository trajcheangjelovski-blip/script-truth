"""Shared text transport. Legacy paid settings are retained but never auto-selected."""
from __future__ import annotations
import hashlib
import ipaddress
import json
import time
from urllib.parse import urlparse
import requests


def provider(cfg: dict) -> str:
    value = str(cfg.get("provider", "ollama")).lower()
    if value not in {"ollama", "openai"}:
        raise ValueError("Unknown AI provider; fallback is disabled")
    return value


def private_gateway(url: str) -> str:
    u = urlparse(url)
    if u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError("Invalid local gateway URL")
    try:
        ip = ipaddress.ip_address(u.hostname)
    except ValueError:
        if "." in u.hostname:
            raise ValueError("Use a private IP or Docker service name for the gateway") from None
    else:
        if not (ip.is_private or ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10")) or ip.is_unspecified:
            raise ValueError("Public gateways are disabled in local mode")
    return url.rstrip("/")


def responses(cfg: dict, payload: dict, *, timeout: int = 90) -> requests.Response:
    if provider(cfg) == "openai":
        key = str(cfg.get("api_key") or "").strip()
        if not key:
            raise ValueError("Explicit OpenAI mode requires an API key")
        # Restrict paid calls to the documented provider; never leak its key to a custom URL.
        result = requests.post("https://api.openai.com/v1/responses", headers={"Authorization": f"Bearer {key}"},
                               json=payload, timeout=(10, timeout), allow_redirects=False)
        result.raise_for_status()
        return result
    url = private_gateway(str(cfg.get("gateway_url") or "http://127.0.0.1:8091"))
    token = str(cfg.get("gateway_token") or "")
    if len(token) < 32:
        raise ValueError("Configure a local gateway token (32+ characters); paid fallback is disabled")
    payload = dict(payload)
    payload["model"] = str(cfg.get("local_model") or "qwen3.5:9b")
    payload.pop("reasoning", None)
    key = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": key}
    session = requests.Session()
    session.trust_env = False
    with session:
        submitted = session.post(url + "/v1/jobs", headers=headers,
                                 json={"mode": "responses", "lane": "social", "payload": payload},
                                 timeout=(5, 15), allow_redirects=False)
        submitted.raise_for_status()
        job_id = submitted.json().get("id", "")
        if len(job_id) != 64 or any(c not in "0123456789abcdef" for c in job_id):
            raise ValueError("Invalid gateway job identifier")
        deadline = time.monotonic() + max(1, int(cfg.get("wait_seconds", 900)))
        while time.monotonic() < deadline:
            response = session.get(url + "/v1/jobs/" + job_id, headers=headers, timeout=(5, 15), allow_redirects=False)
            response.raise_for_status()
            job = response.json()
            if job.get("state") == "done":
                result = requests.Response()
                result.status_code = 200
                result._content = json.dumps(job["result"]).encode()
                return result
            if job.get("state") == "failed":
                raise ValueError("Local AI job failed; review gateway job " + job_id)
            time.sleep(1)
    raise TimeoutError("Local AI is still queued; retry the same request: " + job_id)


def require_authorization(account: dict, action: str) -> None:
    """An access token is not evidence of platform permission for automation."""
    auth = account.get("platform_authorization") or {}
    if auth.get("allowed") is not True or not str(auth.get("reference") or "").strip() or action not in auth.get("actions", []):
        raise PermissionError("Platform automation authorization is not recorded for " + action + "; prepare a draft and publish manually")


def authorized(account: dict, action: str) -> bool:
    try:
        require_authorization(account, action)
        return True
    except PermissionError:
        return False
