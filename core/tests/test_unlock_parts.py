"""The parts of the unlock service that stand alone: security keys, the log outside, and mail."""
from __future__ import annotations

import asyncio
import json
import socket
import socketserver
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import mail  # noqa: E402
from wardroom.unlock import outlog, webauthn  # noqa: E402
from wardroom.unlock.store import Store  # noqa: E402
from wardroom.unlock.webauthn import UP, UV, Refused, b64u  # noqa: E402

from helpers_webauthn import SoftKey  # noqa: E402

RP, ORIGIN = "wardroom.example", "https://wardroom.example"


def registered(key: SoftKey) -> webauthn.Registered:
    return webauthn.register(key.create({"challenge": b64u(b"c" * 32)}), b"c" * 32, RP, ORIGIN)


# ------------------------------------------------------------------ security keys
@pytest.mark.parametrize("alg", ["es256", "ed25519"])
def test_a_key_registers_and_signs_exactly_what_it_was_shown(alg):
    key = SoftKey(alg)
    made = registered(key)
    act = {"act": "approve", "request": "un_1", "by": "usr_b"}
    count = webauthn.check(key.get({"challenge": b64u(webauthn.digest(act))}), webauthn.digest(act), RP, ORIGIN, made.key, made.count)
    assert count == 1
    other = {**act, "request": "un_2"}                                  # the same signature does not stand for another act
    with pytest.raises(Refused, match="something else"):
        webauthn.check(key.get({"challenge": b64u(webauthn.digest(act))}), webauthn.digest(other), RP, ORIGIN, made.key, count)


def test_what_cannot_be_checked_properly_is_refused_with_a_sentence():
    with pytest.raises(Refused, match="algorithm -257"):
        registered(SoftKey("rs256"))
    key = SoftKey()
    with pytest.raises(Refused, match="attestation of the form 'packed'"):
        webauthn.register(key.create({"challenge": b64u(b"c" * 32)}, fmt="packed"), b"c" * 32, RP, ORIGIN)
    with pytest.raises(Refused, match="another site"):
        webauthn.register(key.create({"challenge": b64u(b"c" * 32)}, rp_id="evil.example"), b"c" * 32, RP, ORIGIN)
    with pytest.raises(Refused, match="another page"):
        webauthn.register(key.create({"challenge": b64u(b"c" * 32)}, origin="https://evil.example"), b"c" * 32, RP, ORIGIN)
    with pytest.raises(Refused, match="something else"):
        webauthn.register(key.create({"challenge": b64u(b"d" * 32)}), b"c" * 32, RP, ORIGIN)
    key.flags = UP                                                      # a key without a PIN
    with pytest.raises(Refused, match="PIN"):
        registered(key)
    key.flags = UP | UV | webauthn.BE                                   # a passkey that syncs to other devices
    with pytest.raises(Refused, match="synced"):
        registered(key)


def test_a_changed_signature_or_a_counter_that_goes_back_is_refused():
    key = SoftKey()
    made = registered(key)
    challenge = webauthn.digest({"act": "x"})
    answer = key.get({"challenge": b64u(challenge)})
    sig = bytearray(webauthn.unb64u(answer["signature"]))
    sig[-1] ^= 1
    with pytest.raises(Refused, match="does not hold"):
        webauthn.check({**answer, "signature": b64u(bytes(sig))}, challenge, RP, ORIGIN, made.key, 0)
    count = webauthn.check(answer, challenge, RP, ORIGIN, made.key, 0)
    with pytest.raises(Refused, match="counter went back"):
        webauthn.check(answer, challenge, RP, ORIGIN, made.key, count)            # the same answer again
    other = SoftKey()
    with pytest.raises(Refused, match="does not hold"):
        webauthn.check(other.get({"challenge": b64u(challenge)}), challenge, RP, ORIGIN, made.key, 0)
    key.flags = UP | UV
    for broken in (b"", b"\x9f", b"\xa1\x01"):                          # CBOR that is cut short or indefinite
        with pytest.raises(Refused):
            webauthn.cbor(broken)


# ------------------------------------------------------------------ the log outside
class Collector:
    """An HTTPS log on loopback (plain http is allowed there), which can be told to misbehave."""

    def __init__(self):
        self.got, self.mode = [], "ok"

    async def __aenter__(self):
        from aiohttp import web

        async def take(request):
            body = await request.json()
            if self.mode == "down":
                return web.Response(status=503)
            if self.mode == "anything":
                return web.json_response({"ok": True})
            self.got.append(body)
            return web.json_response({"recorded": body["hash"], "receipt": f"r{len(self.got)}"})
        app = web.Application()
        app.router.add_post("/log", take)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/log"
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()


def test_an_entry_counts_only_once_the_log_names_it_and_the_chain_shows_a_change(tmp_path):
    async def go():
        async with Collector() as log:
            sink, store = outlog.from_setting(log.url), Store(tmp_path / "unlock.db")
            for n in range(3):
                e = store.append(webauthn.canonical({"n": n}), 0.0)
                if n == 1:
                    log.mode = "anything"                               # a proxy that says 200 to everything is not a log
                try:
                    store.recorded(e["seq"], await sink.record(e["seq"], e["prev"], e["hash"], e["body"]), 1.0)
                except outlog.NotRecorded as why:
                    assert "without naming" in str(why)
                log.mode = "ok"
            assert [e["seq"] for e in store.unrecorded()] == [2]           # (the service sends what is missing first: test_unlock.py)
            log.mode = "down"
            with pytest.raises(outlog.NotRecorded, match="503"):
                await sink.record(9, "x", "y", "{}")
            log.mode = "ok"
            for e in store.unrecorded():
                store.recorded(e["seq"], await sink.record(e["seq"], e["prev"], e["hash"], e["body"]), 2.0)
            seen = [g["seq"] for g in log.got]
            assert seen == [1, 3, 2] and all(g["hash"] == outlog.chain_hash(g["prev"], webauthn.canonical(g["entry"])) for g in log.got)
            assert store.broken_link() is None
            with pytest.raises(Exception, match="only added to"):
                store.run("UPDATE chain SET body='{}' WHERE seq=2")
            store.conn.execute("DROP TRIGGER chain_unchanged")          # as somebody with the file in hand could
            store.run("UPDATE chain SET body='{\"n\":7}' WHERE seq=2")
            assert store.broken_link() == 2
    asyncio.run(go())


def test_the_log_settings_say_what_is_wrong(tmp_path):
    assert outlog.from_setting(f"file:{tmp_path}/u.log", trial=True).trial
    with pytest.raises(ValueError, match="WARDROOM_UNLOCK_LOG_TRIAL=1"):
        outlog.from_setting(f"file:{tmp_path}/u.log")
    for bad, said in (("", "not set"), ("syslog://logs:514", "never says"), ("http://logs.example.org/x", "https")):
        with pytest.raises(ValueError, match=said):
            outlog.from_setting(bad)


# ------------------------------------------------------------------ mail
class FakeSMTP(socketserver.ThreadingTCPServer):
    """Just enough SMTP for smtplib, on loopback. `refuse` makes it say no to recipients."""
    allow_reuse_address, daemon_threads = True, True

    def __init__(self):
        self.mails, self.refuse, self.hello = [], False, []
        super().__init__(("127.0.0.1", 0), self.Handler)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            server, data, rcpt = self.server, None, []
            self.wfile.write(b"220 fake\r\n")
            for raw in self.rfile:
                line = raw.decode().rstrip("\r\n")
                if data is not None:
                    if line == ".":
                        server.mails.append({"to": rcpt, "data": "\n".join(data)})
                        data = None
                        self.wfile.write(b"250 ok\r\n")
                    else:
                        data.append(line[1:] if line.startswith("..") else line)
                    continue
                verb = line[:4].upper()
                if verb == "EHLO":
                    server.hello.append(line[5:])
                    self.wfile.write(b"250-fake\r\n250 8BITMIME\r\n")
                elif verb == "RCPT" and server.refuse:
                    self.wfile.write(b"550 no such person\r\n")
                elif verb == "RCPT":
                    rcpt.append(line)
                    self.wfile.write(b"250 ok\r\n")
                elif verb == "DATA":
                    data = []
                    self.wfile.write(b"354 go on\r\n")
                elif verb == "QUIT":
                    self.wfile.write(b"221 bye\r\n")
                    return
                else:
                    self.wfile.write(b"250 ok\r\n")


@pytest.fixture
def smtp():
    server = FakeSMTP()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_mail_goes_out_and_a_failure_is_a_sentence(smtp, monkeypatch):
    def look_up(*_):
        raise AssertionError("the name of this machine was looked up, which takes half a minute where no name server knows it")
    monkeypatch.setattr(socket, "getfqdn", look_up)
    sender = mail.from_environment({"WARDROOM_SMTP_HOST": "127.0.0.1", "WARDROOM_SMTP_PORT": str(smtp.server_address[1]), "WARDROOM_SMTP_SECURITY": "none",
                                    "WARDROOM_SMTP_FROM": "wardroom@example.org"})
    sender.send("ann@example.org", "Hello", "What was read: nothing.")
    assert len(smtp.mails) == 1 and "ann@example.org" in smtp.mails[0]["to"][0] and "What was read" in smtp.mails[0]["data"]
    assert smtp.hello == ["example.org"]
    assert [mail.Mailer("h", s).domain for s in ("Wardroom <w@mail.example.org>", "w@bücher.example")] == ["mail.example.org", "localhost"]
    smtp.refuse = True
    with pytest.raises(mail.MailFailed, match="refused the address ann@example.org"):
        sender.send("ann@example.org", "Hello", "x")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    with pytest.raises(mail.MailFailed, match="could not be reached"):
        mail.Mailer("127.0.0.1", "w@example.org", closed, "none", timeout=2).send("ann@example.org", "x", "y")
    assert mail.from_environment({}) is None
    with pytest.raises(ValueError, match="only for a mail server on this machine"):
        mail.from_environment({"WARDROOM_SMTP_HOST": "mail.example.org", "WARDROOM_SMTP_SECURITY": "none", "WARDROOM_SMTP_FROM": "w@example.org"})


def test_the_service_does_not_start_without_a_log_outside_or_on_a_local_install(tmp_path, monkeypatch, caplog):
    from wardroom.unlock.__main__ import main
    for name in ("WARDROOM_OIDC_ISSUER", "WARDROOM_UNLOCK_LOG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WARDROOM_HOME", str(tmp_path / "home"))
    assert main(["serve"]) == 5 and "for a shared install" in caplog.text
    monkeypatch.setenv("WARDROOM_OIDC_ISSUER", "https://id.example")
    monkeypatch.setenv("WARDROOM_PUBLIC_URL", "https://wardroom.example")
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "file")
    monkeypatch.setenv("WARDROOM_OIDC_CLIENT_ID", "wardroom")
    for url, said in (("", "WARDROOM_UNLOCK_URL is not set"), ("https://wardroom.example", "a host of its own"), ("https://example", "a host of its own"),
                      ("http://unlock.example.org", "https address")):
        monkeypatch.setenv("WARDROOM_UNLOCK_URL", url)
        assert main(["serve"]) == 5 and said in caplog.text, url
    monkeypatch.setenv("STOA_PUBLIC_URL", "https://apps.unlock.example")
    monkeypatch.setenv("WARDROOM_UNLOCK_URL", "https://unlock.example")
    assert main(["serve"]) == 5 and "hosted apps" in caplog.text
    monkeypatch.setenv("STOA_PUBLIC_URL", "https://apps.example")
    for apps in ("https://unlock.example", "https://example", "https://apps.unlock.example"):       # the apps' own setting: the same, above, below
        caplog.clear()
        monkeypatch.setenv("WARDROOM_APPS_URL", apps)
        assert main(["serve"]) == 5 and "hosted apps (WARDROOM_APPS_URL)" in caplog.text, apps
    monkeypatch.setenv("WARDROOM_APPS_URL", "https://apps.example.net")
    assert main(["serve"]) == 5 and "WARDROOM_UNLOCK_LOG is not set" in caplog.text
    monkeypatch.setenv("WARDROOM_UNLOCK_LOG", "syslog://logs.example:514")
    assert main(["serve"]) == 5 and "never says whether it kept" in caplog.text
    assert main([]) == 2
