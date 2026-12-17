"""Phase 2 IMAP paging + tracking base URL."""
import os

from lib import mailer
from lib.engine import base_url


class FakeIMAP:
    def __init__(self, *a, **k):
        pass

    def login(self, *a):
        pass

    def select(self, *a, **k):
        pass

    def uid(self, cmd, *args):
        if cmd == "search":
            return "OK", [b" ".join(str(i).encode() for i in range(1, 501))]
        uid = args[0]
        raw = f"From: a{uid}@example.com\r\nSubject: hi\r\nMessage-ID: <m{uid}>\r\n\r\nbody".encode()
        return "OK", [(b"1 (RFC822 {1}", raw)]

    def logout(self):
        pass


def test_imap_fetch_oldest_batch_first(monkeypatch):
    monkeypatch.setattr(mailer.imaplib, "IMAP4_SSL", FakeIMAP)
    sender = {"imap_host": "imap.example.com", "imap_port": 993,
              "imap_user": "u@example.com", "smtp_user": "u@example.com",
              "email": "u@example.com"}
    monkeypatch.setattr(mailer, "_sender_password", lambda s, kind: "x")
    msgs, max_uid = mailer.fetch_new(sender, 0)
    assert len(msgs) == 200 and max_uid == 200  # oldest, cursor resumable
    msgs2, max_uid2 = mailer.fetch_new(sender, max_uid)
    assert len(msgs2) == 200 and max_uid2 == 400


def test_base_url_public_app_domain(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://app.rohenceflow.com/")
    assert base_url() == "https://app.rohenceflow.com"
    monkeypatch.setenv("PUBLIC_BASE_URL", "app.rohenceflow.com")  # invalid: no scheme
    monkeypatch.delenv("APP_URL", raising=False)
    assert base_url() == "https://outreachforge.onrender.com"
    monkeypatch.delenv("PUBLIC_BASE_URL")
    assert base_url() == "https://outreachforge.onrender.com"
