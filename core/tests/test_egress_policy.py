"""The egress policy on the core's side: validating what the user sets, the settings and thread API, tailing the
proxy's decision log into the database, and the endpoints the UI reads. (The proxy itself: test_egress_proxy.py;
how sandboxes are wired to it: test_sandbox_tiers.py.)
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import egress as egress_module, sandbox as sandbox_module, sandbox_detect  # noqa: E402
from wardroom.api import create_app  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.egress import DEFAULT_ALLOW, Egress, host_listed, validate_domains, validate_ports  # noqa: E402
from wardroom.db import LOCAL  # noqa: E402

from test_sandbox_tiers import DESKTOP, GVISOR, FakeEngine, make_app, make_cfg, policy_file  # noqa: E402

# ---------------------------------------------------------------------------------------------- validation

INVALID_HOSTS = ["https://example.com", "example.com/path", "example.com:443", "user@example.com", "*.com", "*", "*.",
                 "*.*.example.com", "foo.*.com", "exa mple.com", "localhost", "com", "-bad.example.com", "bad-.example.com",
                 "a..b.com", ".example.com", "example.123", "bücher.example", "a" * 64 + ".com", "example.com..",
                 "10.0.0.1", "127.0.0.1", "169.254.169.254", "192.168.1.10", "100.64.0.1", "::1", "fd00:ec2::254", "0.0.0.0"]


def test_domains_are_normalised():
    assert validate_domains(["Example.COM", " pypi.org ", "*.Corp.Test", "example.com", "a-b.c0.io", "xn--bcher-kva.example",
                             "trailing.example.", "", "93.184.216.34", "[2606:4700:4700::1111]"]) == \
        ["example.com", "pypi.org", "*.corp.test", "a-b.c0.io", "xn--bcher-kva.example", "trailing.example",
         "93.184.216.34", "2606:4700:4700::1111"]
    assert validate_domains([]) == []
    assert len(validate_domains([f"h{i}.example.com" for i in range(200)])) == 200


@pytest.mark.parametrize("bad", INVALID_HOSTS)
def test_invalid_hosts_are_rejected(bad):
    with pytest.raises(ValueError):
        validate_domains(["ok.example.com", bad])


def test_domain_and_port_lists_must_be_well_formed():
    for bad in ("example.com", None, {"a": 1}, [1], [None], [["example.com"]], [f"h{i}.example.com" for i in range(201)]):
        with pytest.raises(ValueError):
            validate_domains(bad)
    assert validate_ports([443, 80, 443]) == [80, 443] and validate_ports([1, 65535]) == [1, 65535]
    assert len(validate_ports(list(range(1, 21)))) == 20
    for bad in ([], [0], [65536], [-1], ["80"], [True], [80.0], "80", None, list(range(1, 22))):
        with pytest.raises(ValueError):
            validate_ports(bad)


def test_host_listed_is_the_proxys_rule():
    allow = ["example.com", "*.cdn.example"]
    assert host_listed("example.com", allow) and host_listed("a.b.cdn.example", allow) and host_listed("Example.com.", allow)
    assert not host_listed("cdn.example", allow) and not host_listed("evilcdn.example", allow) and not host_listed("x.example.com", allow)


# ---------------------------------------------------------------------------------------------- settings

def test_policy_defaults_follow_the_platform(tmp_path, monkeypatch):
    for name, scenario, host, expect in (
            ("provisioned", GVISOR, "linux", ("public", "public", True, "firewall")),
            ("desktop", DESKTOP, "darwin", ("allowlist", "allowlist", False, "proxy"))):
        tmp = tmp_path / name
        tmp.mkdir()
        app = make_app(tmp, monkeypatch, FakeEngine(tmp, **scenario), host=host)
        info = asyncio.run(app.sandboxes.egress.describe())
        assert set(info) == {"mode", "configured_mode", "default_mode", "direct_available", "defaults", "use_defaults",
                             "allow", "ports", "enforced_by", "detail"}
        assert (info["mode"], info["default_mode"], info["direct_available"], info["enforced_by"]) == expect
        assert (info["configured_mode"], info["defaults"], info["use_defaults"], info["allow"], info["ports"]) == \
            (None, list(DEFAULT_ALLOW), True, [], [80, 443])
        # Either mode can be chosen anywhere; only "public on the firewalled bridge" skips the proxy.
        app.sandboxes.egress.apply({"mode": "allowlist"})
        assert asyncio.run(app.sandboxes.egress.describe())["enforced_by"] == "proxy"
        app.sandboxes.egress.apply({"mode": "public"})
        info = asyncio.run(app.sandboxes.egress.describe())
        assert (info["mode"], info["configured_mode"], info["enforced_by"]) == ("public", "public", expect[3])
        app.sandboxes.egress.apply({"mode": None})
        assert asyncio.run(app.sandboxes.egress.describe())["configured_mode"] is None


def test_a_bad_policy_patch_changes_nothing(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, None)
    egress = app.sandboxes.egress
    egress.apply({"allow": ["Good.example"], "ports": [443]})
    before = egress.settings()
    assert before == {"mode": None, "allow": ["good.example"], "ports": [443], "use_defaults": True}
    for bad in ({"mode": "private"}, {"mode": "off"}, {"mode": ""}, {"allow": ["fine.example", "not a host"]},
                {"allow": "fine.example"}, {"ports": [0]}, {"ports": []}, {"use_defaults": "no"},
                {"ports": [8080], "allow": ["https://x.example"]},        # one bad field: the good one is not stored either
                {"mode": "public", "use_defaults": 0}):
        with pytest.raises(ValueError):
            egress.apply(bad)
        with pytest.raises(ValueError):
            app.apply_global_settings({"egress": bad, "limits": {"max_review_rounds": 9}})
        assert egress.settings() == before and app.store.limits(LOCAL)["max_review_rounds"] != 9
    egress.apply({"something_else": True})          # unknown keys are ignored, like the rest of PATCH /settings
    assert egress.settings() == before


# ---------------------------------------------------------------------------------------------- the decision log

def line(host: str, action: str = "deny", thread_id: str | None = None, ts: str = "2026-11-28T10:00:00.000Z",
         port: int = 443, reason: str = "host not on the allowlist", sandbox_id: str | None = "sb_1") -> str:
    return json.dumps({"ts": ts, "client": "10.87.32.16", "thread_id": thread_id, "sandbox_id": sandbox_id, "host": host,
                       "port": port, "action": action, "reason": reason}) + "\n"


def logged(app: App) -> list[tuple]:
    return [(r["host"], r["action"]) for r in app.db.all("SELECT * FROM egress_log ORDER BY id")]


def events(app: App) -> list[dict]:
    rows = app.db.all("SELECT thread_id, data FROM events WHERE type='egress.event' ORDER BY id")
    return [{"thread_id": r["thread_id"], **json.loads(r["data"])} for r in rows]


def test_the_proxy_log_is_tailed_into_the_database_and_denials_become_events(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, None)
    egress = app.sandboxes.egress
    tid = app.store.create_thread("T")["id"]
    log = egress.log_path
    assert egress.ingest() == 0                                       # no log yet
    log.parent.mkdir(parents=True)
    with open(log, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line("pypi.org", "allow", tid, reason="listed") + line("evil.example", thread_id=tid) + line("evil.example", thread_id=tid)
                 + line("half.example", thread_id=tid)[:40])           # a line the proxy is still writing
    assert egress.ingest() == 3
    rows = app.db.all("SELECT * FROM egress_log ORDER BY id")
    assert rows[1] == {"id": rows[1]["id"], "ts": "2026-11-28T10:00:00.000Z", "thread_id": tid, "sandbox_id": "sb_1",
                       "host": "evil.example", "port": 443, "action": "deny", "reason": "host not on the allowlist"}
    # One event for the denied host (the retry is the same denial), none for the allowed request.
    assert events(app) == [{"thread_id": tid, "sandbox_id": "sb_1", "host": "evil.example", "port": 443, "action": "deny",
                            "reason": "host not on the allowlist", "ts": "2026-11-28T10:00:00.000Z"}]
    assert egress.ingest() == 0 and len(logged(app)) == 3             # nothing new: nothing read twice
    with open(log, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line("half.example", thread_id=tid)[40:] + line("other.example", thread_id=None, sandbox_id=None, reason="unknown client"))
    assert egress.ingest() == 2 and logged(app)[3:] == [("half.example", "deny"), ("other.example", "deny")]
    assert events(app)[-1]["thread_id"] is None and len(events(app)) == 3

    # A restart remembers where it was.
    restarted = Egress(app, app.sandboxes)
    assert restarted.ingest() == 0 and len(logged(app)) == 5

    # Rotation: the unread tail of the old file is read first, then the new file from its start.
    with open(log, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line("last-of-old.example", thread_id=tid))
    log.replace(log.with_name("egress.jsonl.1"))
    log.write_text(line("first-of-new.example", thread_id=tid, ts="2026-11-28T11:00:00.000Z"), encoding="utf-8", newline="\n")
    assert restarted.ingest() == 2 and logged(app)[5:] == [("last-of-old.example", "deny"), ("first-of-new.example", "deny")]
    assert restarted.ingest() == 0

    # Truncation, garbage, and lines about a thread that no longer exists.
    log.write_text(line("after-truncate.example", "allow", tid, ts="2026-11-28T12:00:00.000Z") + "not json\n[]\n"
                   + '{"action":"maybe","host":"x.example"}\n' + line("gone.example", thread_id="th_deleted"),
                   encoding="utf-8", newline="\n")
    assert restarted.ingest() == 1 and logged(app)[-1] == ("after-truncate.example", "allow") and len(logged(app)) == 8


def test_the_log_table_is_capped_and_the_supervisor_tick_drives_the_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(egress_module, "LOG_KEEP", 5)
    app = make_app(tmp_path, monkeypatch, None)
    egress = app.sandboxes.egress
    egress.log_path.parent.mkdir(parents=True)
    egress.log_path.write_text("".join(line(f"h{i}.example") for i in range(12)), encoding="utf-8", newline="\n")
    assert egress.ingest() == 12 and [h for h, _ in logged(app)] == [f"h{i}.example" for i in range(7, 12)]

    async def supervised():
        with open(egress.log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line("from-tick.example"))
        egress._last_tail = 0.0
        app.runtime.step()                                            # the supervisor loop's own step
        assert logged(app)[-1] == ("from-tick.example", "deny")
        with open(egress.log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line("too-soon.example"))
        app.runtime.step()                                            # within the same second: not read again yet
        assert logged(app)[-1] == ("from-tick.example", "deny")
        monkeypatch.setattr(egress, "ingest", lambda: 1 / 0)
        egress._last_tail = 0.0
        egress.tick()                                                 # a failing tail must not take the supervisor down
        await asyncio.sleep(0)
    asyncio.run(supervised())


# ---------------------------------------------------------------------------------------------- the HTTP API

async def call(api, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    """One request straight into the ASGI app (middleware, routing and error handlers included)."""
    path, _, query = path.partition("?")
    payload = json.dumps(body).encode() if body is not None else b""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
             "headers": [(b"host", b"localhost:7700"), (b"content-type", b"application/json"),
                         (b"content-length", str(len(payload)).encode())],
             "client": ("127.0.0.1", 50000), "server": ("localhost", 7700)}
    sent = False
    out = {"status": 0, "body": b""}

    async def receive():
        nonlocal sent
        if sent:
            await asyncio.sleep(3600)
        sent = True
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")

    await api(scope, receive, send)
    return out["status"], json.loads(out["body"] or b"null")


def make_api(tmp: Path, monkeypatch, scenario: dict, host: str):
    real = sandbox_detect.detect

    async def detect_here(cfg, **more):
        return await real(cfg, host=host, which=lambda name: None, **more)

    async def no_stoa():
        return None

    monkeypatch.setattr(sandbox_module, "detect", detect_here)
    api = create_app(make_cfg(tmp, FakeEngine(tmp, **scenario)))
    api.state.core.stoa.health = no_stoa
    return api, api.state.core


def test_settings_and_thread_endpoints(tmp_path, monkeypatch):
    api, core = make_api(tmp_path, monkeypatch, DESKTOP, "darwin")

    async def scenario():
        status, settings = await call(api, "GET", "/api/settings")
        assert status == 200 and settings["sandbox"]["mode"] == "container" and settings["sandbox"]["reduced"] is True
        assert set(settings["sandbox"]) == {"available", "runtime", "image", "detail", "mode", "configured", "engine",
                                            "isolation", "reduced", "improve", "network_modes", "egress", "basic"}
        assert settings["egress"] == {"mode": "allowlist", "configured_mode": None, "default_mode": "allowlist",
                                      "direct_available": False, "defaults": list(DEFAULT_ALLOW), "use_defaults": True,
                                      "allow": [], "ports": [80, 443], "enforced_by": "proxy",
                                      "detail": settings["egress"]["detail"]}
        seen = core.db.val("SELECT COUNT(*) FROM events WHERE type='settings.changed'")
        status, settings = await call(api, "PATCH", "/api/settings", {"egress": {
            "mode": "public", "allow": ["Example.com", "*.Corp.Test"], "ports": [8443, 443], "use_defaults": False}})
        assert status == 200 and settings["egress"]["mode"] == "public" and settings["egress"]["configured_mode"] == "public"
        assert (settings["egress"]["allow"], settings["egress"]["ports"], settings["egress"]["use_defaults"]) == \
            (["example.com", "*.corp.test"], [443, 8443], False)
        assert settings["egress"]["enforced_by"] == "proxy"             # public, but no firewalled bridge here
        assert core.db.val("SELECT COUNT(*) FROM events WHERE type='settings.changed'") == seen + 1
        assert policy_file(core)["default"] == {"mode": "public", "allow": ["example.com", "*.corp.test"]}
        for bad in ({"mode": "anything"}, {"allow": ["http://x"]}, {"ports": [70000]}, {"allow": ["10.0.0.1"]}):
            status, error = await call(api, "PATCH", "/api/settings", {"egress": bad})
            assert status == 400 and error["error"]
        status, settings = await call(api, "PATCH", "/api/settings", {"egress": {"mode": None}})
        assert (settings["egress"]["mode"], settings["egress"]["configured_mode"]) == ("allowlist", None)
        assert settings["egress"]["allow"] == ["example.com", "*.corp.test"]

        _, thread = await call(api, "POST", "/api/threads", {"title": "T"})
        status, thread = await call(api, "PATCH", f"/api/threads/{thread['id']}", {"settings": {"egress_allow": ["API.Thread.Test"], "tone": "dry"}})
        assert status == 200 and thread["settings"]["egress_allow"] == ["api.thread.test"] and thread["settings"]["tone"] == "dry"
        status, error = await call(api, "PATCH", f"/api/threads/{thread['id']}", {"settings": {"egress_allow": ["bad host"], "tone": "wet"}})
        assert status == 400 and "bad host" in error["error"]
        _, thread = await call(api, "GET", f"/api/threads/{thread['id']}")
        assert thread["settings"]["egress_allow"] == ["api.thread.test"] and thread["settings"]["tone"] == "dry"
        assert core.sandboxes.egress.allow_list(thread["id"]) == ["example.com", "*.corp.test", "api.thread.test"]
        status, thread = await call(api, "PATCH", f"/api/threads/{thread['id']}", {"settings": {"egress_allow": []}})
        assert status == 200 and thread["settings"]["egress_allow"] == []
        await asyncio.gather(*core.sandboxes.egress._tasks)
    asyncio.run(scenario())


def test_log_and_blocked_endpoints(tmp_path, monkeypatch):
    api, core = make_api(tmp_path, monkeypatch, DESKTOP, "darwin")
    egress = core.sandboxes.egress

    async def scenario():
        a, b = core.store.create_thread("A")["id"], core.store.create_thread("B")["id"]
        egress.log_path.parent.mkdir(parents=True, exist_ok=True)
        egress.log_path.write_text(
            line("pypi.org", "allow", a, "2026-11-28T10:00:00.000Z", reason="listed")
            + line("evil.example", "deny", a, "2026-11-28T10:00:01.000Z")
            + line("evil.example", "deny", a, "2026-11-28T10:00:02.000Z", port=8443, reason="port not allowed")
            + line("x.cdn.example", "deny", b, "2026-11-28T10:00:03.000Z")
            + line("evil.example", "deny", b, "2026-11-28T10:00:04.000Z"), encoding="utf-8", newline="\n")
        assert egress.ingest() == 5

        status, rows = await call(api, "GET", "/api/egress/log")
        assert status == 200 and [r["ts"][-8:-5] for r in rows] == [":04", ":03", ":02", ":01", ":00"]      # newest first
        assert set(rows[0]) == {"id", "ts", "thread_id", "sandbox_id", "host", "port", "action", "reason"}
        _, rows = await call(api, "GET", f"/api/egress/log?thread_id={a}&action=deny&limit=1")
        assert [(r["host"], r["port"], r["thread_id"]) for r in rows] == [("evil.example", 8443, a)]
        _, rows = await call(api, "GET", "/api/egress/log?action=allow")
        assert [r["host"] for r in rows] == ["pypi.org"]
        status, error = await call(api, "GET", "/api/egress/log?action=maybe")
        assert status == 400 and error["error"]

        status, blocked = await call(api, "GET", "/api/egress/blocked")
        assert status == 200 and blocked == [
            {"host": "evil.example", "count": 3, "last_ts": "2026-11-28T10:00:04.000Z", "port": 443,
             "reason": "host not on the allowlist", "thread_id": b, "sandbox_id": "sb_1", "allowed": False},
            {"host": "x.cdn.example", "count": 1, "last_ts": "2026-11-28T10:00:03.000Z", "port": 443,
             "reason": "host not on the allowlist", "thread_id": b, "sandbox_id": "sb_1", "allowed": False}]
        _, blocked = await call(api, "GET", f"/api/egress/blocked?thread_id={a}")
        assert [(x["host"], x["count"], x["port"], x["reason"]) for x in blocked] == [("evil.example", 2, 8443, "port not allowed")]
        # Once the user allows a host, the list says so (for the thread asked about).
        await call(api, "PATCH", f"/api/threads/{a}", {"settings": {"egress_allow": ["evil.example"]}})
        await call(api, "PATCH", "/api/settings", {"egress": {"allow": ["*.cdn.example"]}})
        _, blocked = await call(api, "GET", f"/api/egress/blocked?thread_id={a}")
        assert blocked[0]["allowed"] is True
        _, blocked = await call(api, "GET", "/api/egress/blocked")
        assert {x["host"]: x["allowed"] for x in blocked} == {"evil.example": False, "x.cdn.example": True}

        # Deleting a thread takes its log with it.
        await core.delete_thread(a)
        assert core.db.val("SELECT COUNT(*) FROM egress_log WHERE thread_id=?", a) == 0
        assert core.db.val("SELECT COUNT(*) FROM egress_log WHERE thread_id=?", b) == 2
        await asyncio.gather(*egress._tasks)
    asyncio.run(scenario())
