"""Signing in through the organization's provider (signin.py, oidc.py), against a provider that is honest or is not."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import json
import logging
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import jwt
import pytest
from aiohttp import web
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from starlette.responses import Response

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import oidc  # noqa: E402
from wardroom.oidc import ConfigError, OidcConfig, SignInError  # noqa: E402
from wardroom.signin import (ATTEMPT_COOKIE, ATTEMPT_SECONDS, GROUPS, SESSION_COOKIE, Cookie, SignIn, groups_say,  # noqa: E402
                             local_path)

from helpers_oidc import (CALLBACK, CLIENT, EC_KEY, ED_KEY, OTHER_KEY, RSA_KEY, SECRET, START, accept, b64, public_jwk, sync,  # noqa: E402
                          unsigned, world)


async def refused(w, reason, browser=None, **changes):
    """A whole sign-in that must end in `reason`, with nobody signed in and no session made."""
    browser = {} if browser is None else browser
    before = w.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    with pytest.raises(SignInError) as e:
        await w.go(browser, **changes)
    assert e.value.reason == reason, e.value.detail
    assert w.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == before
    assert all(c.max_age == 0 for c in e.value.cookies)
    return e.value


# -- the way it should go ------------------------------------------------------------------------

@sync
async def test_signing_in(tmp_path):
    async with world(tmp_path) as w:
        browser = {}
        done = await w.go(browser, "/#/thread/th_1")
        assert done.location == "/#/thread/th_1" and done.user.name == "Alice" and done.user.email_verified is True
        assert (done.user.role, done.groups) == ("member", "missing")
        assert list(browser) == [SESSION_COOKIE], "the attempt's cookie is cleared"
        assert w.signin.current(browser) == done.user and w.signin.current({}) is None
        await w.go({})
        assert w.provider.count("/keys") == 1 and w.provider.count("/.well-known/openid-configuration") == 1, "both are kept"


@sync
async def test_a_public_client_sends_no_secret(tmp_path):
    async with world(tmp_path, public=True) as w:
        assert (await w.go({})).user.subject == "alice-1"


@sync
async def test_the_secret_goes_in_the_body_when_the_provider_wants_it_there(tmp_path):
    async with world(tmp_path) as w:
        w.provider.metadata = {"token_endpoint_auth_methods_supported": ["client_secret_post"]}
        assert (await w.go({})).user
    async with world(tmp_path) as w:
        w.provider.metadata = {"token_endpoint_auth_methods_supported": ["private_key_jwt"]}
        await refused(w, "bad_provider")


@pytest.mark.parametrize("key", [EC_KEY, ED_KEY], ids=["ES256", "EdDSA"])
@sync
async def test_other_kinds_of_key(tmp_path, key):
    async with world(tmp_path) as w:
        w.provider.keys, w.provider.signer = [public_jwk(RSA_KEY, "k1"), public_jwk(key, "k2")], key
        w.provider.header = {"kid": "k2"}
        assert (await w.go({})).user


@sync
async def test_a_replaced_secret_is_used_without_a_restart(tmp_path):
    async with world(tmp_path) as w:
        w.provider.secret = "another"
        assert "invalid_client" in (await refused(w, "misconfigured")).detail
        (tmp_path / "client_secret").write_text("another", encoding="utf-8")
        await w.go({})
        (tmp_path / "client_secret").unlink()
        await refused(w, "misconfigured")


# -- forged and wrong tokens ---------------------------------------------------------------------

def hs256_with_the_public_key(claims, form):
    pem = RSA_KEY.public_key().public_bytes(getattr(serialization.Encoding, form), serialization.PublicFormat.SubjectPublicKeyInfo)
    signed = unsigned(claims, {"alg": "HS256", "typ": "JWT", "kid": "k1"})[:-1]
    return signed + "." + b64(hmac.new(pem, signed.encode(), hashlib.sha256).digest())


def swap_payload(claims):
    good = jwt.encode(claims, RSA_KEY, "RS256", headers={"kid": "k1"}).split(".")
    return ".".join([good[0], b64(json.dumps({**claims, "sub": "root"}).encode()), good[2]])


FORGERIES = {
    "wrong key": lambda c: jwt.encode(c, OTHER_KEY, "RS256", headers={"kid": "k1"}),
    "wrong key, no key id": lambda c: jwt.encode(c, OTHER_KEY, "RS256"),
    "its own key in the header": lambda c: jwt.encode(c, OTHER_KEY, "RS256", headers={"kid": "k1", "jwk": public_jwk(OTHER_KEY, "k1")}),
    "key id of another type": lambda c: jwt.encode(c, EC_KEY, "ES256", headers={"kid": "k1"}),
    "alg none": lambda c: unsigned(c, {"alg": "none", "kid": "k1"}),
    "alg None": lambda c: unsigned(c, {"alg": "None", "kid": "k1"}),
    "alg is a list": lambda c: unsigned(c, {"alg": ["RS256"], "kid": "k1"}),
    "no alg": lambda c: unsigned(c, {"kid": "k1"}),
    "empty signature": lambda c: unsigned(c, {"alg": "RS256", "kid": "k1"}),
    "HS256, public key as PEM": lambda c: hs256_with_the_public_key(c, "PEM"),
    "HS256, public key as DER": lambda c: hs256_with_the_public_key(c, "DER"),
    "HS256, client secret": lambda c: jwt.encode(c, SECRET.ljust(32, "x"), "HS256", headers={"kid": "k1"}),
    "changed after signing": swap_payload,
    "unknown critical extension": lambda c: jwt.encode(c, RSA_KEY, "RS256", headers={"kid": "k1", "crit": ["x"], "x": 1}),
    "not a token": lambda c: "nonsense",
    "deeply nested": lambda c: ".".join([b64(b'{"alg":"RS256","kid":"k1"}'), b64(b"[" * 100_000), "AA"]),
    "nested header": lambda c: b64(b'{"alg":' + b"[" * 100_000) + ".e30.AA",
}


@pytest.mark.parametrize("name", FORGERIES)
@sync
async def test_a_forged_token_signs_nobody_in(tmp_path, name):
    async with world(tmp_path) as w:
        w.provider.forge = FORGERIES[name]
        await refused(w, "unverified")
        assert w.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def now(seconds=0):
    return START + seconds


WRONG = {
    "issuer": {"iss": "https://evil.example"}, "issuer with a slash": {"iss": "SLASH"}, "issuer in a list": {"iss": ["ISSUER"]},
    "no issuer": {"iss": None}, "audience": {"aud": "someone-else"}, "audience that contains ours": {"aud": CLIENT + "2"},
    "no audience": {"aud": None}, "empty audience": {"aud": []}, "audience as an object": {"aud": {CLIENT: 1}},
    "several audiences and no azp": {"aud": [CLIENT, "other"]}, "azp of another": {"aud": [CLIENT, "other"], "azp": "other"},
    "azp of another, one audience": {"azp": "other"}, "azp in a list": {"aud": [CLIENT, "other"], "azp": [CLIENT]},
    "nonce": {"nonce": "x" * 43}, "no nonce": {"nonce": None}, "nonce in a list": {"nonce": ["x"]}, "empty nonce": {"nonce": ""},
    "expired": {"exp": now(-61)}, "expired to the second": {"exp": now(-60)}, "no expiry": {"exp": None},
    "expiry NaN": {"exp": float("nan")}, "expiry infinite": {"exp": float("inf")}, "expiry true": {"exp": True},
    "expiry as text": {"exp": "9999999999"}, "issued in the future": {"iat": now(61)}, "no issue time": {"iat": None},
    "issue time NaN": {"iat": float("nan")}, "not yet valid": {"nbf": now(61)}, "nbf as text": {"nbf": "0"},
    "no subject": {"sub": None}, "empty subject": {"sub": ""}, "subject as a number": {"sub": 7}, "long subject": {"sub": "x" * 256},
    "subject with a zero byte": {"sub": "alice-1\0"}, "subject with half a character": {"sub": "\ud800"},
}


@pytest.mark.parametrize("name", WRONG)
@sync
async def test_a_wrong_claim_signs_nobody_in(tmp_path, name):
    async with world(tmp_path) as w:
        real = {"SLASH": w.provider.issuer + "/"}
        w.provider.claims = {k: real.get(v, v) if isinstance(v, str) else [w.provider.issuer] if v == ["ISSUER"] else v
                             for k, v in WRONG[name].items()}
        if name in ("no issuer", "issuer in a list", "no subject", "subject as a number"):      # PyJWT will not write these itself
            w.provider.forge = lambda c: signed_by_hand(c)
        await refused(w, "unverified")


def signed_by_hand(claims, key=RSA_KEY):
    text = unsigned(claims, {"alg": "RS256", "kid": "k1"})[:-1]
    return text + "." + b64(key.sign(text.encode(), padding.PKCS1v15(), hashes.SHA256()))


@sync
async def test_what_is_allowed_at_the_edges(tmp_path):
    async with world(tmp_path) as w:
        w.provider.forge = signed_by_hand
        assert (await w.go({})).user, "signing by hand works, so the refusals above are about the claims"
        w.provider.forge = None
        for claims in ({"exp": now(-59)}, {"iat": now(59)}, {"nbf": now(59)}, {"aud": [CLIENT]}, {"azp": CLIENT},
                       {"aud": ["other", CLIENT], "azp": CLIENT}):
            w.provider.claims = claims
            assert (await w.go({})).user, claims


@pytest.mark.parametrize("change", [{"use": "enc"}, {"alg": "RS512"}, {"n": 5}, {"n": "AQAB"}, {"e": None}, {"kty": "oct", "k": "AAAA"},
                                    {"kid": None}, {"d": "AQAB"}, {"kty": []}])
@sync
async def test_a_published_key_that_is_not_for_this_is_not_used(tmp_path, change):
    async with world(tmp_path) as w:
        w.provider.keys = [public_jwk(RSA_KEY, **{"kid": "k1", **change})]
        await refused(w, "unverified")


@sync
async def test_a_private_key_that_was_published_is_not_used(tmp_path):
    async with world(tmp_path) as w:
        private = jwt.get_algorithm_by_name("RS256").to_jwk(RSA_KEY, as_dict=True)
        w.provider.keys = [{**private, "kid": "k1"}]
        await refused(w, "unverified")


@sync
async def test_a_short_key_is_not_used(tmp_path):
    async with world(tmp_path) as w:
        weak = rsa.generate_private_key(65537, 1024)
        w.provider.keys, w.provider.forge = [public_jwk(weak, "k1")], lambda c: signed_by_hand(c, weak)
        await refused(w, "unverified")


# -- the provider's keys change ------------------------------------------------------------------

@sync
async def test_a_new_key_is_found_when_a_token_names_it(tmp_path):
    async with world(tmp_path) as w:
        await w.go({})
        w.provider.keys, w.provider.signer = [public_jwk(OTHER_KEY, "k2")], OTHER_KEY
        w.provider.header = {"kid": "k2"}
        await w.go({})
        w.provider.signer, w.provider.header = RSA_KEY, {"kid": "k1"}
        await refused(w, "unverified")          # the old key is gone with the refresh


@sync
async def test_a_new_key_is_found_when_the_provider_names_none(tmp_path):
    async with world(tmp_path) as w:
        w.provider.keys, w.provider.header = [public_jwk(RSA_KEY, None)], {}
        await w.go({})
        w.provider.keys, w.provider.signer = [public_jwk(OTHER_KEY, None)], OTHER_KEY
        await w.go({})
        w.clock.now += oidc.KEY_REFRESH_SECONDS
        w.provider.keys = [public_jwk(RSA_KEY, None), public_jwk(OTHER_KEY, None)]
        w.clock.now += oidc.KEEP_SECONDS
        await refused(w, "unverified")          # with two keys, the token must say which


@sync
async def test_a_withdrawn_key_is_good_for_an_hour_at_most(tmp_path):
    async with world(tmp_path) as w:
        await w.go({})
        w.provider.keys = [public_jwk(OTHER_KEY, "k2")]
        w.clock.now += oidc.KEEP_SECONDS - 1
        await w.go({})
        w.clock.now += 1
        await refused(w, "unverified")


@sync
async def test_made_up_key_ids_do_not_make_us_hammer_the_provider(tmp_path):
    async with world(tmp_path) as w:
        await w.go({})
        p, nonce = w.signin.provider, "n"
        tokens = [jwt.encode({"iss": w.provider.issuer}, OTHER_KEY, "RS256", headers={"kid": f"made-up-{i}"}) for i in range(50)]
        results = await asyncio.gather(*(p.verify(t, nonce) for t in tokens), return_exceptions=True)
        assert all(isinstance(r, SignInError) and r.reason == "unverified" for r in results)
        assert w.provider.count("/keys") == 2
        w.clock.now += oidc.KEY_REFRESH_SECONDS
        await asyncio.gather(*(p.verify(t, nonce) for t in tokens), return_exceptions=True)
        assert w.provider.count("/keys") == 3
        await w.go({})                          # and the real key still works throughout


@sync
async def test_the_keys_that_are_kept_survive_a_failed_refresh(tmp_path):
    async with world(tmp_path) as w:
        await w.go({})

        async def broken(request):
            return web.Response(status=500)
        w.provider.replies["/keys"] = broken
        w.provider.header = {"kid": "new"}
        await refused(w, "unavailable")
        w.provider.header = {"kid": "k1"}
        await w.go({})


# -- the answer in the browser -------------------------------------------------------------------

@sync
async def test_an_answer_works_once_and_only_in_the_browser_that_asked(tmp_path):
    async with world(tmp_path) as w:
        mine, theirs = {}, {}
        start = await w.signin.begin("/", mine)
        accept(mine, start.cookies)
        accept(theirs, (await w.signin.begin("/", theirs)).cookies)
        query = w.provider.authorize(start.location)
        for browser in (theirs, {}, {next(iter(mine)): next(iter(theirs.values()))}):       # the last: their cookie under my name
            with pytest.raises(SignInError) as e:
                await w.signin.finish(query, browser)
            assert e.value.reason == "stale" and w.provider.count("/token") == 0
        kept = dict(mine)
        await w.signin.finish(query, mine)
        with pytest.raises(SignInError) as e:
            await w.signin.finish(query, kept)
        assert e.value.reason == "stale" and w.provider.count("/token") == 1


@sync
async def test_two_answers_at_the_same_moment_count_once(tmp_path):
    async with world(tmp_path) as w:
        start, browser = await w.signin.begin(), {}
        accept(browser, start.cookies)
        query = w.provider.authorize(start.location)
        results = await asyncio.gather(*(w.signin.finish(query, dict(browser)) for _ in range(5)), return_exceptions=True)
        assert sorted(type(r).__name__ for r in results) == ["SignInError"] * 4 + ["SignedIn"]


@sync
async def test_a_code_from_another_sign_in_is_refused(tmp_path):
    """A stolen code put into the attacker's own attempt: PKCE stops it at the provider."""
    async with world(tmp_path) as w:
        victim = await w.signin.begin()
        code = dict(parse_qsl(w.provider.authorize(victim.location)))["code"]
        await refused(w, "refused", code=code)
        used = w.provider.count("/token")
        await refused(w, "refused", code=code)      # and a code used up is refused as well
        assert w.provider.count("/token") == used + 1


@sync
async def test_an_attempt_ends_after_ten_minutes_and_with_the_process(tmp_path):
    async with world(tmp_path) as w:
        for wait, good in ((ATTEMPT_SECONDS - 1, True), (ATTEMPT_SECONDS, False), (-1, False)):
            browser, start = {}, await w.signin.begin()
            accept(browser, start.cookies)
            query = w.provider.authorize(start.location)
            w.clock.now += wait
            if good:
                await w.signin.finish(query, browser)
            else:
                with pytest.raises(SignInError, match="too long"):
                    await w.signin.finish(query, browser)
        start = await w.signin.begin()
        browser = {}
        accept(browser, start.cookies)
        again = SignIn(w.signin.config, w.store, w.clock)
        with pytest.raises(SignInError) as e:
            await again.finish(w.provider.authorize(start.location), browser)
        assert e.value.reason == "stale"


@sync
async def test_used_attempts_are_forgotten_in_time(tmp_path):
    async with world(tmp_path) as w:
        await w.go({})
        await w.go({})
        assert len(w.signin._used) == 2
        w.clock.now += ATTEMPT_SECONDS
        await w.go({})
        assert len(w.signin._used) == 1


@sync
async def test_two_tabs_can_sign_in_at_once_and_cookies_do_not_pile_up(tmp_path):
    async with world(tmp_path) as w:
        browser = {}
        first = await w.signin.begin("/a", browser)
        accept(browser, first.cookies)
        second = await w.signin.begin("/b", browser)
        accept(browser, second.cookies)
        for start, place in ((first, "/a"), (second, "/b")):
            done = await w.signin.finish(w.provider.authorize(start.location), browser)
            accept(browser, done.cookies)
            assert done.location == place
        for _ in range(50):
            accept(browser, (await w.signin.begin("/", browser)).cookies)
        assert len(browser) <= 9 and SESSION_COOKIE in browser


@sync
async def test_the_answer_names_its_issuer(tmp_path):
    async with world(tmp_path) as w:
        await w.go({}, iss=w.provider.issuer)
        for iss in ("https://evil.example", w.provider.issuer + "/", ""):
            before = w.provider.count("/token")
            await refused(w, "unverified", iss=iss)
            assert w.provider.count("/token") == before, "the code is not sent anywhere"
        await refused(w, "unverified", iss="https://evil.example", code=None, error="access_denied")
    async with world(tmp_path) as w:
        w.provider.metadata = {"authorization_response_iss_parameter_supported": True}
        await refused(w, "unverified")
        await w.go({}, iss=w.provider.issuer)


@sync
async def test_the_provider_says_no(tmp_path):
    async with world(tmp_path) as w:
        e = await refused(w, "refused", code=None, error="access_denied", error_description="<script>canary</script>")
        assert "canary" not in str(e) + e.detail and "access_denied" in e.detail
        assert "canary" not in (await refused(w, "refused", code=None, error="canary")).detail
        await refused(w, "unavailable", code=None, error="temporarily_unavailable")
        await refused(w, "refused", code=None)
        await refused(w, "refused", code="")
        assert w.provider.count("/token") == 0


@pytest.mark.parametrize("query", ["", "state=", "code=x", "state=a&state=b", "%", "state=%ff&code=x", "&" * 100, "a=1&" * 60,
                                   "state=x&code=" + "y" * 20_000, "state=\ud800", "state=%00"])
@sync
async def test_nonsense_on_the_callback(tmp_path, query):
    async with world(tmp_path) as w:
        for browser in ({}, {ATTEMPT_COOKIE + "x": "y"}, {ATTEMPT_COOKIE + hashlib.sha256(b"").hexdigest()[:16]: "\ud800é"}):
            with pytest.raises(SignInError) as e:
                await w.signin.finish(query, browser)
            assert e.value.reason == "stale"


@sync
async def test_a_parameter_given_twice_is_refused(tmp_path):
    async with world(tmp_path) as w:
        start, browser = await w.signin.begin(), {}
        accept(browser, start.cookies)
        query = w.provider.authorize(start.location)
        with pytest.raises(SignInError, match="Start again"):
            await w.signin.finish(query + "&code=other", browser)
        assert (await w.signin.finish(query, browser)).user, "and the attempt is not lost by it"


# -- where to return -----------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "https://evil.example", "//evil.example", "///evil.example", "/\\evil.example", "\\\\evil.example", "/\t/evil.example",
    "/\n/evil.example", "\t//evil.example", " //evil.example", "/ /x", "/a//b", "/.//evil.example", "/a/..//evil.example", "/../x",
    "/%2fevil.example", "/%2F%2Fevil.example", "/%5cevil.example", "/%09/evil.example", "/%252fevil.example", "/%25252fevil.example",
    "/%2525252525252fevil.example", "/%2e%2e//evil.example", "/x\r\nSet-Cookie: a=b", "/%0d%0aSet-Cookie:a=b", "/%00", "/\x7f",
    "/\u2028", "/é", "/\ud800", "javascript:alert(1)", "evil.example", "", "?x", "#x", "/?x=\\", "/" + "a" * 2000, None, 7, ["/x"],
    "/%e2%80%ae"])
def test_an_address_elsewhere_is_not_returned_to(path):
    assert local_path(path) == "/"


@pytest.mark.parametrize("path", ["/", "/#/thread/th_1", "/a/b?c=d&next=https%3A%2F%2Fx.example//y", "/100%25", "/caf%C3%A9", "/a%20b",
                                  "/x?y=%0a", "/.hidden/..x"])
def test_an_address_of_this_app_is_returned_to(path):
    assert local_path(path) == path


@sync
async def test_the_return_address_is_checked_on_the_way(tmp_path):
    async with world(tmp_path) as w:
        assert (await w.go({}, "//evil.example")).location == "/"


# -- who is an administrator ---------------------------------------------------------------------

@pytest.mark.parametrize("claims,expected", [
    ({"groups": ["a", "admins"]}, "listed"), ({"groups": "admins"}, "listed"), ({"groups": ["a"]}, "not_listed"), ({"groups": []}, "not_listed"),
    ({"groups": "a admins"}, "not_listed"), ({"groups": "admins,a"}, "not_listed"), ({"groups": "Admins"}, "not_listed"),
    ({"groups": ["admins "]}, "not_listed"), ({"groups": ""}, "not_listed"), ({}, "missing"), ({"groups": None}, "missing"),
    ({"groups": {"admins": True}}, "malformed"), ({"groups": True}, "malformed"), ({"groups": 1}, "malformed"),
    ({"groups": [["admins"]]}, "malformed"), ({"groups": ["admins", None]}, "malformed"),
    ({"_claim_names": {"groups": "src1"}, "_claim_sources": {"src1": {"endpoint": "https://graph.example"}}}, "overage"),
    ({"groups": ["admins"], "_claim_names": {"groups": "src1"}}, "overage"), ({"hasgroups": True}, "overage"),
    ({"_claim_names": {"other": "src1"}}, "missing"), ({"_claim_names": "groups"}, "missing")])
def test_what_the_groups_claim_says(claims, expected):
    assert groups_say(claims, "groups", "admins") == expected and expected in GROUPS
    assert groups_say(claims, "groups", "") == "not_configured"


@sync
async def test_the_role_follows_the_group_at_every_sign_in(tmp_path):
    async with world(tmp_path, groups_claim="https://example.com/roles") as w:
        claim, laptop, phone = "https://example.com/roles", {}, {}
        w.provider.claims = {claim: ["wardroom-admins"]}
        assert (await w.go(laptop)).user.role == "admin"
        for claims in ({claim: ["other"]}, {claim: None}, {"_claim_names": {claim: "src1"}}, {"groups": ["wardroom-admins"]}):
            w.provider.claims = {claim: "wardroom-admins"}
            await w.go(phone)
            assert w.signin.current(laptop).role == "admin"
            w.provider.claims = claims
            assert (await w.go(phone)).user.role == "member"
            assert w.signin.current(laptop).role == "member", "at once, for the sessions there already are"


@sync
async def test_nobody_is_an_administrator_when_no_group_is_named(tmp_path):
    async with world(tmp_path, admin_group="") as w:
        w.provider.claims = {"groups": [""]}
        done = await w.go({})
        assert (done.user.role, done.groups) == ("member", "not_configured")


# -- users ---------------------------------------------------------------------------------------

@sync
async def test_a_user_is_the_subject_and_never_the_email(tmp_path):
    async with world(tmp_path) as w:
        alice, bob = {}, {}
        first = (await w.go(alice)).user
        w.provider.person = {"sub": "bob-1", "email": "alice@example.com", "email_verified": True, "name": "Bob"}
        second = (await w.go(bob)).user
        assert first.id != second.id and first.email == second.email
        assert w.signin.current(alice).name == "Alice" and w.signin.current(bob).name == "Bob"
        w.provider.person = {"sub": "alice-1", "email": "new@example.com", "email_verified": "true", "name": "Al\u202eice\0" + "x" * 500}
        third = (await w.go({})).user
        assert third.id == first.id and third.email == "new@example.com" and third.email_verified is False
        assert third.name == "Alice" + "x" * 195
        w.provider.person = {"sub": "alice-1", "email": ["x"], "name": {"a": "b"}}
        fourth = (await w.go({})).user
        assert (fourth.id, fourth.email, fourth.name, fourth.email_verified) == (first.id, "", "", False)
        assert w.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2


@sync
async def test_a_disabled_user_can_neither_stay_nor_come_back(tmp_path):
    async with world(tmp_path) as w:
        browser = {}
        user = (await w.go(browser)).user
        w.store.set_status(user.id, "disabled")
        assert w.signin.current(browser) is None
        w.provider.person["name"] = "Changed"
        e = await refused(w, "disabled")
        assert e.status == 403 and w.store.user(user.id).name == "Alice"
        w.store.set_status(user.id, "active")
        assert w.signin.current(browser) is None, "the old session does not come back"
        await w.go(browser)
        assert w.signin.current(browser)


# -- cookies and sessions ------------------------------------------------------------------------

@sync
async def test_the_cookies(tmp_path):
    async with world(tmp_path) as w:
        browser, start = {}, await w.signin.begin("/" + '"' * 1023)
        assert start.cookies[0].name.startswith("__Host-wardroom-") and start.cookies[0].max_age == 600
        assert len(start.cookies[0].name + start.cookies[0].value) < 4096
        accept(browser, start.cookies)
        done = await w.signin.finish(w.provider.authorize(start.location), browser)
        out = await w.signin.sign_out({})
        assert done.cookies[-1].name == "__Host-wardroom" and out.cookies[0].name == "__Host-wardroom"
        assert [c.max_age for c in done.cookies] == [0, 24 * 3600] and out.cookies[0].max_age == 0
        for cookie in (*start.cookies, *done.cookies, *out.cookies):
            response = Response()
            response.set_cookie(**cookie.options())
            parts = [p.strip().lower() for p in response.headers["set-cookie"].split(";")[1:]]
            assert {"secure", "httponly", "samesite=lax", "path=/"} <= set(parts) and not any(p.startswith("domain") for p in parts)


@sync
async def test_each_sign_in_has_a_new_session_and_ends_the_one_before_it(tmp_path):
    async with world(tmp_path) as w:
        browser, planted = {}, "A" * 43
        browser[SESSION_COOKIE] = planted
        await w.go(browser)
        first = dict(browser)
        assert first[SESSION_COOKIE] != planted and w.signin.current({SESSION_COOKIE: planted}) is None
        await w.go(browser)
        assert browser != first and w.signin.current(first) is None and w.signin.current(browser)


@sync
async def test_a_failed_sign_in_leaves_the_session_alone(tmp_path):
    async with world(tmp_path) as w:
        browser = {}
        await w.go(browser)
        w.provider.forge = FORGERIES["wrong key"]
        await refused(w, "unverified", browser)
        assert w.signin.current(browser)


@sync
async def test_signing_out(tmp_path):
    async with world(tmp_path, after_sign_out="https://wardroom.example/bye") as w:
        browser = {}
        await w.go(browser)
        kept = dict(browser)
        out = await w.signin.sign_out(browser)
        accept(browser, out.cookies)
        assert browser == {} and w.signin.current(kept) is None
        assert out.location.startswith(w.provider.issuer + "/logout?")
        assert dict(parse_qsl(urlsplit(out.location).query)) == {"client_id": CLIENT, "post_logout_redirect_uri": "https://wardroom.example/bye"}
    for end in (None, "javascript:alert(1)", "http://evil.example/out"):
        async with world(tmp_path) as w:
            w.provider.metadata = {"end_session_endpoint": end}
            assert (await w.signin.sign_out({})).location == "/"


# -- the provider is down, or answers nonsense ---------------------------------------------------

@sync
async def test_the_provider_is_down(tmp_path):
    async with world(tmp_path) as w:
        browser, start = {}, await w.signin.begin()
        await w.go(browser)
        query = w.provider.authorize(start.location)
        late = {}
        accept(late, start.cookies)
        await w.provider.stop()
        with pytest.raises(SignInError) as e:
            await w.signin.finish(query, late)
        assert (e.value.reason, e.value.status) == ("unavailable", 503) and "already signed in" in str(e.value)
        w.clock.now += oidc.KEEP_SECONDS
        with pytest.raises(SignInError) as e:
            await w.signin.begin()
        assert e.value.reason == "unavailable"
        assert w.signin.current(browser)
        assert (await w.signin.sign_out(browser)).location == "/" and w.signin.current(browser) is None


@sync
async def test_a_provider_in_trouble_is_not_asked_again_at_once(tmp_path):
    async with world(tmp_path) as w:
        path = "/.well-known/openid-configuration"

        async def broken(request):
            return web.Response(status=503)
        w.provider.replies[path] = broken
        results = await asyncio.gather(*(w.signin.begin() for _ in range(20)), return_exceptions=True)
        assert {r.reason for r in results} == {"unavailable"} and w.provider.count(path) == 1
        del w.provider.replies[path]
        w.clock.now += oidc.RETRY_SECONDS
        assert await w.signin.begin()


async def slow(request):
    await asyncio.sleep(30)


async def trickle(request):
    response = web.StreamResponse()
    await response.prepare(request)
    try:
        while True:
            await response.write(b" ")
            await asyncio.sleep(0.05)
    except (ConnectionError, asyncio.CancelledError):
        return response


async def endless(request):
    response = web.StreamResponse()
    await response.prepare(request)
    try:
        while True:
            await response.write(b"[" * 65536)
    except (ConnectionError, asyncio.CancelledError):
        return response


async def bomb(request):
    return web.Response(body=gzip.compress(b" " * 20_000_000), headers={"Content-Encoding": "gzip"})


def says(body, status=200, **headers):
    async def reply(request):
        return web.Response(body=body, status=status, headers=headers)
    return reply


BAD_ANSWERS = {"slow": slow, "trickle": trickle, "endless": endless, "bomb": bomb, "empty": says(b""), "html": says(b"<html>"),
               "list": says(b"[]"), "null": says(b"null"), "text": says(b'"x"'), "nested": says(b"[" * 200_000), "not utf-8": says(b"\xff\xfe\xfd"),
               "empty object": says(b"{}"), "huge number": says(b'{"keys":' + b"9" * 10_000 + b"}"),
               "keys is an object": says(b'{"keys":{"a":1},"id_token":{"a":1}}'), "keys of nothing": says(b'{"keys":[1,null,"x"],"id_token":""}'),
               "redirect": says(b"", 302, Location="http://127.0.0.1:1/elsewhere")}


@pytest.mark.parametrize("path", ["/.well-known/openid-configuration", "/keys", "/token"])
@pytest.mark.parametrize("name", BAD_ANSWERS)
@sync
async def test_a_bad_answer_is_a_clear_error_and_does_not_take_long(tmp_path, name, path):
    async with world(tmp_path, timeout=0.5) as w:
        w.provider.replies[path] = BAD_ANSWERS[name]
        began = time.monotonic()
        with pytest.raises(SignInError) as e:
            await w.go({})
        assert e.value.reason in ("unavailable", "bad_provider") and time.monotonic() - began < 5


@pytest.mark.parametrize("extra,good", [(0, True), (1, False)])
@sync
async def test_an_answer_has_a_largest_size(tmp_path, extra, good):
    async with world(tmp_path) as w:
        keys = json.dumps({"keys": w.provider.keys}).encode()
        w.provider.replies["/keys"] = says(keys + b" " * (oidc.MAX_BYTES + extra - len(keys)))
        if good:
            await w.go({})
        else:
            assert "larger" in (await refused(w, "bad_provider")).detail


@sync
async def test_a_redirect_is_not_followed(tmp_path):
    async with world(tmp_path) as w:
        async def elsewhere(request):
            return web.Response(status=307, headers={"Location": "/caught"})
        w.provider.replies["/token"] = elsewhere
        await refused(w, "bad_provider")
        assert w.provider.count("/caught") == 0


@pytest.mark.parametrize("change", [
    {"issuer": "https://evil.example"}, {"issuer": None}, {"token_endpoint": None}, {"token_endpoint": "http://evil.example/token"},
    {"token_endpoint": "http://localhost.evil.example/"}, {"jwks_uri": "file:///etc/passwd"}, {"jwks_uri": ["x"]},
    {"authorization_endpoint": "javascript:alert(1)"}, {"authorization_endpoint": "https://a.example\\@evil.example/"},
    {"authorization_endpoint": "https://a@evil.example/"}, {"code_challenge_methods_supported": ["plain"]},
    {"code_challenge_methods_supported": "S256"}])
@sync
async def test_a_discovery_document_that_cannot_be_used(tmp_path, change):
    async with world(tmp_path) as w:
        w.provider.metadata = change
        await refused(w, "bad_provider")


# -- settings ------------------------------------------------------------------------------------

def test_addresses():
    assert oidc.usable_url("https://a.example/x?y=z", False) and oidc.usable_url("http://[::1]:80/x", True)
    assert oidc.usable_url("http://localhost:1/", True) and not oidc.usable_url("http://localhost:1/", False)
    for bad in ("http://a.example", "https://", "https:///x", "https://a.example:port/", "https://a.example/\n", "https://a.example#x",
                "http://127.0.0.1.evil.example/", "http://127.1.evil/", "http://[::1", "ftp://localhost/", "", None, 5):
        assert not oidc.usable_url(bad, True), bad


@pytest.mark.parametrize("change", [
    {"issuer": "http://login.example"}, {"issuer": "https://login.example?x=1"}, {"issuer": ""}, {"redirect_uri": "http://w.example/cb"},
    {"redirect_uri": ""}, {"after_sign_out": "/bye"}, {"client_id": ""}, {"groups_claim": ""}, {"scopes": ("email",)}, {"scopes": "openid"},
    {"client_secret_file": Path("/nowhere/at/all")}])
def test_settings_that_cannot_work_are_refused_at_the_start(change):
    good = {"issuer": "https://login.example/", "client_id": "c", "redirect_uri": CALLBACK}
    assert OidcConfig(**good)
    with pytest.raises(ConfigError):
        OidcConfig(**{**good, **change})


def test_an_empty_secret_file_does_not_make_a_public_client(tmp_path):
    (tmp_path / "s").write_text("\n")
    with pytest.raises(ConfigError, match="empty"):
        OidcConfig("https://login.example", "c", CALLBACK, tmp_path / "s")


# -- nothing secret is written down --------------------------------------------------------------

@sync
async def test_no_secret_in_logs_errors_or_repr(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    async with world(tmp_path) as w:
        browser, said, private = {}, [], [SECRET, "canary"]

        async def attempt(**changes):
            start = await w.signin.begin("/", browser)
            private.extend(v for k, v in parse_qsl(urlsplit(start.location).query) if k in ("state", "nonce", "code_challenge"))
            private.extend(c.value for c in start.cookies if c.value)
            accept(browser, start.cookies)
            query = w.provider.authorize(start.location, **changes)
            private.extend(v for k, v in parse_qsl(query) if k == "code")
            said.append(repr(start))
            try:
                done = await w.signin.finish(query, browser)
                private.extend(c.value for c in done.cookies if c.value)
                accept(browser, done.cookies)
                said.append(repr(done) + repr(w.signin.current(browser)))
            except SignInError as e:
                logging.getLogger("wardroom").exception("a caller that logs the whole error")
                said.append(repr(e) + str(e) + e.detail + repr(e.cookies) + repr(vars(e)))
        await attempt()
        for forge in FORGERIES.values():
            w.provider.forge = forge
            await attempt()
        w.provider.forge = None
        await attempt(iss="https://canary.example")
        await attempt(code=None, error="canary", error_description="canary")
        await attempt(code="canary-code")
        w.provider.secret = "x"
        await attempt()
        w.provider.replies["/token"] = says(b"canary", 200)
        await attempt()
        await w.provider.stop()
        await attempt()
        said.append(repr(w.signin.config) + repr(vars(w.signin.provider)) + repr(await w.signin.sign_out(browser)))
        private.extend(w.provider.tokens)
        text = caplog.text + "\n".join(said)
        assert len(private) > 80 and "sign-in refused" in caplog.text
        assert [p for p in private if len(p) > 5 and p in text] == []
        dump = "\n".join(w.conn.iterdump())
        assert [p for p in private if len(p) > 5 and p in dump] == [], "nor in the database"


def test_a_cookie_does_not_show_its_value():
    assert "hidden" not in repr(Cookie("a", "hidden", 1))
