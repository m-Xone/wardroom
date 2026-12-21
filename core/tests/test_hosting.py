"""Hosted apps of an install that several people share: whose they are, who gets in, and how that ends. Wardroom and Stoa are both
real here and talk to each other (helpers_hosting.py)."""
from __future__ import annotations

import asyncio
import json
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
from wardroom.signin import SESSION_COOKIE  # noqa: E402

from helpers_hosting import APPS, FRESH, PAGE, VISIT, Visitor, app_host, deploy, label_of, with_apps  # noqa: E402
from helpers_oidc import provider, sync  # noqa: E402
from test_shared import BOB, PUBLIC, ROOT, Browser, Install, me  # noqa: E402

ANN = {"sub": "ann-1", "email": "ann@example.com", "name": "Ann", "groups": []}
CY = {"sub": "cy-1", "email": "cy@example.com", "name": "Cy", "groups": []}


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
        assert (await ann.wardroom.change("POST", f"/api/apps/{label}/people", {"who": "root"}))[0] == 200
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
            await ann.wardroom.change("POST", f"{at}/people", {"who": who})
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
        now_told = await told()
        assert (now_told["x-wardroom-name"], now_told["x-wardroom-email"], now_told["x-wardroom-email-verified"]) == ("%C3%84nn O%27Hara", "ann@example.com", "yes")
        await ann.wardroom.change("PATCH", f"/api/apps/{label}", {"tell_visitor": False})
        assert await told() == plain
        assert visit not in str(it.core.db.all("SELECT * FROM visits")) and SESSION_COOKIE not in str([r.headers for r in it.host.seen])


@sync
async def test_a_code_is_for_one_use_one_app_one_browser_and_half_a_minute(tmp_path, monkeypatch):
    async with place(tmp_path) as it:
        ann, bob = await it.come(ANN), await it.come(BOB)
        ns = await it.team(ann, bob)
        a, b = await it.app(ann, "one", namespace=ns), await it.app(ann, "two", "quagmarsh", namespace=ns)

        async def way_in(visitor, label):
            """Up to the address with the code, which is not followed."""
            _, head, _ = await visitor.ask(label, "/", headers=PAGE)
            status, head, _ = await visitor.wardroom.ask("GET", head["Location"].removeprefix(PUBLIC))
            assert status == 303 and head["cache-control"] == "no-store" and head["referrer-policy"] == "no-referrer"
            return urlsplit(head["location"])
        for who, label in ((bob, a), (ann, b), (Visitor(it.host, Browser(it.api)), a)):          # another person's browser, another app, nobody's
            came = await way_in(ann, a)
            enter = f"{came.path}?{came.query}"
            assert came.netloc == f"{a}.apps.example.net" and came.path == "/.wardroom/enter"
            assert (await who.ask(label, enter, headers=PAGE))[0] == 403 and VISIT not in who.cookies(label)
            assert (await ann.ask(a, enter, headers=PAGE))[0] == 403                              # and with that it is used up, for whoever read it on the way
        came = await way_in(ann, a)
        enter = f"{came.path}?{came.query}"
        kept = dict(ann.cookies(a))
        status, head, _ = await ann.ask(a, enter, headers=PAGE)
        assert (status, head["Location"]) == (303, "/") and VISIT in ann.cookies(a)
        again = await it.come(ANN)
        again.jar[f"{a}.apps.example.net"] = dict(kept)                                       # everything the first one had, once more
        assert (await again.ask(a, enter, headers=PAGE))[0] == 403 and VISIT not in again.cookies(a)
        # The code of one app, taken by that app to Wardroom for another.
        q = parse_qs((await way_in(bob, a)).query)
        assert it.core.hosting.redeem(b, q["code"][0], q["state"][0]) is None and it.core.hosting.redeem(a, q["code"][0], q["state"][0]) is None
        q = parse_qs((await way_in(bob, a)).query)
        assert it.core.hosting.redeem(a, q["code"][0], "x" * 43) is None
        # Too late.
        came, real = await way_in(bob, b), time.monotonic
        monkeypatch.setattr(hosting_module.time, "monotonic", lambda: real() + hosting_module.CODE_SECONDS + 1)
        assert (await bob.ask(b, f"{came.path}?{came.query}", headers=PAGE))[0] == 403 and VISIT not in bob.cookies(b)
        monkeypatch.undo()
        # What the visit to one app is worth at another.
        cookie = ann.cookies(a)[VISIT]
        ann.cookies(b)[VISIT] = cookie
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
            assert status == 303 and at.scheme == "https" and at.netloc == f"{label}.apps.example.net" and "evil" not in head["location"]
            assert it.core.hosting.redeem(label, parse_qs(at.query)["code"][0], state)["to"] == "/" or to.startswith("/.wardroom")
        for bad in ("evil.example/", f"{label}.evil.example", f"{label}/../x", "", "localhost", f"{label}@evil.example", f"{label}#"):
            status, head, _ = await ann.wardroom.ask("GET", "/auth/app?" + urlencode({"app": bad, "state": "s" * 43}))
            assert status == 404 and "location" not in head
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
        at = urlsplit(head["location"])
        status, head, _ = await late.ask(label, f"{at.path}?{at.query}", headers=PAGE)
        assert (status, head["Location"]) == (303, "/page?a=b") and (await late.ask(label, "/data"))[0] == 200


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
        await ann.wardroom.change("POST", f"/api/apps/{hers}/people", {"who": "Bob"})

        async def taken_off():
            assert (await ann.wardroom.change("DELETE", f"/api/apps/{hers}/people/{bob.id}"))[0] == 200
        await ends(it, bob, hers, taken_off)
        await ann.wardroom.change("POST", f"/api/apps/{hers}/people", {"who": "Bob"})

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
        body, token = {"app": label, "visit": ann.cookies(label)[VISIT]}, it.host.stoa.token
        good = {"host": "127.0.0.1:7700", "authorization": f"Bearer {token}"}
        assert json.loads((await Browser(it.api).ask("POST", "/api/gate/check", body, good))[2]) == {"ok": True}
        for headers, status in (({**good, "authorization": None}, 401), ({**good, "authorization": "Bearer "}, 401), ({**good, "authorization": "Bearer x"}, 401),
                                ({**good, "host": "wardroom.example"}, 403)):         # what comes through the public address is not from Stoa, token or not
            for path in ("check", "redeem"):
                assert (await ann.wardroom.ask("POST", f"/api/gate/{path}", body, headers))[0] == status
        it.core.cfg.stoa_token_path.write_text("")                                    # no token: that is nobody's password
        assert (await Browser(it.api).ask("POST", "/api/gate/check", body, {**good, "authorization": "Bearer "}))[0] == 401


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
        assert shown["usage"]["memory_bytes"] == 50_000_000 and shown["usage"]["disk_bytes"] > 0 and shown["limits"] == {"memory_mb": 512, "disk_mb": 2048, "idle_minutes": 240}
        assert shown["manifest"]["description"] == "about zebrafinch" and shown["id"] == label


# ------------------------------------------------------------------ what happens to them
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
        await ann.wardroom.change("POST", f"/api/apps/{label}/people", {"who": "Bob"})
        await ann.wardroom.change("PUT", f"/api/namespaces/{ns}/members/{bob.id}", {})
        assert (await bob.open(label))[0] == 200
        await ann.wardroom.change("DELETE", f"/api/namespaces/{ns}/members/{bob.id}")
        await gone(it, bob, label)


@sync
async def test_what_a_disabled_person_had_for_themselves_rests(tmp_path):
    async with place(tmp_path) as it:
        ann, bob, root = await it.come(ANN), await it.come(BOB), await it.come(ROOT)
        hers, ours = await it.app(ann, "hers"), await it.app(ann, "ours", namespace=await it.team(bob, ann))
        await ann.wardroom.change("POST", f"/api/apps/{hers}/people", {"who": "Bob"})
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
