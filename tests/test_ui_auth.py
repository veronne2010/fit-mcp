import base64
import hashlib
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api.ui import _make_session, _read_session, _verify_password


class UIAuthTests(unittest.TestCase):
    def test_password_hash(self):
        salt = "test-salt"
        password = "correct horse battery staple"
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 310000)
        encoded = "pbkdf2_sha256$310000$" + salt + "$" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        self.assertTrue(_verify_password(password, encoded))
        self.assertFalse(_verify_password("wrong", encoded))

    def test_session_signature_and_username(self):
        secret = b"s" * 48
        token = _make_session("admin", secret)
        self.assertTrue(_read_session(token, secret, "admin"))
        self.assertFalse(_read_session(token, secret, "other"))
        self.assertFalse(_read_session(token + "x", secret, "admin"))
        self.assertFalse(_read_session(token, b"x" * 48, "admin"))


if __name__ == "__main__":
    unittest.main()
