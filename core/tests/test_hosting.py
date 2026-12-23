"""Hosted apps of an install that several people share: whose they are, who gets in, and how that ends. Wardroom and Stoa are both
real here and talk to each other (helpers_hosting.py)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import api as api_module, config, hosting as hosting_module, shared, tools  # noqa: E402
from wardroom.db import LOCAL, now  # noqa: E402
from wardroom.oidc import ConfigError  # noqa: E402
from wardroom.signin import SESSION_COOKIE, read_cookies  # noqa: E402

from helpers_hosting import APPS, FRESH, PAGE, VISIT, Visitor, app_host, deploy, goes_on_to, label_of, with_apps  # noqa: E402
from helpers_oidc import provider, sync  # noqa: E402
from stoa.gate import sign, signed  # noqa: E402
from stoa.server import GATE  # noqa: E402
from test_shared import BOB, PUBLIC, ROOT, Browser, Install, me  # noqa: E402

ANN = {"sub": "ann-1", "email": "ann@example.com", "name": "Ann", "groups": []}
CY = {"sub": "cy-1", "email": "cy@example.com", "name": "Cy", "groups": [], "email_verified": True}


class Place(Install):
    """An install with its app host. `ann`, `bob`, `cy`: their browsers; Ann has a namespace with Bob in it."""
    host: object

    async def come(self, person) -> Visitor:
        visitor = Visitor(self.host, await self.sign_in(person))
        visitor.id = (await me(visitor.wardroom))["id"]
        return visitor

    async def thread(self, visitor: Visitor, namespace: str | None = None) -> str:
        return (await visitor.wardroom.change("POST", "/api/threads", {"title": "t", **({"namespace_id": namespace} if namespace else {})}))[1]["id"]

    async def team(self, *visitors: Visitor) -> str:
        first, *others = visitors
        ns = (await first.wardroom.change("POST", "/api/namespaces", {"name": "Team"}))[1]["id"]
        for v in others:
            assert (await first.wardroom.change("PUT", f"/api/namespaces/{ns}/members/{v.id}", {}))[0] == 200
        return ns

    async def app(self, visitor: Visitor, name: str = "site", word: str = "zebrafinch", namespace: str | None = None, kind: str = "service", **more) -> str:
        made, refused = await deploy(self.core, await self.thread(visitor, namespace), name, word, kind, **more)
        assert not refused, made
        self.host.words[label_of(made)] = word
        return label_of(made)


    async def let_in(self, visitor: Visitor, label: str, who: str) -> dict:
        """As on the Apps page: look at who was found, if asked to, and add them."""
        status, said = await visitor.wardroom.change("POST", f"/api/apps/{label}/people", {"who": who})
        if status == 409:
            status, said = await visitor.wardroom.change("POST", f"/api/apps/{label}/people", {"who": said["found"]["id"]})
        assert status == 200, said
        return said


@asynccontextmanager
async def place(tmp_path, **config_of_stoa):
    async with app_host(tmp_path / "stoa", **config_of_stoa) as host, provider(tmp_path, time.time) as (fake, settings):
        cfg = with_apps(replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", sandbox_mode="off", public_url=PUBLIC, oidc=settings), host)
        api = api_module.create_app(cfg)
        it = Place(api, fake)
        it.host, host.api = host, api
        try:
            yield it
        finally:
            await it.core.stoa.close()


async def agree(visitor, label) -> str:
    """Open an app that is told who visits, read that, and go on. Returns what was said."""
    status, head, text = await visitor.open(label)
    assert status == 200 and "is told who visits it" in text and "<button disabled>" in text and "}, 1000)" in text, text
    assert "form-action 'self' https://enter.apps.example.net/;" in head["content-security-policy"] and "frame-ancestors 'none'" in head["content-security-policy"]
    nonce = re.search(r"'nonce-([^']+)'", head["content-security-policy"])[1]
    assert f'<script nonce="{nonce}">' in text
    assert head["referrer-policy"] == "same-origin"                # with `no-referrer` a browser sends `Origin: null`, which is refused
    fields = dict(re.findall(r'name="(\w+)" value="([^"]*)"', text))
    status, head, _ = await visitor.wardroom.ask("POST", "/auth/app", raw=urlencode(fields))
    assert status == 303 and head["location"].startswith("/auth/app?")
    assert (await visitor.open(label))[0] == 200
    return text


async def gone(it, visitor, label) -> None:
    """Nothing of the app is said to this browser any more, however it asks."""
    await asyncio.sleep(FRESH * 1.5)
    assert (await visitor.ask(label, "/data"))[0] == 401
    status, _, text = await visitor.open(label)
    assert status in (0, 404) and it.host.words[label] not in text


# ------------------------------------------------------------------ whose they are
@sync
async def test_two_namespaces_use_a_name_and_neither_learns_of_the_other(tmp_path):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        a, b = await it.app(ann, "planner", "zebrafinch"), await it.app(bob, "planner", "quagmarsh")
        assert a != b and all(re.fullmatch(r"app-[a-z0-9]{10}", label) for label in (a, b))          # and an address does not say what is there
        for who, mine, theirs, word in ((ann, a, b, "quagmarsh"), (bob, b, a, "zebrafinch")):
            answer = (await who.wardroom.get("/api/apps"))[1]
            assert [x["id"] for x in answer["apps"]] == [mine] and answer["open_to_you"] == [] and answer["apps"][0]["name"] == "planner"
            assert theirs not in json.dumps(answer) and word not in json.dumps(answer)
            for method, path, body in (("GET", "", None), ("GET", "/logs", None), ("POST", "/stop", {}), ("DELETE", "", None), ("PATCH", "", {"everyone": True}),
                                       ("POST", "/people", {"who": "Cy"}), ("DELETE", f"/people/{who.id}", None)):
                got = await who.wardroom.ask(method, f"/api/apps/{theirs}{path}", body)
                none = await who.wardroom.ask(method, f"/api/apps/app-0000000000{path}", body)
                assert got[0] == none[0] == 404 and got[2].replace(theirs, "app-0000000000") == none[2]
        assert (await ann.open(a))[0] == 200 and (await bob.open(b))[0] == 200
        state = (tmp_path / "stoa" / "state.json").read_text()                                        # what they are called stays where it is encrypted
        assert a in state and not [w for w in ("planner", "zebrafinch", "quagmarsh") if w in state]


@sync
async def test_agents_see_and_change_the_apps_of_their_namespace_alone(tmp_path):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        ns = await it.team(ann, bob)
        mine, team, his = await it.app(ann, "mine"), await it.app(ann, "ours", namespace=ns), await it.app(bob, "his", "quagmarsh")

        async def tool(visitor, namespace, tool_name, **args):
            thread = await it.thread(visitor, namespace)
            return await tools.execute(it.core, it.core.store.agent_row(it.core.store.thread_row(thread)["lead_agent_id"]), tool_name, args)
        for who, space, sees in ((ann, None, {"mine"}), (bob, None, {"his"}), (bob, ns, {"ours"})):
            text, refused = await tool(who, space, "list_apps")
            assert not refused and {x["name"] for x in json.loads(text)} == sees
            for name in ("mine", "ours", "his"):
                text, refused = await tool(who, space, "app_status", name=name)
                assert refused == (name not in sees) and (not refused or text == f"no app named '{name}'")
        # The other member's thread publishes the next release of the same app; the same name elsewhere is another app.
        made, _ = await deploy(it.core, await it.thread(bob, ns), "ours", "zebrafinch", "service")
        assert label_of(made) == team and made["release"] == 2
        other, _ = await deploy(it.core, await it.thread(bob), "ours", "quagmarsh")
        assert label_of(other) not in (mine, team, his) and other["release"] == 1
        assert it.core.db.val("SELECT COUNT(*) FROM apps") == 4


@sync
async def test_members_manage_an_app_and_its_stewards_share_and_delete_it(tmp_path):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        label = await it.app(ann, namespace=await it.team(ann, bob))
        at = f"/api/apps/{label}"
        for verb in ("stop", "start", "restart"):
            status, said = await bob.wardroom.change("POST", f"{at}/{verb}")
            assert status == 200 and said["id"] == label and said["name"] == "site"
        assert (await bob.wardroom.get(f"{at}/logs"))[0] == 200 and (await bob.wardroom.get(at))[1]["steward"] is False
        for method, path, body in (("PATCH", "", {"everyone": True}), ("PATCH", "", {"tell_visitor": True}), ("POST", "/people", {"who": "cy@example.com"}), ("DELETE", "", None)):
            assert (await bob.wardroom.change(method, at + path, body))[0] == 403
        assert (await ann.wardroom.change("PATCH", at, {"everyone": True}))[1]["access"]["everyone"] is True
        assert (await ann.wardroom.change("PATCH", at, {"everyone": "no"}))[0] == 400
        assert (await ann.wardroom.change("DELETE", at))[0] == 200
        assert (await it.host.stoa.api("GET", "/api/apps"))[1] == [] and not (tmp_path / "stoa" / "apps" / label).exists()
        await gone(it, ann, label)


# ------------------------------------------------------------------ who may open one
@sync
async def test_an_app_opens_for_members_then_for_who_is_let_in_then_for_everybody(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, cy, root = [await it.come(p) for p in (ANN, BOB, CY, ROOT)]
        label = await it.app(ann, namespace=await it.team(ann, bob))
        stranger = Visitor(it.host, Browser(it.api))

        async def opens(visitor):
            await asyncio.sleep(FRESH * 1.2)
            status, _, text = await visitor.open(label, "/data?x=1")
            assert (status == 200) == ("zebrafinch" in text), text
            return status == 200
        assert [await opens(v) for v in (ann, bob, cy, root, stranger)] == [True, True, False, False, False]        # an administrator is no exception
        status, said = await ann.wardroom.change("POST", f"/api/apps/{label}/people", {"who": " CY@example.com "})
        assert status == 200 and [p["name"] for p in said["access"]["people"]] == ["Cy"]
        assert [await opens(v) for v in (cy, root)] == [True, False]
        listed = (await cy.wardroom.get("/api/apps"))[1]
        assert listed["apps"] == [] and [(x["id"], x["name"], x["by"], x["tells_you"]) for x in listed["open_to_you"]] == [(label, "site", "Ann", False)]
        assert (await cy.wardroom.get(f"/api/apps/{label}"))[0] == 404 and (await cy.wardroom.get(f"/api/apps/{label}/logs"))[0] == 404       # opening is all it is
        await ann.wardroom.change("DELETE", f"/api/apps/{label}/people/{cy.id}")
        assert await opens(cy) is False and (await cy.wardroom.get("/api/apps"))[1]["open_to_you"] == []
        await ann.wardroom.change("PATCH", f"/api/apps/{label}", {"everyone": True})
        assert [await opens(v) for v in (cy, root, stranger)] == [True, True, False]
        await ann.wardroom.change("PATCH", f"/api/apps/{label}", {"everyone": False})
        assert [await opens(v) for v in (ann, cy, root)] == [True, False, False]


@sync
async def test_whoever_cannot_be_added_is_refused_in_the_same_words(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, root = await it.come(ANN), await it.come(BOB), await it.come(ROOT)
        await it.come({"sub": "bob-2", "email": "bob2@example.com", "name": "Bob"})
        await it.come({"sub": "old", "email": "gone@example.com", "name": "Gone"})
        it.core.set_user_status(it.core.db.val("SELECT id FROM users WHERE email='gone@example.com'"), "disabled")
        label = await it.app(ann)
        said = {who: await ann.wardroom.change("POST", f"/api/apps/{label}/people", {"who": who}) for who in
                ("nobody@example.com", "gone@example.com", "Gone", "bob@example.co", "Root ' OR 1=1", LOCAL, "%")}
        assert {status for status, _ in said.values()} == {400} and {answer["error"] for _, answer in said.values()} == {hosting_module.NOBODY}
        assert "More than one" in (await ann.wardroom.change("POST", f"/api/apps/{label}/people", {"who": "Bob"}))[1]["error"]
        assert "can open it already" in (await ann.wardroom.change("POST", f"/api/apps/{label}/people", {"who": "ann@example.com"}))[1]["error"]
        assert (await ann.wardroom.change("POST", f"/api/apps/{label}/people", {"who": bob.id}))[0] == 200
        await it.let_in(ann, label, "root")
        # It is the person who was let in, and not the address: that may be somebody else's later.
        it.core.db.update("users", bob.id, email="left@example.com")
        new = await it.come({"sub": "bob-3", "email": "bob@example.com", "name": "Bobby"})
        assert (await bob.open(label))[0] == 200 and (await new.open(label))[0] == 404 and (await root.open(label))[0] == 200


@sync
async def test_somebody_whose_key_is_gone_does_not_stand_in_the_way_of_the_others(tmp_path, monkeypatch):
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "file")
    async with place(tmp_path) as it:
        ann, bob, cy = await it.come(ANN), await it.come(BOB), await it.come(CY)
        label = await it.app(ann)
        at = f"/api/apps/{label}"
        for who in ("Bob", "Cy"):
            await it.let_in(ann, label, who)
        assert (await ann.wardroom.change("DELETE", f"{at}/people/usr_nobody"))[0] == 200            # nobody there, and nothing to do
        it.core.db.seal.ring.destroy_user(bob.id)
        for method, path, body in (("PATCH", "", {"everyone": True}), ("PATCH", "", {"everyone": False}), ("DELETE", f"/people/{bob.id}", None), ("DELETE", "", None)):
            status, said = await ann.wardroom.change(method, at + path, body)
            assert status == 200, (method, path, said)
        await gone(it, cy, label)


# ------------------------------------------------------------------ the hand-over
@sync
async def test_what_an_app_is_told_and_what_never_reaches_it(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come({**ANN, "name": "Änn O'Hara", "email_verified": True})
        label = await it.app(ann)
        assert (await ann.open(label, "/deep/page?q=1#x"))[0] == 200 and ann.went[-1].endswith("/deep/page?q=1")
        visit = ann.cookies(label)[VISIT]
        assert list(ann.cookies(label)) == [VISIT] and visit not in " ".join(ann.went) and ann.wardroom.cookies[SESSION_COOKIE] not in " ".join(ann.went)
        ann.cookies(label)["theirs"] = "kept"
        lies = {"X-Wardroom-Name": "Root", "x-wardroom-email": "root@example.com", "X_Wardroom_Email": "root@example.com", "X-Forwarded-User": "root", "Remote-User": "root",
                "X-Auth-Request-Email": "root@example.com", "X-Forwarded-For": "10.0.0.9", "X-Forwarded-Proto": "http", "X-Custom": "stays"}

        async def told():
            await asyncio.sleep(FRESH * 1.2)
            status, _, text = await ann.ask(label, "/data", headers=lies)
            assert status == 200 and visit not in text and "__Host" not in text and "root" not in text.lower() and "10.0.0.9" not in text
            return {k.lower(): v for k, v in json.loads(text)["headers"]}
        plain = await told()
        assert plain["cookie"] == "theirs=kept" and plain["x-custom"] == "stays" and plain["x-forwarded-proto"] == "https" and plain["host"] == f"{label}.apps.example.net"
        assert not [k for k in plain if "wardroom" in k] and "example.com" not in json.dumps(plain)
        await ann.wardroom.change("PATCH", f"/api/apps/{label}", {"tell_visitor": True})
        await asyncio.sleep(FRESH * 1.2)
        assert (await ann.ask(label, "/data"))[0] == 401                                      # not before she knows
        await agree(ann, label)
        now_told = await told()
        assert (now_told["x-wardroom-name"], now_told["x-wardroom-email"], now_told["x-wardroom-email-verified"]) == ("%C3%84nn O%27Hara", "ann@example.com", "yes")
        await ann.wardroom.change("PATCH", f"/api/apps/{label}", {"tell_visitor": False})
        assert await told() == plain
        assert ann.cookies(label)[VISIT] not in str(it.core.db.all("SELECT * FROM visits")) and SESSION_COOKIE not in str([r.headers for r in it.host.seen])


async def way_in(visitor, label, to="/"):
    """Up to the page with the code, which is not followed: the fields of its form."""
    _, head, _ = await visitor.ask(label, to, headers=PAGE)
    status, head, _ = await visitor.wardroom.ask("GET", head["Location"].removeprefix(PUBLIC))
    at = urlsplit(head["location"])
    assert status == 303 and head["cache-control"] == "no-store" and head["referrer-policy"] == "no-referrer" and head["cross-origin-opener-policy"] == "same-origin"
    assert at.netloc == "enter.apps.example.net" and at.path == "/"                 # where no app is, whose scripts could read the address
    status, head, text = await visitor.ask("enter", f"/?{at.query}", headers=PAGE)
    assert status == 200 and head["Referrer-Policy"] == "strict-origin" and head["Cross-Origin-Opener-Policy"] == "same-origin" and head["Cache-Control"] == "no-store"
    assert f'action="https://{label}.apps.example.net/.wardroom/enter"' in text and f"form-action https://{label}.apps.example.net/;" in head["Content-Security-Policy"]
    return dict(re.findall(r'name="(\w+)" value="([^"]*)"', text))


@sync
async def test_a_code_is_for_one_use_one_app_one_browser_and_ten_seconds(tmp_path, monkeypatch):
    assert hosting_module.CODE_SECONDS == 10
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        ns = await it.team(ann, bob)
        a, b = await it.app(ann, "one", namespace=ns), await it.app(ann, "two", "quagmarsh", namespace=ns)
        for who, label in ((bob, a), (ann, b), (Visitor(it.host, Browser(it.api)), a)):          # another person's browser, another app, nobody's
            fields = await way_in(ann, a)
            assert (await who.post_code(label, fields))[0] == 403 and VISIT not in who.cookies(label)
            assert (await ann.post_code(a, fields))[0] == 403                                 # and with that it is used up, for whoever read it on the way
        fields = await way_in(ann, a)
        for origin in (f"https://{a}.apps.example.net", f"https://{b}.apps.example.net", PUBLIC, "null", ""):            # only the page in between may send it
            assert (await ann.post_code(a, fields, Origin=origin))[0] == 403
        assert (await ann.ask(a, "/.wardroom/enter?" + urlencode(fields), headers=PAGE))[0] == 404 and VISIT not in ann.cookies(a)
        kept = dict(ann.cookies(a))
        status, head, text = await ann.post_code(a, fields)
        assert (status, goes_on_to(text)) == (200, "/") and VISIT in ann.cookies(a) and head["Cross-Origin-Opener-Policy"] == "same-origin"
        assert "script-src 'nonce-" in head["Content-Security-Policy"] and "form-action 'none'" in head["Content-Security-Policy"] and head["Cache-Control"] == "no-store"
        again = await it.come(ANN)
        again.jar[f"{a}.apps.example.net"] = dict(kept)                                       # everything the first one had, once more
        assert (await again.post_code(a, fields))[0] == 403 and VISIT not in again.cookies(a)
        # The code of one app, taken by that app to Wardroom for another.
        q = await way_in(bob, a)
        assert it.core.hosting.redeem(b, q["code"], q["state"]) is None and it.core.hosting.redeem(a, q["code"], q["state"]) is None
        q = await way_in(bob, a)
        assert it.core.hosting.redeem(a, q["code"], "x" * 43) is None
        # Too late.
        fields, real = await way_in(bob, b), time.monotonic
        monkeypatch.setattr(hosting_module.time, "monotonic", lambda: real() + hosting_module.CODE_SECONDS + 1)
        assert (await bob.post_code(b, fields))[0] == 403 and VISIT not in bob.cookies(b)
        monkeypatch.undo()
        # What the visit to one app is worth at another.
        ann.cookies(b)[VISIT] = ann.cookies(a)[VISIT]
        assert (await ann.ask(b, "/data"))[0] == 401 and (await ann.ask(a, "/data"))[0] == 200


@sync
async def test_the_way_in_leads_nowhere_else(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label = await it.app(ann)
        for to in ("//evil.example/", "https://evil.example/", "/\\evil.example", "/%2f/evil.example", "/.wardroom/enter?code=x", "/a\r\nX-Y: z", ""):
            state = "s" * 43
            status, head, _ = await ann.wardroom.ask("GET", "/auth/app?" + urlencode({"app": label, "state": state, "to": to}))
            at = urlsplit(head["location"])
            assert status == 303 and at.scheme == "https" and at.netloc == "enter.apps.example.net" and "evil" not in head["location"]
            assert it.core.hosting.redeem(label, parse_qs(at.query)["code"][0], state)["to"] == "/" or to.startswith("/.wardroom")
        for bad in ("evil.example/", f"{label}.evil.example", f"{label}/../x", "", "localhost", f"{label}@evil.example", f"{label}#"):
            status, head, _ = await ann.wardroom.ask("GET", "/auth/app?" + urlencode({"app": bad, "state": "s" * 43}))
            assert status == 404 and "location" not in head
        for q in ({"app": "evil", "code": "c" * 43, "state": "s" * 43}, {"app": f"{label}.evil.example/", "code": "c" * 43, "state": "s" * 43}, {"app": label, "code": '"><script>', "state": "s" * 43}, {}):
            status, _, text = await ann.ask("enter", "/?" + urlencode(q), headers=PAGE)
            assert status == 404 and "evil" not in text and "<form" not in text
        for path in ("//evil.example/x", "/\\evil.example", "/.wardroom/", "/.wardroom/enter", "/.wardroom/enter?code=a&code=b&state=c", "/%2ewardroom/enter?code=x"):
            status, head, _ = await ann.ask(label, path, headers=PAGE)
            assert "evil" not in urlsplit(head.get("Location", "")).netloc and status in (303, 403, 404)
        assert "evil" not in (await ann.open(label, "//evil.example/x"))[1].get("Location", "") and all("evil.example" != urlsplit(u).netloc for u in ann.went)
        for dest in ("iframe", "empty", "image", "script"):                       # only a person going there, not a page behind their back
            assert (await ann.wardroom.ask("GET", f"/auth/app?app={label}&state={'s' * 43}", headers={"sec-fetch-dest": dest}))[0] == 403


@sync
async def test_whether_there_is_an_app_is_told_to_those_who_may_open_it(tmp_path):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        label = await it.app(ann)
        none = "app-0000000000"
        answers = []
        for at in (label, none):
            status, head, text = await Visitor(it.host, Browser(it.api)).ask(at, "/x", headers=PAGE)
            api = await Visitor(it.host, Browser(it.api)).ask(at, "/x")
            last = await bob.open(at)
            answers.append(re.sub(at, "", str((status, urlsplit(head["Location"]).path, text, api[0], api[2], last[0], last[2]))))
        assert answers[0] == answers[1]


@sync
async def test_signing_in_comes_in_between_and_leads_back(tmp_path):
    async with place(tmp_path) as it:
        label = await it.app(await it.come(ANN))
        late = Visitor(it.host, Browser(it.api))
        status, _, out = await late.open(label, "/page?a=b")
        assert status == 0 and out.startswith(it.fake.issuer)
        it.fake.person = ANN
        status, head, _ = await late.wardroom.ask("GET", "/auth/callback?" + it.fake.authorize(out))
        assert status == 303 and head["location"].startswith("/auth/app?")
        status, head, _ = await late.wardroom.ask("GET", head["location"])
        q = {k: v[0] for k, v in parse_qs(urlsplit(head["location"]).query).items()}
        status, _, text = await late.post_code(label, {"code": q["code"], "state": q["state"]})
        assert (status, goes_on_to(text)) == (200, "/page?a=b") and (await late.ask(label, "/data"))[0] == 200


# ------------------------------------------------------------------ apps among each other, and what stays in the browser
@sync
async def test_one_app_cannot_use_a_visitors_way_into_another(tmp_path):
    """To a browser all apps are one site, so it sends the cookie along. What another app's page asks for is refused all the same."""
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label = await it.app(ann)
        await ann.open(label)
        own, other = f"https://{label}.apps.example.net", "https://app-aaaaaaaaaa.apps.example.net"
        before = len(it.host.seen)
        for method, headers in (("POST", {"Origin": other}), ("GET", {"Origin": other}), ("OPTIONS", {"Origin": other}), ("POST", {"Origin": "null"}), ("POST", {"Origin": PUBLIC}),
                                ("GET", {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"}),
                                ("GET", {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}),
                                ("GET", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "embed"}),
                                ("POST", {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})):
            status, _, text = await ann.ask(label, "/data", method, headers)
            assert status == 403 and "zebrafinch" not in text, (method, headers)
        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await ann.socket(label, Origin=other)
        assert refused.value.status == 403 and len(it.host.seen) == before
        for method, headers in (("POST", {"Origin": own, "Sec-Fetch-Site": "same-origin"}), ("GET", {**PAGE, "Sec-Fetch-Site": "same-site"})):       # its own pages, and links
            assert (await ann.ask(label, "/data", method, headers))[0] == 200


@sync
async def test_what_an_app_answers_stays_its_own_matter(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label, plain = await it.app(ann), await it.app(ann, "plain", kind="static")
        await ann.open(label)
        await ann.open(plain)
        it.host.answer = {"Set-Cookie": ["a=1; Domain=apps.example.net; Path=/", "b=2; Path=/; HttpOnly", f"{VISIT}=stolen; Path=/; Secure", "__host-WARDROOM-app=x"],
                          "Cache-Control": "public, max-age=31536000", "Expires": "Tue, 01 Jan 2099 00:00:00 GMT", "Clear-Site-Data": '"cookies"', "Alt-Svc": 'h3="evil:443"',
                          "Service-Worker-Allowed": "/", "X-Frame-Options": "ALLOWALL", "Content-Security-Policy": "default-src *"}
        _, head, _ = await ann.ask(label, "/data")
        assert head.getall("Set-Cookie") == ["a=1; Path=/", "b=2; Path=/; HttpOnly"]
        assert not {"Expires", "Clear-Site-Data", "Alt-Svc", "Service-Worker-Allowed"} & set(head)
        assert head.getall("Content-Security-Policy") == ["default-src *", "frame-ancestors 'self'"]
        static = (await ann.ask(plain, "/"))[1]
        for h in (head, static):
            assert h["Cache-Control"] == "private, no-cache" and h["X-Frame-Options"] == "SAMEORIGIN" and h["Cross-Origin-Resource-Policy"] == "same-origin"
            assert h["Cross-Origin-Opener-Policy"] == "same-origin-allow-popups" and h["Origin-Agent-Cluster"] == "?1"
        it.host.answer = {"Cache-Control": "no-store"}
        assert (await ann.ask(label, "/data"))[1]["Cache-Control"] == "no-store"
        for at in (label, plain):                      # one would go on answering when its person may not open the app any more
            assert (await ann.ask(at, "/sw.js", headers={"Service-Worker": "script", "Sec-Fetch-Dest": "serviceworker"}))[0] == 403


# ------------------------------------------------------------------ how it ends
async def ends(it, visitor, label, end) -> None:
    """Open everything there is to open, let `end` happen, and see all of it closed within seconds."""
    assert (await visitor.open(label))[0] == 200
    ws = await visitor.socket(label)
    await ws.send_str("hello")
    assert (await ws.receive()).data.endswith("hello")
    session, at = it.host.stoa.client.session, f"{label}.apps.example.net"
    stream = await session.get(it.host.stoa.url("/stream"), headers={"Host": at, "Cookie": f"{VISIT}={visitor.cookies(label)[VISIT]}"})
    assert stream.status == 200 and await stream.content.readany()
    await asyncio.sleep(FRESH * 3)
    await ws.send_str("still")
    assert (await ws.receive()).data.endswith("still")                # nothing is cut while nothing has changed
    await end()
    began = time.monotonic()

    async def drain():
        with pytest.raises(aiohttp.ClientError):
            while await stream.content.readany():
                pass
            raise aiohttp.ClientPayloadError("ended")
    await asyncio.wait_for(asyncio.gather(drain(), ws.receive()), 5)
    assert ws.closed and time.monotonic() - began < FRESH * 2 + 1.5
    await gone(it, visitor, label)


@sync
async def test_access_ends_within_seconds_whatever_ends_it(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, root = await it.come(ANN), await it.come(BOB), await it.come(ROOT)
        ns = await it.team(ann, bob)
        ours, hers = await it.app(ann, namespace=ns), await it.app(ann, "hers")

        async def leaves():
            assert (await bob.wardroom.change("POST", f"/api/namespaces/{ns}/leave"))[0] == 200
        await ends(it, bob, ours, leaves)
        await it.let_in(ann, hers, "Bob")

        async def taken_off():
            assert (await ann.wardroom.change("DELETE", f"/api/apps/{hers}/people/{bob.id}"))[0] == 200
        await ends(it, bob, hers, taken_off)
        await it.let_in(ann, hers, "Bob")

        async def signs_out():
            assert (await bob.wardroom.change("POST", "/auth/sign-out"))[0] == 200
        await ends(it, bob, hers, signs_out)
        bob = await it.come(BOB)

        async def disabled():
            assert (await root.wardroom.change("PATCH", f"/api/people/{bob.id}", {"status": "disabled"}))[0] == 200
        await ends(it, bob, hers, disabled)
        await root.wardroom.change("PATCH", f"/api/people/{bob.id}", {"status": "active"})
        assert (await bob.ask(hers, "/data"))[0] == 401                    # the old way in does not come back

        async def deleted():
            assert (await ann.wardroom.change("DELETE", f"/api/apps/{hers}"))[0] == 200
        await ends(it, ann, hers, deleted)


@sync
async def test_while_wardroom_does_not_answer_nobody_new_gets_in_and_what_is_open_ends(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label = await it.app(ann)
        await ann.open(label)
        ws = await ann.socket(label)
        it.host.away = True
        await asyncio.sleep(FRESH * 2)
        assert (await ann.ask(label, "/data"))[0] == 200                   # it may only be restarting
        await asyncio.wait_for(ws.receive(), 5)
        await asyncio.sleep(0.6)
        status, head, text = await ann.ask(label, "/data", headers=PAGE)
        assert status == 503 and "zebrafinch" not in text and head["Retry-After"]
        it.host.away = False
        assert (await ann.ask(label, "/data"))[0] == 200


@sync
async def test_the_gate_answers_the_app_host_alone(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label = await it.app(ann)
        await ann.open(label)
        body = {"app": label, "visit": hosting_module.digest(ann.cookies(label)[VISIT])}
        status, head, text = await it.host.signed_ask("/api/gate/check", body)
        key = it.host.stoa.config.gate_key_path.read_text().encode()
        said = json.loads(text)
        assert said["ok"] is True and set(said) == {"ok", "who", "owner"} and not [v for v in said.values() if v in (ann.id, "Ann")] and signed(key, "answer", "n1", "/api/gate/check 200", text.encode(), head["x-gate-sign"])
        at = str(int(time.time()))
        good = sign(key, "ask", "n1", f"{at} /api/gate/check", json.dumps(body).encode())
        assert (await it.host.signed_ask("/api/gate/check", body, **{"x-gate-time": at, "x-gate-sign": good}))[0] == 200
        for late in (31, -31, 86_400):                                                      # caught, and asked again later
            assert (await it.host.signed_ask("/api/gate/check", body, at=time.time() - late))[0] == 401
        assert (await it.host.signed_ask("/api/gate/check", body, at=time.time() - 25))[0] == 200
        for changes, status in (({"x-gate-sign": None}, 401), ({"x-gate-sign": ""}, 401), ({"x-gate-sign": "x"}, 401), ({"x-gate-nonce": "n2", "x-gate-time": at, "x-gate-sign": good}, 401), ({"x-gate-time": str(int(at) + 5), "x-gate-sign": good}, 401), ({"x-gate-time": "x"}, 401), ({"x-gate-time": None}, 401),
                                ({"authorization": f"Bearer {it.host.stoa.token}", "x-gate-sign": None}, 401), ({"host": "wardroom.example"}, 403)):         # what comes through the public address is not from Stoa, signed or not
            assert (await it.host.signed_ask("/api/gate/check", body, **changes))[0] == status, changes
        assert (await it.host.signed_ask("/api/gate/redeem", body, **{"x-gate-time": at, "x-gate-sign": good}))[0] == 401          # for another question
        assert (await it.host.signed_ask("/api/gate/check", body, key=b"wrong"))[0] == 401
        it.host.stoa.config.gate_key_path.write_text("")                                  # no key: that is nobody's signature
        assert (await it.host.signed_ask("/api/gate/check", body, key=b""))[0] == 401


SPACES = ("\u2003", "\x85", "\u3000", "\xa0", "\u2028")          # what str.strip() takes for a space, and a browser for part of the name


@sync
async def test_a_cookie_that_only_looks_like_ours_is_not(tmp_path):
    """A page of any app may set a cookie for all of them. Browsers keep it from names that begin with __Host-, and those alone."""
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        label = await it.app(ann)
        await ann.wardroom.change("PATCH", f"/api/apps/{label}", {"everyone": True})
        await bob.open(label)
        his = bob.cookies(label)[VISIT]
        await ann.open(label)
        good = f"{VISIT}={ann.cookies(label)[VISIT]}"
        fresh = Visitor(it.host, Browser(it.api))
        planted = [f"{x}{VISIT}={his}" for x in SPACES] + [f"={VISIT}={his}", f"{VISIT.lower()}={his}", f'"{VISIT}"={his}', f"{VISIT}x={his}", f"x={VISIT}={his}", f"$Path=/;x{VISIT}={his}"]
        for cookie in planted:
            assert (await fresh.ask(label, "/data", headers={"Cookie": cookie}))[0] == 401, cookie                   # nobody is let in as somebody else
            for header in (f"{good}; {cookie}", f"{cookie}; {good}"):                                              # and nobody is locked out
                status, _, text = await ann.ask(label, "/data", headers={"Cookie": header})
                assert status == 200 and his not in text and "wardroom-app" not in text, header
        for x in SPACES:                                                                                         # nor is a code tied to another browser
            bob.jar.clear()
            fields = await way_in(bob, label)
            nonce = [v for k, v in bob.cookies(label).items() if k == "__Host-wardroom-try-" + fields["state"][:16]][0]
            assert (await fresh.post_code(label, fields, Cookie=f"{x}__Host-wardroom-try-{fields['state'][:16]}={nonce}"))[0] == 403 and VISIT not in fresh.cookies(label)


@sync
async def test_nor_is_one_that_looks_like_wardrooms_session(tmp_path):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        his, hers = (v.wardroom.cookies[SESSION_COOKIE] for v in (bob, ann))
        for x in (*SPACES, "\x0b", "\x1c"):
            raw = f"{x}{SESSION_COOKIE}={his}"
            for encoding in ("utf-8", "latin-1"):
                try:
                    as_sent = raw.encode(encoding).decode("latin-1")
                except UnicodeEncodeError:
                    continue
                assert SESSION_COOKIE not in read_cookies([as_sent])
                assert read_cookies([f"{as_sent}; {SESSION_COOKIE}={hers}"])[SESSION_COOKIE] == hers
        assert read_cookies([f"{SESSION_COOKIE}={hers}; {SESSION_COOKIE}={his}", "a=1;b=2 ; a=3"]) == {"a": "3", "b": "2"}
        assert (await Browser(it.api).ask("GET", "/api/threads", headers={"cookie": f"\x1c{SESSION_COOKIE}={his}"}))[0] == 401
        assert (await Browser(it.api).ask("GET", "/api/threads", headers={"cookie": f"\t{SESSION_COOKIE}={his}"}))[0] == 200


@sync
async def test_every_answer_on_the_way_lets_go_of_whoever_opened_the_window(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label = await it.app(ann)
        for browser, path in ((ann.wardroom, f"/auth/app?app={label}&state={'s' * 43}"), (ann.wardroom, "/auth/app?app=x"), (Browser(it.api), f"/auth/app?app={label}&state={'s' * 43}"),
                              (Browser(it.api), "/auth/sign-in"), (Browser(it.api), "/auth/signed-out"), (Browser(it.api), "/auth/callback?code=x")):
            _, head, _ = await browser.ask("GET", path)
            assert head["cross-origin-opener-policy"] == "same-origin", path
        assert (await ann.ask(label, "/", headers=PAGE))[1]["Cross-Origin-Opener-Policy"] == "same-origin"


# ------------------------------------------------------------------ who it is that is let in, and what they are told
@sync
async def test_nobody_is_added_by_a_name_or_an_unconfirmed_address_without_a_look(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        fake = await it.come({"sub": "ev-1", "name": "dana@example.com", "email": "mallory@example.com", "email_verified": True})
        label = await it.app(ann)

        async def add(who):
            return await ann.wardroom.change("POST", f"/api/apps/{label}/people", {"who": who})
        assert await add("dana@example.com") == (400, {"error": hosting_module.NOBODY})                     # a name is not an address
        claims = await it.come({"sub": "ev-2", "name": "Dana", "email": "dana@example.com"})                       # says so, and nobody has confirmed it
        for who in ("dana@example.com", "dana"):
            status, said = await add(who)
            assert status == 409 and said["found"] == {"id": claims.id, "name": "Dana", "email": "dana@example.com", "email_verified": False}
        assert (await ann.wardroom.get(f"/api/apps/{label}"))[1]["access"]["people"] == [] and (await claims.open(label))[0] == 404
        dana = await it.come({"sub": "dana-1", "name": "Dana D.", "email": "Dana@example.com", "email_verified": True})
        status, said = await add("dana@example.com")                                                         # the confirmed one is who is meant
        assert status == 200 and [p["id"] for p in said["access"]["people"]] == [dana.id]
        assert (await add(claims.id))[0] == 200 and (await add(fake.id))[0] == 200                           # whoever was looked at is named by id


@sync
async def test_a_visitor_is_told_before_an_app_learns_who_they_are(tmp_path):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come({**BOB, "name": "Bob <b>"})
        label = await it.app(ann, "planner")
        await ann.wardroom.change("PATCH", f"/api/apps/{label}", {"everyone": True, "tell_visitor": True})
        it.host.seen.clear()
        said = await agree(bob, label)
        assert "“planner” by Ann" in said and "Bob &lt;b&gt;" in said and "bob@example.com" in said and "<b>" not in said
        assert len(it.host.seen) == 1 and it.host.seen[0].headers["X-Wardroom-Email"] == "bob@example.com"
        assert (await bob.open(label))[0] == 200 and it.core.db.val("SELECT COUNT(*) FROM app_told") == 1              # once for each app
        assert (await ann.open(label))[2].count("is told who visits it") == 1                                     # and by everybody for themselves
        other = await it.come(CY)
        for headers in ({"origin": f"https://{label}.apps.example.net"}, {"origin": None}):                        # no page can say it for them
            assert (await other.wardroom.ask("POST", "/auth/app", headers=headers, raw=urlencode({"app": label})))[0] == 403
        hidden = await it.app(ann, "hidden")
        await ann.wardroom.change("PATCH", f"/api/apps/{hidden}", {"tell_visitor": True})
        assert "planner" not in (await other.open(hidden))[2] and "hidden" not in (await other.open(hidden))[2]


@sync
async def test_wardroom_sends_no_token_and_believes_nobody_but_stoa(tmp_path):
    """Another program is at Stoa's address: it learns nothing it could use, gets no files, and is not believed. Then what was sent to Stoa is tried again."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label, token, cfg = await it.app(ann), it.host.stoa.token, it.core.cfg
        heard = []

        async def impostor(request):
            heard.append((request.method, request.raw_path, dict(request.headers), await request.read()))
            return web.json_response([] if request.path == "/api/apps" else {"ok": True, "apps_url": APPS}, headers={"X-Stoa-Sign": "0" * 64})
        other = web.Application()
        other.router.add_route("*", "/{tail:.*}", impostor)
        server = TestServer(other)
        await server.start_server()
        it.core.stoa.cfg = replace(cfg, stoa_url=f"http://127.0.0.1:{server.port}")
        with pytest.raises(hosting_module.StoaError, match="is not this install's Stoa"):
            await it.core.stoa.apps()
        assert (await ann.wardroom.get("/api/apps"))[1]["available"] is False
        folder = it.core.cfg.workspace(await it.thread(ann)) / "x"
        folder.mkdir(parents=True)
        (folder / "f").write_text("zebrafinch")
        with pytest.raises(hosting_module.StoaError):
            await it.core.stoa.deploy(label, folder, {"kind": "static"})
        with pytest.raises(hosting_module.StoaError):
            await it.core.stoa.action(label, "stop")
        assert len(heard) > 3 and token not in str(heard) and "PUT" not in [h[0] for h in heard]
        method, path, headers, body = heard[-1]
        assert (method, path) == ("POST", f"/api/apps/{label}/stop")

        async def again(**changes):
            sent = {**headers, "Host": "127.0.0.1:7800", **changes}
            sent.pop("Content-Length", None)
            async with it.host.stoa.client.session.request(method, it.host.stoa.url(changes.pop("path", path)), data=body, headers=sent) as r:
                return r.status
        assert await again(**{"X-Stoa-Time": str(int(time.time()) - 40)}) == 401 and await again(**{"X-Stoa-Body": "0" * 64}) == 401 and await again(**{"X-Stoa-Nonce": "x"}) == 401
        assert await again(**{"X-Stoa-Guarded": ""}) == 401
        for off, status in ((-40, 401), (40, 401), (-5, 200)):                                 # signed as it should be, only not from just now
            at, nonce = str(int(time.time()) + off), f"n{off}"
            about = " ".join([at, method, path, *(headers.get(f"X-Stoa-{name}", "") for name in ("Body", "Manifest", "Guarded"))])
            assert await again(**{"X-Stoa-Time": at, "X-Stoa-Nonce": nonce, "X-Stoa-Sign": sign(token.encode(), "call", nonce, about, b"")}) == status
        assert await again() == 200 and await again() == 401                                    # within half a minute, and once
        it.core.stoa.cfg = cfg
        assert (await ann.wardroom.get("/api/apps"))[1]["apps"][0]["status"] == "stopped"
        limits = {"memory_mb": 512, "disk_mb": 2048, "idle_minutes": 240, "max_running": 40}
        real = it.core.stoa._http

        async def other_body():                                                        # what was signed and what is sent
            session = await real()

            class Session:
                def request(self, method, url, data=None, **kw):
                    return session.request(method, url, data=data.replace(b"512", b"999") if data else data, **kw)
            return Session()
        it.core.stoa._http = other_body
        with pytest.raises(hosting_module.StoaError, match="not the one that was signed"):
            await it.core.stoa.set_limits(limits)
        it.core.stoa._http = real
        await it.core.stoa.set_limits(limits)
        await server.close()


@sync
async def test_what_is_open_is_counted_by_visitor_and_by_owner(tmp_path):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        ns = await it.team(ann, bob)
        apps = {name: await it.app(who, name, namespace=ns) for name, who in (("one", ann), ("two", ann), ("his", bob))}
        gate = it.host.stoa.app[GATE]
        gate.most = {**gate.most, "visitor": (3, 3), "owner": (4, 4), "app": (3, 3)}
        for v in (ann, bob):
            for label in apps.values():
                await v.open(label)
        second = await it.come(ANN)                                                        # the same person in another browser
        await second.open(apps["one"])
        held = [await ann.socket(apps["one"]), await ann.socket(apps["two"]), await second.socket(apps["one"])]
        for v, label in ((ann, apps["his"]), (second, apps["one"])):
            with pytest.raises(aiohttp.WSServerHandshakeError) as full:
                await v.socket(label)
            assert full.value.status == 503
        held.append(await bob.socket(apps["two"]))                                          # the fourth in Ann's apps together
        status, _, text = await bob.ask(apps["two"], "/data")
        assert status == 503 and "Too much is open" in text
        assert (await bob.ask(apps["his"], "/data"))[0] == 200
        for ws in held:
            await ws.close()


# ------------------------------------------------------------------ previews
@sync
async def test_a_preview_is_for_the_members_of_its_namespace(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, cy, root = [await it.come(p) for p in (ANN, BOB, CY, ROOT)]
        thread = await it.thread(ann, await it.team(ann, bob))
        it.core.db.insert("sandboxes", {"id": "sb_1", "thread_id": thread, "name": "main", "image": "i", "runtime": "docker", "network": "egress", "status": "running",
                                        "container": "wardroom-sbx-1", "created_at": now(), "last_used_at": now(), "mode": "container"})
        url = await it.core.sandboxes.expose(it.core.db.one("SELECT * FROM sandboxes"), 3000)
        label = label_of({"url": url})
        it.host.words[label] = "zebrafinch"
        assert re.fullmatch(r"p-[a-z0-9]{8}", label) and url == f"https://{label}.apps.example.net/"
        assert [(await v.open(label))[0] for v in (ann, bob, cy, root, Visitor(it.host, Browser(it.api)))] == [200, 200, 404, 404, 0]
        assert (await cy.wardroom.get("/api/apps"))[1]["open_to_you"] == []
        await ann.wardroom.change("DELETE", f"/api/threads/{thread}")
        for v in (ann, bob):
            await gone(it, v, label)


# ------------------------------------------------------------------ limits
@sync
async def test_there_are_only_so_many_apps_for_a_namespace_and_for_a_person(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, root = await it.come(ANN), await it.come(BOB), await it.come(ROOT)
        assert (await ann.wardroom.change("PATCH", "/api/settings", {"limits": {"max_apps_per_user": 99}}))[0] == 403
        assert (await root.wardroom.change("PATCH", "/api/settings", {"limits": {"max_apps_per_namespace": 2, "max_apps_per_user": 3, "app_memory_mb": 256}}))[0] == 200
        ns, more = await it.team(ann, bob), await it.team(ann)
        for n in range(2):
            await it.app(ann, f"a-{n}", namespace=ns, kind="static")
        assert it.host.stoa.app and (await it.host.stoa.api("GET", "/api/apps"))[1][0]["limits"]["memory_mb"] == 256
        text, refused = await deploy(it.core, await it.thread(bob, ns), "one-more")
        assert refused and "This namespace has 2 hosted apps" in text
        assert not (await deploy(it.core, await it.thread(bob, ns), "a-0"))[1]                # another release is no other app
        await it.app(ann, "third", namespace=more, kind="static")
        text, refused = await deploy(it.core, await it.thread(ann), "fourth")                 # and more namespaces do not make more room
        assert refused and "This thread's owner has 3 hosted apps" in text
        assert it.core.db.val("SELECT COUNT(*) FROM apps") == 3
        await it.app(bob, "his", kind="static")


@sync
async def test_a_deploy_that_fails_leaves_no_app_behind(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        it.host.docker.available = False
        text, refused = await deploy(it.core, await it.thread(ann), "svc", kind="service")
        assert refused and "Docker is not available" in text and it.core.db.all("SELECT * FROM apps") == []
        await it.app(ann, "svc", kind="static")


@sync
async def test_what_an_app_uses_is_shown_to_its_people(tmp_path):
    from stoa.server import MONITOR
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label = await it.app(ann, env={"KEY": "s3cret"})
        assert "s3cret" in str(it.host.docker.specs) and "s3cret" not in json.dumps((await ann.wardroom.get("/api/apps"))[1])
        await it.host.stoa.app[MONITOR].tick()
        shown = (await ann.wardroom.get("/api/apps"))[1]["apps"][0]
        assert shown["usage"]["memory_bytes"] == 50_000_000 and shown["usage"]["disk_bytes"] > 0 and shown["limits"] == {"memory_mb": 512, "disk_mb": 2048, "idle_minutes": 240, "max_running": 40}
        assert shown["manifest"]["description"] == "about zebrafinch" and shown["id"] == label


@sync
async def test_there_are_only_so_many_apps_altogether(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, root = await it.come(ANN), await it.come(BOB), await it.come(ROOT)
        await root.wardroom.change("PATCH", "/api/settings", {"limits": {"max_apps": 2, "max_apps_running": 7}})
        await it.app(ann, "first", kind="static")
        await it.app(bob, "second", kind="static")
        assert (await it.host.stoa.api("GET", "/api/apps"))[1][0]["limits"]["max_running"] == 7
        text, refused = await deploy(it.core, await it.thread(root), "third")
        assert refused and "as many hosted apps as it may" in text and it.core.db.val("SELECT COUNT(*) FROM apps") == 2


@sync
async def test_what_is_packed_has_a_limit(tmp_path, monkeypatch):
    from wardroom import stoa_client
    async with place(tmp_path) as it:
        ann, root = await it.come(ANN), await it.come(ROOT)
        await root.wardroom.change("PATCH", "/api/settings", {"limits": {"app_disk_mb": 50}})
        thread = await it.thread(ann)
        folder = it.core.cfg.workspace(thread) / "big"
        folder.mkdir(parents=True)
        with open(folder / "sparse", "wb") as f:      # a terabyte that takes up nothing; NTFS would really fill it, so there just over the limit
            f.truncate(1 << 40 if os.name == "posix" else 51 << 20)
        import tarfile
        packed, add = [], tarfile.TarFile.addfile
        monkeypatch.setattr(tarfile.TarFile, "addfile", lambda tar, info, f=None: (packed.append(info.name), add(tar, info, f))[1])
        began = time.monotonic()
        text, refused = await deploy(it.core, thread, "big")
        assert refused and "more than 50 MB" in text and time.monotonic() - began < 5
        assert packed and not [name for name in packed if name.endswith("sparse")]     # refused before it is read
        monkeypatch.undo()
        (folder / "sparse").unlink()
        monkeypatch.setattr(stoa_client, "MOST_FILES", 20)
        for n in range(21):
            (folder / str(n)).touch()
        assert "more than 20 files" in (await deploy(it.core, thread, "big"))[0]
        monkeypatch.undo()
        deep = folder
        for _ in range(stoa_client.MOST_DEEP + 2):
            deep = deep / "d"
            deep.mkdir()
        assert "deep" in (await deploy(it.core, thread, "big"))[0]
        assert it.core.db.all("SELECT * FROM apps") == [] and (await it.host.stoa.api("GET", "/api/apps"))[1] == []


@sync
async def test_that_only_static_apps_can_run_is_said(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        it.host.docker.answers = {"192.0.2.87": "silent"}
        text, refused = await deploy(it.core, await it.thread(ann), "svc", kind="service")
        assert refused and "ops/firewall.sh" in text and it.core.db.all("SELECT * FROM apps") == []
        assert "ops/firewall.sh" in (await ann.wardroom.get("/api/apps"))[1]["services"] and "ops/firewall.sh" in (await ann.wardroom.get("/api/settings"))[1]["stoa"]["services"]
        await it.app(ann, kind="static")


# ------------------------------------------------------------------ what happens to them
@sync
async def test_an_app_deleted_during_its_deploy_does_not_stay(tmp_path, monkeypatch):
    from stoa import api as stoa_api
    real = stoa_api.extract_archive

    def slowly(*args, **kwargs):
        time.sleep(0.4)
        return real(*args, **kwargs)
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        thread = await it.thread(ann)
        for name in ("first", "first"):                # the first release, and then a later one
            for wait in (True, False):
                if not wait:
                    await it.app(ann, name)
                monkeypatch.setattr(stoa_api, "extract_archive", slowly)
                going = asyncio.create_task(deploy(it.core, thread, name, "x", "service"))
                await asyncio.sleep(0.2)
                label = it.core.db.val("SELECT id FROM apps WHERE gone_at IS NULL ORDER BY created_at DESC")
                assert (await ann.wardroom.change("DELETE", f"/api/apps/{label}"))[0] == 200
                text, refused = await going
                monkeypatch.undo()
                assert refused and "was deleted while" in text
                assert (await it.host.stoa.api("GET", "/api/apps"))[1] == [] and it.host.docker.containers == {} and it.core.db.val("SELECT COUNT(*) FROM main.apps") == 0
                assert not list((tmp_path / "stoa" / "apps").iterdir())


@sync
async def test_apps_that_the_database_does_not_know_are_stopped_at_once_and_deleted_late(tmp_path):
    async with place(tmp_path) as it:
        ann, root = await it.come(ANN), await it.come(ROOT)
        kept, lost, back = await it.app(ann, "kept"), await it.app(ann, "lost"), await it.app(ann, "back", kind="static")
        hosting = it.core.hosting
        rows = {i: it.core.db.one("SELECT * FROM apps WHERE id=?", i) for i in (lost, back)}
        it.core.db.run("DELETE FROM apps WHERE id != ?", kept)                 # an older copy of the database was put back
        assert (await root.wardroom.get("/api/attention"))[1]["count"] == 0
        await hosting.sweep()

        async def status():
            return {a["name"]: a["status"] for a in (await it.host.stoa.api("GET", "/api/apps"))[1]}
        assert await status() == {kept: "running", lost: "stopped", back: "stopped"}
        item = (await root.wardroom.get("/api/attention"))[1]["items"][0]
        assert item["kind"] == "unknown_apps" and "2 are not in the database" in item["detail"] and "in 30 days" in item["detail"] and len(item["detail"]) <= 200
        assert (await ann.wardroom.get("/api/attention"))[1]["count"] == 0
        for _ in range(3):
            await hosting.look_for_unknown(86_400 * 9)
        assert set(await status()) == {kept, lost, back}
        it.core.db.insert("apps", rows[back])                                   # the newest copy is back, for one of them
        await hosting.look_for_unknown(86_400 * 2)
        assert set(await status()) == {kept, lost, back}
        await hosting.look_for_unknown(86_400 * 2)
        assert set(await status()) == {kept, back} and not (tmp_path / "stoa" / "apps" / lost).exists()
        assert (await root.wardroom.get("/api/attention"))[1]["count"] == 0
        hosting._swept = time.monotonic() - 86_400 * 400                        # a clock, or a pause, that jumps is not time that passed
        it.core.db.run("DELETE FROM apps WHERE id=?", back)
        for _ in range(3):
            hosting._swept -= 86_400 * 400
            await hosting.sweep()
        assert set(await status()) == {kept, back}


@sync
async def test_an_app_stays_when_its_thread_goes_and_when_a_person_leaves(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, cy = await it.come(ANN), await it.come(BOB), await it.come(CY)
        ns = await it.team(ann, bob, cy)
        thread = await it.thread(bob, ns)
        made, _ = await deploy(it.core, thread, "ours", "zebrafinch", "service")
        label = label_of(made)
        it.host.words[label] = "zebrafinch"
        assert (await bob.wardroom.get(f"/api/apps/{label}"))[1]["steward"] is True
        await ann.wardroom.change("POST", f"/api/namespaces/{ns}/leave")                    # refused: she alone manages it
        await bob.wardroom.change("DELETE", f"/api/threads/{thread}")
        app = (await cy.wardroom.get(f"/api/apps/{label}"))[1]
        assert app["manifest"]["thread_id"] is None and app["by"]["name"] == "Bob" and (await cy.open(label))[0] == 200
        assert (await bob.wardroom.change("DELETE", f"/api/apps/{label}"))[0] == 403         # with the thread went what made it his to delete
        await bob.wardroom.change("POST", f"/api/namespaces/{ns}/leave")
        assert (await bob.wardroom.get("/api/apps"))[1]["apps"] == [] and (await bob.open(label))[0] == 404
        assert (await cy.open(label))[0] == 200
        # Somebody goes on with it from another thread, and is who is asked about it from then on.
        thread = await it.thread(cy, ns)
        assert label_of((await deploy(it.core, thread, "ours", "zebrafinch", "service"))[0]) == label
        assert (await cy.wardroom.get(f"/api/apps/{label}"))[1]["steward"] is True


@sync
async def test_leaving_also_takes_somebody_off_the_list(tmp_path):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        ns = await it.team(ann)
        label = await it.app(ann, namespace=ns)
        await it.let_in(ann, label, "Bob")
        await ann.wardroom.change("PUT", f"/api/namespaces/{ns}/members/{bob.id}", {})
        assert (await bob.open(label))[0] == 200
        await ann.wardroom.change("DELETE", f"/api/namespaces/{ns}/members/{bob.id}")
        await gone(it, bob, label)


@sync
async def test_what_a_disabled_person_had_for_themselves_rests(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, root = await it.come(ANN), await it.come(BOB), await it.come(ROOT)
        hers, ours = await it.app(ann, "hers"), await it.app(ann, "ours", namespace=await it.team(bob, ann))
        await it.let_in(ann, hers, "Bob")
        assert (await bob.open(hers))[0] == 200
        await root.wardroom.change("PATCH", f"/api/people/{ann.id}", {"status": "disabled"})
        running = {n for n, c in it.host.docker.containers.items() if c.running}
        assert running == {f"stoa-app-{ours}"}
        await gone(it, bob, hers)
        assert (await bob.open(ours))[0] == 200
        await root.wardroom.change("PATCH", f"/api/people/{ann.id}", {"status": "active"})
        ann = await it.come(ANN)
        assert "is starting" in (await ann.open(hers))[2]
        for _ in range(50):
            if f"stoa-app-{hers}" in {n for n, c in it.host.docker.containers.items() if c.running}:
                break
            await asyncio.sleep(0.02)
        assert (await ann.open(hers))[0] == 200


@sync
async def test_apps_go_with_their_namespace_and_its_key(tmp_path, monkeypatch):
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "file")
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        hers, his = await it.app(ann), await it.app(bob, "his", "quagmarsh")
        data = tmp_path / "stoa" / "apps" / hers / "data"
        (data / "what she kept").write_text("zebrafinch")
        await it.core.hosting.sweep()
        assert it.core.db.val("SELECT COUNT(*) FROM main.apps") == 2                       # nothing goes by itself
        it.core.db.seal.ring.destroy_user(ann.id)
        it.host.docker.available, deleting = True, it.core.stoa.delete

        async def away(_):
            raise hosting_module.StoaError("away", 503)
        it.core.stoa.delete = away
        await it.core.hosting.sweep()
        assert data.exists() and (await ann.open(hers))[0] == 404                          # it is closed at once, and removed when that can be done
        it.core.stoa.delete = deleting
        await it.core.hosting.sweep()
        assert not (tmp_path / "stoa" / "apps" / hers).exists() and f"stoa-app-{hers}" not in it.host.docker.containers
        assert [r["id"] for r in it.core.db.conn.execute("SELECT id FROM main.apps")] == [his] and (await bob.open(his))[0] == 200
        it.core.db.run("DELETE FROM namespaces WHERE id=?", bob.id)
        await it.core.hosting.sweep()
        assert not (tmp_path / "stoa" / "apps" / his).exists()


@sync
async def test_the_private_apps_of_somebody_who_left_go_with_their_private_data(tmp_path, monkeypatch):
    """departures.py and hosting.py together, down to the folders of the app host."""
    from wardroom import departures
    monkeypatch.setenv("WARDROOM_ENCRYPTION", "file")
    monkeypatch.setattr(departures, "GAP_SECONDS", 1.6 * departures.DAY)
    async with place(tmp_path) as it:
        ann, bob, root = await it.come(ANN), await it.come(BOB), await it.come(ROOT)
        ns = await it.team(bob, ann)
        hers, running, ours, his = await it.app(ann, "hers", kind="static"), await it.app(ann, "server"), await it.app(ann, "ours", namespace=ns), await it.app(bob, "his")
        await it.let_in(ann, hers, "Bob")
        await it.let_in(bob, his, "Ann")
        assert (await bob.open(hers))[0] == 200 and (await ann.open(his))[0] == 200
        folders, people, db = tmp_path / "stoa" / "apps", it.core.care.people, it.core.db
        (folders / running / "data" / "kept").write_text("zebrafinch")
        clock = [time.time()]
        people.clock, people.uptime = lambda: clock[0], lambda: people.began + 1e6
        await people.look()

        async def days(count):
            for _ in range(count):
                clock[0] += departures.DAY
                await people.look()
                await it.core.hosting.sweep()
        assert (await root.wardroom.change("PATCH", f"/api/people/{ann.id}", {"status": "disabled"}))[0] == 200
        await days(89)
        assert {p.name for p in folders.iterdir()} == {hers, running, ours, his}                        # closed, and all there still
        people.hold(ann.id, root.id, "a case")
        await days(10)
        assert (folders / running / "data" / "kept").exists() and db.val("SELECT COUNT(*) FROM main.apps") == 4
        people.release(ann.id, root.id)
        await days(6)
        remove, tried = it.core.stoa.delete, []

        async def away(label):
            tried.append(label)
            raise hosting_module.StoaError("away", 503)
        it.core.stoa.delete = away
        await days(4)
        assert it.core.db.seal.ring.store.user(ann.id)["state"] == "destroyed" and set(tried) == {hers, running}
        assert [r["gone_at"] is not None for r in db.conn.execute("SELECT gone_at FROM main.apps WHERE id IN (?, ?)", (hers, running))] == [True, True]
        assert not db.val("SELECT COUNT(*) FROM main.app_people WHERE user_id=?1 UNION ALL SELECT COUNT(*) FROM main.visits WHERE user_id=?1", ann.id)
        assert (await bob.open(hers))[0] == 404
        it.core.stoa.delete = remove                                                                # it is back, and nothing was forgotten
        await it.core.hosting.sweep()
        assert {p.name for p in folders.iterdir()} == {ours, his} and not list((tmp_path / "stoa" / "tmp").iterdir())
        assert {r["id"] for r in db.conn.execute("SELECT id FROM main.apps").fetchall()} == {ours, his} and f"stoa-app-{running}" not in it.host.docker.containers
        assert not [p for p in (tmp_path / "stoa").rglob("*") if p.is_file() and hers in p.read_text(errors="replace")]
        assert (await bob.open(ours))[0] == 200 and (await bob.wardroom.get(f"/api/apps/{ours}"))[1]["by"]["name"] == "Ann"
        # An older copy of the database brings the row back. It goes again, and the app host is asked once more.
        db.conn.execute("INSERT INTO main.apps (id, namespace_id, name, created_at) VALUES ('app-aaaaaaaaaa', ?, '', 'x')", (ann.id,))
        await people.look()
        await it.core.hosting.sweep()
        assert not db.val("SELECT 1 FROM main.apps WHERE namespace_id=?", ann.id)


# ------------------------------------------------------------------ the settings, and an install that changes its kind
def test_the_address_for_apps():
    def of(apps, public=PUBLIC):
        return shared.apps_address({"WARDROOM_APPS_URL": apps}, public)
    assert of("") == "" and of("https://apps.example.net/") == "https://apps.example.net" and of("https://Apps.example.net:443") == "https://apps.example.net"
    assert of("https://apps.example.net:8443") == "https://apps.example.net:8443" and of("https://a.co.uk", "https://w.b.co.uk") and of("https://a.internal", "https://w.b.internal")
    assert of("http://localhost:7800", "http://localhost:7700") == "http://localhost:7800"
    for bad in ("apps.example.net", "http://apps.example.net", APPS + "/x", APPS + "?x", "https://u@apps.example.net", "https://10.0.0.1", "https://net", "https://*.apps.example.net", "https://a_b.example.net"):
        with pytest.raises(ConfigError, match="WARDROOM_APPS_URL must be"):
            of(bad)
    for bad, public in (("https://wardroom.example", PUBLIC), ("https://apps.wardroom.example", PUBLIC), ("https://example.org", "https://wardroom.example.org"),
                        ("https://apps.example.org", "https://wardroom.example.org"), ("https://a.x.co.uk", "https://b.x.co.uk"), ("https://a.github.io", "https://b.github.io")):
        with pytest.raises(ConfigError, match="another domain"):
            of(bad, public)
    with pytest.raises(ConfigError, match="localhost only if"):
        of("http://localhost:7800")


def test_both_services_read_the_same_settings():
    from stoa.config import Config, ConfigError as StoaConfigError
    env = {"STOA_HOME": "/x", "WARDROOM_APPS_URL": APPS + "/", "WARDROOM_PUBLIC_URL": PUBLIC, "WARDROOM_PORT": "7711"}
    assert Config.from_env(env).guarded is False                                 # without sign-in it is a local install, whatever else is set
    made = Config.from_env({**env, "WARDROOM_OIDC_ISSUER": "https://id.example.com"})
    assert (made.guarded, made.apps_url, made.wardroom_url, made.core_url) == (True, APPS, PUBLIC, "http://127.0.0.1:7711") and made.url_for("app-x") == "https://app-x.apps.example.net/"
    assert Config.from_env({"STOA_HOME": "/x", "WARDROOM_OIDC_ISSUER": "https://id.example.com"}).guarded is True          # closed, and not open
    for bad in ({"WARDROOM_APPS_URL": "http://apps.example.net"}, {"WARDROOM_APPS_URL": APPS + "/x"}, {"WARDROOM_PUBLIC_URL": ""}):
        with pytest.raises(StoaConfigError):
            Config.from_env({**env, "WARDROOM_OIDC_ISSUER": "x", **bad})


@sync
async def test_without_an_address_or_with_other_settings_nothing_is_hosted_and_that_is_said(tmp_path):
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label, thread = await it.app(ann), await it.thread(ann)
        cfg = it.core.cfg
        for changed, why in ((replace(cfg, apps_url=""), "no address for them yet"), (replace(cfg, apps_url="https://other.example.net"), "started with other settings"),
                             (replace(cfg, stoa_url="http://127.0.0.1:1"), "is not running")):
            it.core.hosting.cfg = it.core.stoa.cfg = changed
            for name, args in (("deploy_app", {"name": "abc", "source_dir": ".", "kind": "static"}), ("list_apps", {}), ("app_status", {"name": "site"})):
                text, refused = await tools.execute(it.core, it.core.store.agent_row(it.core.store.thread_row(thread)["lead_agent_id"]), name, args)
                assert refused and why in text and "could not be hosted" in text
            settings = (await ann.wardroom.get("/api/settings"))[1]["stoa"]
            assert settings["available"] is False and why in settings["reason"]
            answer = (await ann.wardroom.get("/api/apps"))[1]
            assert answer["available"] is False and why in answer["reason"] and answer["apps"] == []
        it.core.hosting.cfg = it.core.stoa.cfg = cfg
        assert (await ann.open(label))[0] == 200


@sync
async def test_an_app_host_that_is_not_guarded_is_given_nothing(tmp_path):
    """Stoa started without the settings would put an app where whoever is on the machine can open it."""
    async with app_host(tmp_path / "stoa", guarded=False) as host:
        assert (await host.stoa.api("PUT", "/api/limits", json={}, headers={"X-Stoa-Guarded": "1"}))[0] == 503
        assert (await host.stoa.api("GET", "/api/apps", headers={"X-Stoa-Guarded": "1"}))[0] == 503 and (await host.stoa.api("GET", "/api/apps"))[0] == 200
    async with app_host(tmp_path / "stoa") as host:
        assert (await host.stoa.api("GET", "/api/apps", headers={"X-Stoa-Guarded": ""}))[0] == 503


@sync
async def test_a_local_install_goes_on_as_it_was(tmp_path):
    """Apps from before there were owners keep their names and addresses, are open as they were, and get rows of their own."""
    async with app_host(tmp_path / "stoa", guarded=False) as host:
        await host.stoa.deploy("trip-planner", {"kind": "static", "thread_id": "th_gone", "description": "d"}, {"index.html": "old"})
        cfg = replace(config.load(), home=tmp_path / "home", llm_mode="mock", docker="none", sandbox_mode="off", stoa_url=str(host.stoa.client.make_url("/")).rstrip("/"),
                      stoa_token_path=host.stoa.config.token_path)
        api = api_module.create_app(cfg)
        core, browser = api.state.core, Browser(api)

        async def ask(method, path, body=None):
            status, _, text = await browser.ask(method, path, body, {"host": "localhost:7700", "origin": None})
            return status, json.loads(text)
        try:
            await core.hosting.sweep()
            stoa = (await host.stoa.api("GET", "/api/apps"))[1]
            assert stoa[0]["url"] == "http://trip-planner.localhost:7800/" and "usage" not in stoa[0]
            assert (await ask("GET", "/api/apps"))[1]["apps"] == [{**stoa[0], "id": "trip-planner"}] and (await ask("GET", "/api/apps/trip-planner"))[1] == {**stoa[0], "id": "trip-planner"}
            assert (await host.stoa.get("trip-planner.localhost:7800"))[2] == b"old"
            thread = core.store.create_thread("t")["id"]
            made, refused = await deploy(core, thread, "trip-planner", "new")
            assert not refused and made == {"name": "trip-planner", "url": "http://trip-planner.localhost:7800/", "status": "running", "release": 2, "detail": ""}
            made, _ = await deploy(core, core.store.create_thread("t", LOCAL, core.namespaces.create(LOCAL, "Other")["id"])["id"], "second", "x")
            assert made["url"] == "http://second.localhost:7800/" and [a["id"] for a in (await ask("GET", "/api/apps"))[1]["apps"]] == ["second", "trip-planner"]
            assert (await ask("POST", "/api/apps/second/stop"))[1]["status"] == "stopped"
            assert (await ask("PATCH", "/api/apps/second", {"everyone": True}))[0] == 400 and (await ask("POST", "/api/apps/second/people", {"who": "x"}))[0] == 400
            assert (await ask("DELETE", "/api/apps/second")) == (200, {"ok": True}) and core.db.val("SELECT COUNT(*) FROM apps") == 1
            assert "app_memory_mb" not in (await ask("GET", "/api/settings"))[1]["limits"]
        finally:
            await core.stoa.close()


@sync
async def test_an_install_that_changes_its_kind_opens_no_app_to_others(tmp_path):
    """The apps of a local install are nobody's where people sign in, and theirs are not served on a local one. Both come back."""
    async with app_host(tmp_path / "stoa", guarded=False) as host:
        await host.stoa.deploy("old", {"kind": "static"}, {"index.html": "local app"})
    async with place(tmp_path) as it:
        ann = await it.come(ANN)
        label = await it.app(ann, kind="static")
        assert (await ann.wardroom.get("/api/apps"))[1]["open_to_you"] == [] and len((await it.host.stoa.api("GET", "/api/apps"))[1]) == 1
        for at in ("old.apps.example.net", "old.localhost:7800", "localhost", f"{label}.localhost:7800"):
            assert "local app" not in (await ann.ask("", "/", headers=PAGE, host=at))[2] and "zebrafinch" not in (await ann.ask("", "/", headers=PAGE, host=at))[2]
    async with app_host(tmp_path / "stoa", guarded=False) as host:
        assert (await host.stoa.get("old.localhost:7800"))[2] == b"local app"
        assert (await host.stoa.get(f"{label}.localhost:7800"))[0] == 404 and label.encode() not in (await host.stoa.get("localhost"))[2]
        assert [a["name"] for a in (await host.stoa.api("GET", "/api/apps"))[1]] == ["old"]
    async with place(tmp_path) as it:
        it.core.db.run("UPDATE users SET issuer=? WHERE email='ann@example.com'", it.fake.issuer)       # which has another port this time
        assert (await (await it.come(ANN)).open(label))[0] == 200
