"""The KMS providers and the recovery key (crypto/kms.py, vault.py, recovery.py)."""
from __future__ import annotations

import asyncio
import logging
import os
import stat
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom.crypto import DecryptError, KMSRefused, KMSUnavailable, LocalKeyFile, VaultTransit, recovery  # noqa: E402

from helpers_crypto import FakeTransit  # noqa: E402

KEY = b"0123456789abcdef-this-is-a-user-key"
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


# -- the local file ----------------------------------------------------------------------------------------------------
def test_local_file(tmp_path):
    path = tmp_path / "secrets" / "org.key"
    kms = LocalKeyFile(path)

    async def go():
        wrapped = await kms.wrap(KEY, "user:a")
        assert await LocalKeyFile(path).unwrap(wrapped, "user:a") == KEY
        with pytest.raises(KMSRefused):
            await kms.unwrap(wrapped, "user:b")
        for bad in (wrapped[:-4], wrapped[:-6] + "AAAAAA", "local:1:nope:AAAA", "local:1:", "vault:v1:AAAA"):
            with pytest.raises(KMSRefused):
                await kms.unwrap(bad, "user:a")
        kms.rotate()
        newer = await kms.wrap(KEY, "user:a")
        assert newer.split(":")[2] != wrapped.split(":")[2]
        assert await kms.unwrap(wrapped, "user:a") == await kms.unwrap(newer, "user:a") == KEY
        path.unlink()
        with pytest.raises(KMSRefused, match="missing"):
            await kms.unwrap(wrapped, "user:a")
        assert not path.exists()                 # reading must never make a new key
    asyncio.run(go())
    assert [p.name for p in path.parent.iterdir()] == []


@posix
def test_local_file_permissions(tmp_path, caplog):
    path = tmp_path / "s" / "org.key"
    asyncio.run(LocalKeyFile(path).wrap(KEY, "u"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    path.chmod(0o644)
    asyncio.run(LocalKeyFile(path).wrap(KEY, "u"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and "other users" in caplog.text


def test_damaged_local_file(tmp_path):
    path = tmp_path / "org.key"
    for text in ("", "secret-junk", "[]", '{"version": 1, "current": "a", "keys": {"a": "c2hvcnQ="}}', '{"version": 2}', '{"version":1,"current":[],"keys":[]}'):
        path.write_text(text)
        with pytest.raises(KMSRefused, match="damaged") as e:
            asyncio.run(LocalKeyFile(path).wrap(KEY, "u"))
        assert e.value.__context__ is None and path.read_text() == text


def test_two_processes_make_one_key(tmp_path):
    code = ("import asyncio,sys;from pathlib import Path;from wardroom.crypto import LocalKeyFile;sys.stdin.readline();"
            "print(asyncio.run(LocalKeyFile(Path(sys.argv[1])).wrap(b'x','u')))")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    running = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "org.key")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
               for _ in range(6)]
    for p in running:
        p.stdin.write("\n")
        p.stdin.flush()
    wrapped = [p.communicate(timeout=60)[0].strip() for p in running]
    assert len({w.split(":")[2] for w in wrapped}) == 1
    kms = LocalKeyFile(tmp_path / "org.key")
    assert all(asyncio.run(kms.unwrap(w, "u")) == b"x" for w in wrapped)


def test_rotation_is_exclusive(tmp_path):
    kms = LocalKeyFile(tmp_path / "org.key")
    with pytest.raises(KMSRefused):
        kms.rotate()
    asyncio.run(kms.wrap(KEY, "u"))
    (tmp_path / ".org.key.lock").touch()
    with pytest.raises(KMSRefused, match="another rotation"):
        kms.rotate()


# -- Vault -------------------------------------------------------------------------------------------------------------
def with_vault(tmp_path, body, *, server=None, **options):
    (tmp_path / "token").write_text("good-token\n")

    async def go():
        async with server or FakeTransit() as vault:
            await body(vault, VaultTransit(vault.address, options.pop("key", "wardroom"), tmp_path / "token", **options))
    asyncio.run(go())


def test_vault_round_trip(tmp_path):
    async def body(vault, kms):
        wrapped = await kms.wrap(KEY, "user:a")
        assert wrapped.startswith("vault:v1:") and await kms.unwrap(wrapped, "user:a") == KEY
        with pytest.raises(KMSRefused) as e:
            await kms.unwrap(wrapped, "user:b")
        assert e.value.status == 400
        vault.versions.append(os.urandom(32))
        newer = await kms.wrap(KEY, "user:a")
        assert newer.startswith("vault:v2:") and await kms.unwrap(wrapped, "user:a") == await kms.unwrap(newer, "user:a") == KEY
        path, headers, sent = vault.requests[-1]
        assert path == "/v1/team/transit/decrypt/wardroom" and headers["X-Vault-Namespace"] == "org/x" and headers["X-Vault-Request"] == "true"
        assert sent["context"] == sent["associated_data"]
    with_vault(tmp_path, body, mount="team/transit", namespace="org/x")


@pytest.mark.parametrize("server,fine", [(dict(derived=True, knows_aad=False), True), (dict(derived=False, knows_aad=True), True),
                                         (dict(derived=False, knows_aad=False), False)])
def test_vault_must_bind_the_context(tmp_path, server, fine):
    async def body(vault, kms):
        if fine:
            assert await kms.unwrap(await kms.wrap(KEY, "user:a"), "user:a") == KEY
        else:
            with pytest.raises(KMSRefused, match="ignores the context"):
                await kms.wrap(KEY, "user:a")
    with_vault(tmp_path, body, server=FakeTransit(**server))


@pytest.mark.parametrize("status,error", [(400, KMSRefused), (403, KMSRefused), (404, KMSRefused), (307, KMSUnavailable), (412, KMSUnavailable),
                                          (429, KMSUnavailable), (473, KMSUnavailable), (500, KMSUnavailable), (502, KMSUnavailable), (503, KMSUnavailable)])
def test_vault_statuses_and_silence_about_secrets(tmp_path, caplog, status, error):
    caplog.set_level(logging.DEBUG)

    async def body(vault, kms):
        wrapped = await kms.wrap(KEY, "user:a")
        vault.status, count = status, len(vault.requests)
        for ask in (kms.wrap(KEY, "user:a"), kms.unwrap(wrapped, "user:a")):
            with pytest.raises(error) as e:
                await ask
            told = "".join(traceback.format_exception(e.value)) + repr(kms) + repr(vars(e.value)) + caplog.text
            assert "good-token" not in told and "MDEyMzQ1" not in told and str(status) in str(e.value)
        assert len(vault.requests) == count + 2          # the redirect was not followed
    with_vault(tmp_path, body)


def test_vault_away_slow_or_not_vault(tmp_path):
    async def body(vault, kms):
        await kms.wrap(KEY, "u")
        for answer in ("<html>", "[]", '{"data": null}', '{"data": {"ciphertext": 5}}', '{"data": {"ciphertext": "x"}}', "x" * 100_000):
            vault.body = answer
            with pytest.raises(KMSUnavailable):
                await kms.wrap(KEY, "u")
        vault.body, vault.delay = None, 5
        with pytest.raises(KMSUnavailable) as e:
            await kms.wrap(KEY, "u")
        assert "TimeoutError" in str(e.value) and e.value.__context__ is None
        await vault.runner.cleanup()
        with pytest.raises(KMSUnavailable):
            await kms.wrap(KEY, "u")
    with_vault(tmp_path, body, timeout=0.5)


def test_vault_token_rotation(tmp_path):
    token = tmp_path / "token"

    async def body(vault, kms):
        await kms.wrap(KEY, "u")
        vault.tokens = {"next-token"}
        with pytest.raises(KMSRefused):
            await kms.wrap(KEY, "u")
        token.write_text("next-token")
        await kms.wrap(KEY, "u")
        vault.tokens = {"third-token"}           # replaced while the request with the old one is under way
        vault.on_request = lambda: token.write_text("third-token")
        await kms.wrap(KEY, "u")
        vault.on_request = None
        for broken in ("", "two\nlines", "umläut"):
            token.write_text(broken, encoding="utf-8")
            with pytest.raises(KMSUnavailable) as e:
                await kms.wrap(KEY, "u")
            assert "lines" not in str(e.value)
        token.unlink()
        with pytest.raises(KMSUnavailable):
            await kms.wrap(KEY, "u")
    with_vault(tmp_path, body)


def test_vault_configuration(tmp_path):
    for bad in ("http://vault.example.com:8200", "vault:8200", "ftp://x", "https://user:pw@vault", "https://"):
        with pytest.raises(ValueError):
            VaultTransit(bad, "k", tmp_path / "t")
    VaultTransit("http://vault.internal", "k", tmp_path / "t", allow_http=True)
    with pytest.raises(OSError):
        VaultTransit("https://vault", "k", tmp_path / "t", ca_file=tmp_path / "no-such-ca")


def test_vault_custom_ca(tmp_path):
    """A server whose certificate only the given CA vouches for: accepted with it, unreachable without."""
    import datetime
    import ipaddress
    import ssl

    from aiohttp import web
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key, now = ec.generate_private_key(ec.SECP256R1()), datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(True, None), True).sign(key, hashes.SHA256()))
    ca, private = tmp_path / "ca.pem", tmp_path / "key.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (tmp_path / "token").write_text("good-token")

    async def go():
        vault, context = FakeTransit(), ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(ca, private)
        app = web.Application()
        app.router.add_post("/v1/{mount}/{action}/{key}", vault.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context)
        await site.start()
        address = "https://127.0.0.1:%d" % site._server.sockets[0].getsockname()[1]
        try:
            kms = VaultTransit(address, "wardroom", tmp_path / "token", ca_file=ca)
            assert await kms.unwrap(await kms.wrap(KEY, "u"), "u") == KEY
            count = len(vault.requests)
            with pytest.raises(KMSUnavailable, match="Certificate"):
                await VaultTransit(address, "wardroom", tmp_path / "token").wrap(KEY, "u")
            assert len(vault.requests) == count
        finally:
            await runner.cleanup()
    asyncio.run(go())


# -- recovery ----------------------------------------------------------------------------------------------------------
def test_recovery_key():
    private, public = recovery.generate()
    wrapped = recovery.wrap(public, KEY, "user:a")
    assert recovery.unwrap(private, wrapped, "user:a") == KEY and wrapped != recovery.wrap(public, KEY, "user:a")
    head, sealed = wrapped.rsplit(":", 1)
    for bad in (sealed[:-8], "", "AAAA", "?", "A" * 8 + sealed[8:], sealed[:-8] + "AAAAAAAA"):
        with pytest.raises(DecryptError):
            recovery.unwrap(private, f"{head}:{bad}", "user:a")
    with pytest.raises(DecryptError):
        recovery.unwrap(private, wrapped, "user:b")
    with pytest.raises(DecryptError):
        recovery.unwrap(recovery.generate()[0], wrapped, "user:a")
