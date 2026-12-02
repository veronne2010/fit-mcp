#!/usr/bin/env python3
"""Generate UI_PASSWORD_HASH without storing the plaintext password."""
from __future__ import annotations
import base64
import getpass
import secrets
import hashlib

iterations = 310_000
password = getpass.getpass("Password UI (minimo 14 caratteri): ")
confirm = getpass.getpass("Ripeti password: ")
if password != confirm:
    raise SystemExit("Le password non coincidono.")
if len(password) < 14:
    raise SystemExit("Scegli una password di almeno 14 caratteri.")
salt = secrets.token_urlsafe(18)
derived = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
encoded = base64.urlsafe_b64encode(derived).rstrip(b"=").decode()
print("\nUI_PASSWORD_HASH=" + f"pbkdf2_sha256${iterations}${salt}${encoded}")
