#!/usr/bin/env python3
"""Client-side license validation for Truth Social Scheduler v5.2.

Licenses are Ed25519-signed tokens issued by the separate admin tool. The
private signing key is never shipped with the client. Each license is bound to
one Windows machine ID and can optionally expire.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization

BASE_DIR = Path(__file__).resolve().parent
LICENSE_PATH = BASE_DIR / "license.lic"
PRODUCT_ID = "truth_scheduler"
TOKEN_PREFIX = "TSL1"
PUBLIC_KEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAYF4jY2y96/4EcrOz+a23ggVwXMtSaDnInytvw75pHis=
-----END PUBLIC KEY-----
"""


@dataclass(frozen=True)
class LicenseStatus:
    valid: bool
    reason: str
    claims: dict[str, Any] | None = None

    @property
    def customer(self) -> str:
        return str((self.claims or {}).get("customer") or "")

    @property
    def expires_at(self) -> str:
        value = (self.claims or {}).get("expires_at")
        return str(value or "Perpetual")


def _b64decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def _read_windows_machine_guid() -> str | None:
    if os.name != "nt":
        return None
    try:
        import winreg
        access = winreg.KEY_READ
        try:
            access |= winreg.KEY_WOW64_64KEY
        except AttributeError:
            pass
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            access,
        ) as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
            return str(value).strip()
    except Exception:
        return None


def _read_linux_machine_id() -> str | None:
    for p in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            value = p.read_text(encoding="utf-8").strip()
            if value:
                return value
        except Exception:
            pass
    return None


def raw_machine_identity() -> str:
    """Return a stable local identity source without exposing it to licenses."""
    guid = _read_windows_machine_guid()
    if guid:
        return "win:" + guid
    linux_id = _read_linux_machine_id()
    if linux_id:
        return "linux:" + linux_id
    # Fallback for unusual environments. This is less stable than MachineGuid.
    return "fallback:" + "|".join([
        platform.system(),
        platform.machine(),
        socket.gethostname(),
    ])


def machine_id() -> str:
    digest = hashlib.sha256(("TruthSchedulerLicense|" + raw_machine_identity()).encode("utf-8")).hexdigest().upper()
    short = digest[:16]
    return "TS-" + "-".join(short[i:i+4] for i in range(0, 16, 4))


def validate_token(token: str, *, expected_machine_id: str | None = None, now: datetime | None = None) -> LicenseStatus:
    token = str(token or "").strip()
    if not token:
        return LicenseStatus(False, "No license is installed.")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        return LicenseStatus(False, "The license format is invalid.")
    try:
        payload_bytes = _b64decode(parts[1])
        signature = _b64decode(parts[2])
        public_key = serialization.load_pem_public_key(PUBLIC_KEY_PEM)
        public_key.verify(signature, payload_bytes)
        claims = json.loads(payload_bytes.decode("utf-8"))
    except InvalidSignature:
        return LicenseStatus(False, "The license signature is invalid.")
    except Exception as exc:
        return LicenseStatus(False, f"The license could not be read: {exc}")

    if not isinstance(claims, dict):
        return LicenseStatus(False, "The license payload is invalid.")
    if claims.get("product") != PRODUCT_ID:
        return LicenseStatus(False, "This license is for a different product.", claims)

    expected = (expected_machine_id or machine_id()).strip().upper()
    licensed_machine = str(claims.get("machine_id") or "").strip().upper()
    if not licensed_machine or licensed_machine != expected:
        return LicenseStatus(False, f"This license belongs to another computer. Device ID: {expected}", claims)

    current = now or datetime.now(timezone.utc)
    expires = claims.get("expires_at")
    if expires:
        try:
            expiry = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if current >= expiry:
                return LicenseStatus(False, f"The license expired on {expiry.date().isoformat()}.", claims)
        except ValueError:
            return LicenseStatus(False, "The license expiry date is invalid.", claims)

    return LicenseStatus(True, "License valid.", claims)


def installed_token() -> str:
    env = os.environ.get("TRUTH_SCHEDULER_LICENSE", "").strip()
    if env:
        return env
    try:
        return LICENSE_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except Exception:
        return ""


def validate_installed_license() -> LicenseStatus:
    return validate_token(installed_token())


def install_token(token: str) -> LicenseStatus:
    status = validate_token(token)
    if not status.valid:
        return status
    LICENSE_PATH.write_text(str(token).strip() + "\n", encoding="utf-8")
    return status


def require_valid_license() -> LicenseStatus:
    status = validate_installed_license()
    if not status.valid:
        raise PermissionError(status.reason)
    return status


def ensure_license_gui(parent):
    """Show an activation-only dialog when the installed license is invalid."""
    status = validate_installed_license()
    if status.valid:
        return status

    import tkinter as tk
    from tkinter import messagebox, ttk

    result: dict[str, LicenseStatus | None] = {"status": None}
    win = tk.Toplevel(parent)
    win.title("Truth Scheduler License Activation")
    win.geometry("700x430")
    win.resizable(True, True)
    win.transient(parent)
    win.grab_set()

    frame = ttk.Frame(win, padding=16)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="A valid license is required", font=("Segoe UI", 14, "bold")).pack(anchor="w")
    reason_var = tk.StringVar(value=status.reason)
    ttk.Label(frame, textvariable=reason_var, wraplength=650).pack(anchor="w", pady=(6, 14))

    ttk.Label(frame, text="This computer's Device ID:").pack(anchor="w")
    device = machine_id()
    row = ttk.Frame(frame)
    row.pack(fill="x", pady=(4, 12))
    device_var = tk.StringVar(value=device)
    ent = ttk.Entry(row, textvariable=device_var, state="readonly")
    ent.pack(side="left", fill="x", expand=True)

    def copy_device():
        parent.clipboard_clear()
        parent.clipboard_append(device)
        parent.update_idletasks()

    ttk.Button(row, text="Copy Device ID", command=copy_device).pack(side="left", padx=(8, 0))

    ttk.Label(frame, text="Paste the license issued by the administrator:").pack(anchor="w")
    txt = tk.Text(frame, height=7, wrap="word")
    txt.pack(fill="both", expand=True, pady=(4, 10))

    def paste_token():
        try:
            txt.delete("1.0", "end")
            txt.insert("1.0", parent.clipboard_get())
        except Exception:
            pass

    def activate():
        token = txt.get("1.0", "end").strip()
        checked = install_token(token)
        if not checked.valid:
            reason_var.set(checked.reason)
            messagebox.showerror("License rejected", checked.reason, parent=win)
            return
        result["status"] = checked
        messagebox.showinfo("License activated", "The license is valid for this computer.", parent=win)
        win.destroy()

    def cancel():
        result["status"] = None
        win.destroy()

    buttons = ttk.Frame(frame)
    buttons.pack(fill="x")
    ttk.Button(buttons, text="Paste", command=paste_token).pack(side="left")
    ttk.Button(buttons, text="Exit", command=cancel).pack(side="right")
    ttk.Button(buttons, text="Activate License", command=activate).pack(side="right", padx=(0, 8))

    win.protocol("WM_DELETE_WINDOW", cancel)
    parent.wait_window(win)
    return result["status"]


def license_summary(status: LicenseStatus | None = None) -> str:
    status = status or validate_installed_license()
    if not status.valid:
        return "INVALID"
    claims = status.claims or {}
    customer = str(claims.get("customer") or "Licensed")
    expires = claims.get("expires_at")
    if expires:
        try:
            expires_text = datetime.fromisoformat(str(expires).replace("Z", "+00:00")).date().isoformat()
        except Exception:
            expires_text = str(expires)
        return f"{customer} / expires {expires_text}"
    return f"{customer} / perpetual"
