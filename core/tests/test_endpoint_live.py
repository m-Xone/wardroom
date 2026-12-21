"""The model endpoint settings as the Messages API sees them, against a local fake of it: where requests go, what
the `model` string is, which headers arrive, that a change takes effect on the next call without a restart, and
that a renamed model is still priced and recorded under its catalogue id. Every credential is an obvious fake.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardroom import models  # noqa: E402
from wardroom.app import App  # noqa: E402
from wardroom.llm import LLMError  # noqa: E402

from helpers_endpoint import (FAKE_HEADER, FAKE_TOKEN, FABLE, HAIKU, OPUS, SONNET, FakeAPI, clean, endpoint_of, make_api,  # noqa: E402
                              make_cfg, patch, req, started)
from test_live_provider import request_for  # noqa: E402
from test_pipeline import agent_messages, until  # noqa: E402


def quiet(*_):
    return None


def sent_credential(headers: dict) -> str:
    # (older SDKs send a key as x-api-key, current ones as a bearer value)
    return headers.get("x-api-key") or headers.get("authorization", "").removeprefix("Bearer ")


def live_app(tmp_path, monkeypatch) -> App:
    clean(monkeypatch, tmp_path)
    return App(make_cfg(tmp_path, "live"))


def test_a_stored_base_url_is_where_requests_go_and_a_change_rebuilds_the_client(tmp_path, monkeypatch):
    app = live_app(tmp_path, monkeypatch)

    async def main():
        async with FakeAPI() as first, FakeAPI() as second:
            app.apply_global_settings({"endpoint": {"base_url": first.url, "env": {"ANTHROPIC_API_KEY": "test-key"}}})
            assert "ANTHROPIC_BASE_URL" not in os.environ              # the stored URL is used, not a variable
            await app.provider.complete(request_for(), quiet)
            assert len(first.seen) == 1 and sent_credential(first.seen[0][1]) == "test-key" and not second.seen
            client = app.provider._client
            await app.provider.complete(request_for(), quiet)
            assert app.provider._client is client and len(first.seen) == 2          # nothing changed: the same client

            # Changed (to the same API behind a path prefix on another server): the very next call goes there.
            app.apply_global_settings({"endpoint": {"base_url": second.url + "/gw/"}})
            await app.provider.complete(request_for(), quiet)
            assert len(second.seen) == 1 and len(first.seen) == 2 and app.provider._client is not client
            assert str(app.provider._client.base_url).rstrip("/") == second.url + "/gw"
            # A change that is not the base URL rebuilds it too: the SDK reads variables when a client is made.
            client = app.provider._client
            app.apply_global_settings({"endpoint": {"env": {"ANTHROPIC_API_KEY": "test-key-two"}}})
            await app.provider.complete(request_for(), quiet)
            assert app.provider._client is not client and sent_credential(second.seen[-1][1]) == "test-key-two"
            # A request that changes nothing does not.
            client, version = app.provider._client, app.endpoint.version
            app.apply_global_settings({"endpoint": {"base_url": second.url + "/gw", "env": {"ANTHROPIC_API_KEY": "test-key-two"}}})
            await app.provider.complete(request_for(), quiet)
            assert app.provider._client is client and app.endpoint.version == version
            # Cleared: back to the SDK's default address (no request is made to it here).
            app.apply_global_settings({"endpoint": {"base_url": ""}})
            assert str(app.provider._get_client().base_url).rstrip("/") == "https://api.anthropic.com"
    asyncio.run(main())


def test_the_wire_model_is_the_override_and_the_fallback_variable_comes_second(tmp_path, monkeypatch):
    app = live_app(tmp_path, monkeypatch)
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "sonnet-of-the-process")       # what the service was started with
    monkeypatch.setenv("ANTHROPIC_DEFAULT_FABLE_MODEL", "not a model name")
    e = app.endpoint

    async def main():
        async with FakeAPI() as fake:
            async def wire(model: str) -> str:
                await app.provider.complete(request_for(model), quiet)
                return fake.seen[-1][0]["model"]

            app.apply_global_settings({"endpoint": {"base_url": fake.url, "env": {"ANTHROPIC_API_KEY": "test-key"}}})
            assert await wire(OPUS) == OPUS                                      # nothing set: the catalogue id
            assert await wire(SONNET) == "sonnet-of-the-process"                 # the variable, from the process
            assert await wire(FABLE) == FABLE                                    # a value that is not a model name is ignored
            app.apply_global_settings({"endpoint": {"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "sonnet-of-a-variable"}}})
            assert await wire(SONNET) == "sonnet-of-a-variable"                  # the variable, stored here: above the process
            assert e.describe()["model_name_sources"][SONNET] == "variable" and e.describe()["model_names"][SONNET] == ""
            app.apply_global_settings({"endpoint": {"model_names": {SONNET: "sonnet-of-the-field", OPUS: "my-opus", HAIKU: "my-haiku"}}})
            assert await wire(SONNET) == "sonnet-of-the-field"                   # the Settings field: above both
            assert e.describe()["effective_model_names"] == {OPUS: "my-opus", SONNET: "sonnet-of-the-field", HAIKU: "my-haiku", FABLE: FABLE}
            assert e.describe()["model_name_sources"] == {OPUS: "settings", SONNET: "settings", HAIKU: "settings", FABLE: "catalogue"}

            # Only the `model` string changes. Feature negotiation still goes by the catalogue id: Haiku takes no
            # server-side fallbacks, Opus does, whatever they are called at the endpoint.
            assert await wire(HAIKU) == "my-haiku" and "fallbacks" not in fake.seen[-1][0]
            assert await wire(OPUS) == "my-opus" and fake.seen[-1][0]["fallbacks"] == "default"
            assert "compact-2026-09-04" in fake.seen[-1][1]["anthropic-beta"] and fake.seen[-1][0]["output_config"] == {"effort": "high"}

            app.apply_global_settings({"endpoint": {"model_names": {SONNET: ""}}})
            assert await wire(SONNET) == "sonnet-of-a-variable"                  # field cleared: the variable again
            app.apply_global_settings({"endpoint": {"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": None}}})
            assert await wire(SONNET) == "sonnet-of-the-process"                 # variable removed: the process's own
            assert os.environ["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "sonnet-of-the-process"
    asyncio.run(main())


def test_custom_headers_and_named_variables_reach_the_api(tmp_path, monkeypatch):
    app = live_app(tmp_path, monkeypatch)

    async def main():
        async with FakeAPI() as fake:
            # A credential given as a named variable: the SDK finds it in the process environment.
            app.apply_global_settings({"endpoint": {"base_url": fake.url, "env": {
                "ANTHROPIC_AUTH_TOKEN": FAKE_TOKEN, "ANTHROPIC_CUSTOM_HEADERS": f"X-Team: blue\nX-Gateway-Key: {FAKE_HEADER}"}}})
            await app.provider.complete(request_for(), quiet)
            headers = fake.seen[-1][1]
            assert headers["authorization"] == f"Bearer {FAKE_TOKEN}" and "oauth-2025-04-20" in headers["anthropic-beta"]
            assert headers["x-team"] == "blue" and headers["x-gateway-key"] == FAKE_HEADER
            assert "compact-2026-09-04" in headers["anthropic-beta"] and headers["anthropic-version"]     # the SDK's own are intact
            # Replaced: the old header is gone, the new one arrives.
            app.apply_global_settings({"endpoint": {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Team: green"}}})
            await app.provider.complete(request_for(), quiet)
            assert fake.seen[-1][1]["x-team"] == "green" and "x-gateway-key" not in fake.seen[-1][1]
            # Removed: no extra header at all.
            app.apply_global_settings({"endpoint": {"env": {"ANTHROPIC_CUSTOM_HEADERS": None}}})
            await app.provider.complete(request_for(), quiet)
            assert "x-team" not in fake.seen[-1][1] and "ANTHROPIC_CUSTOM_HEADERS" not in os.environ
            # A header the SDK owns is refused when it is set, so it can never be sent.
            for name in ("Authorization", "x-api-key", "anthropic-version", "anthropic-beta", "Host", "Content-Length"):
                try:
                    app.apply_global_settings({"endpoint": {"env": {"ANTHROPIC_CUSTOM_HEADERS": f"{name}: fake"}}})
                    raise AssertionError(f"{name} was accepted")
                except ValueError as e:
                    assert name in str(e) and "SDK" in str(e)
            # The credential variable removed: nothing usable is left, and no request is attempted.
            app.apply_global_settings({"endpoint": {"env": {"ANTHROPIC_AUTH_TOKEN": None}}})
            count = len(fake.seen)
            try:
                await app.provider.complete(request_for(), quiet)
                raise AssertionError("expected LLMError")
            except LLMError as e:
                assert e.kind == "auth" and len(fake.seen) == count
    asyncio.run(main())


def test_the_credential_description_says_where_it_is_sent(tmp_path, monkeypatch):
    api, app = make_api(tmp_path, monkeypatch, mode="live")
    key = lambda: req(api, "GET", "/api/settings")[1]["llm"]["api_key"]      # noqa: E731
    assert key()["present"] is False and "sent to" not in key()["detail"]
    assert patch(api, {"env": {"ANTHROPIC_API_KEY": "test-key"}})[0] == 200
    info = key()
    assert (info["present"], info["source"], info["kind"]) == (True, "env", "api_key")
    assert "set in Settings" in info["detail"] and "sent to" not in info["detail"]            # Anthropic's own API: nothing to add
    assert patch(api, {"base_url": "https://gateway.example.com:8443/fake-prefix/v1"})[0] == 200
    detail = key()["detail"]
    assert detail.endswith("This credential and every conversation are sent to gateway.example.com:8443.")
    assert "fake-prefix" not in detail and "test-key" not in detail and "https://" not in detail      # the host, nothing else
    # A saved key is described the same way.
    assert req(api, "PUT", "/api/settings/api-key", {"key": "test-key-saved"})[0] == 200
    assert key()["detail"] == "API key saved in Wardroom. This credential and every conversation are sent to gateway.example.com:8443."
    assert patch(api, {"base_url": ""})[0] == 200 and key()["detail"] == "API key saved in Wardroom"
    # An address the service was started with is reported too: it is where things go.
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://started-with.example.com/v1/")
    e = endpoint_of(api)
    assert (e["effective_base_url"], e["base_url_source"], e["base_url"]) == ("https://started-with.example.com/v1", "environment", "")
    assert key()["detail"].endswith("are sent to started-with.example.com.")
    assert patch(api, {"base_url": "https://gateway.example.com"})[0] == 200                  # the Settings field is above it
    assert endpoint_of(api)["base_url_source"] == "settings" and key()["detail"].endswith("are sent to gateway.example.com.")
    assert app.provider._get_client().base_url.host == "gateway.example.com"


def test_error_text_does_not_carry_the_address(tmp_path, monkeypatch):
    app = live_app(tmp_path, monkeypatch)

    async def main():
        async with FakeAPI(status=401) as fake:
            app.apply_global_settings({"endpoint": {"base_url": fake.url, "model_names": {OPUS: "my-opus-deployment"},
                                                    "env": {"ANTHROPIC_API_KEY": "test-key"}}})
            try:
                await app.provider.complete(request_for(), quiet)
                raise AssertionError("expected LLMError")
            except LLMError as e:
                # It ends up on the agent and in its thread: it points at Settings, and repeats none of them.
                assert e.kind == "auth" and "custom endpoint" in str(e) and "Model endpoint and environment" in str(e)
                assert fake.url not in str(e) and fake.url.split("//")[1] not in str(e)
                assert "my-opus-deployment" not in str(e) and "test-key" not in str(e)
    asyncio.run(main())


# ---------------------------------------------------------------------------------------------- with the runtime

async def lead_replies(app: App, thread_id: str, count: int = 1) -> dict:
    await until(lambda: len(agent_messages(app, thread_id)) >= count, what="the lead's reply")
    lead_id = app.store.thread_row(thread_id)["lead_agent_id"]
    await until(lambda: app.store.agent_row(lead_id)["status"] == "idle", what="the lead to rest")
    return app.store.agent_obj(lead_id)


def test_a_renamed_model_is_priced_and_recorded_under_its_catalogue_id(tmp_path, monkeypatch):
    async def scenario(app: App):
        async with FakeAPI(reply_model="what-the-gateway-reports") as fake:
            app.apply_global_settings({"endpoint": {"base_url": fake.url, "model_names": {OPUS: "my-opus-deployment"},
                                                    "env": {"ANTHROPIC_API_KEY": "test-key"}}})
            thread = app.store.create_thread("Chat")
            app.post_user_message(thread["id"], "hello")
            lead = await lead_replies(app, thread["id"])
            assert fake.models == ["my-opus-deployment"] and agent_messages(app, thread["id"]) == ["Hello from the fake API."]

            # On the wire it is the override. Everywhere else it is the catalogue id, at the catalogue's price.
            price = models.cost_usd(OPUS, {"input_tokens": 1000, "output_tokens": 200})
            assert price == 0.008
            assert lead["model"] == OPUS and lead["usage"]["cost_usd"] == price and lead["usage"]["input_tokens"] == 1000
            assert app.store.thread_obj(thread["id"])["settings"]["model"] == OPUS
            rows = app.db.all("SELECT model, cost_usd, input_tokens, output_tokens FROM usage_log")
            assert rows == [{"model": OPUS, "cost_usd": price, "input_tokens": 1000, "output_tokens": 200}]
            assert app.store.usage_sum(thread["id"])["cost_usd"] == price
            for table in ("transcript", "messages", "events", "agents", "threads", "usage_log", "inbox"):
                dump = json.dumps(app.db.all(f"SELECT * FROM {table}"))
                assert "my-opus-deployment" not in dump and "what-the-gateway-reports" not in dump, table

            # A name the catalogue has prices for (a refusal fallback served by another model) is priced as that
            # model, as before.
            fake.reply_model = "claude-opus-5"
            app.post_user_message(thread["id"], "and again")
            lead = await lead_replies(app, thread["id"], 2)
            rows = app.db.all("SELECT model, cost_usd FROM usage_log ORDER BY id")
            older = models.cost_usd("claude-opus-5", {"input_tokens": 1000, "output_tokens": 200})
            assert [r["model"] for r in rows] == [OPUS, "claude-opus-5"] and rows[1]["cost_usd"] == older != price
            assert fake.models == ["my-opus-deployment"] * 2 and lead["usage"]["cost_usd"] == round(price + older, 6)
    started(tmp_path, monkeypatch, scenario)


def test_billing_id_keeps_known_names_and_falls_back_to_the_requested_model():
    assert models.billing_id("claude-opus-5-5", SONNET) == "claude-opus-5-5"      # another catalogue model answered
    assert models.billing_id("claude-sonnet-5", OPUS) == "claude-sonnet-5"        # price-only, known
    for reported in ("my-opus-deployment", "claude-opus-5-5-20260801", "", None):
        assert models.billing_id(reported, OPUS) == OPUS
    assert models.cost_usd(models.billing_id("my-opus-deployment", OPUS), {"input_tokens": 1_000_000}) == 4.0


def test_agents_stopped_on_an_auth_error_are_given_another_go_after_a_change(tmp_path, monkeypatch):
    async def scenario(app: App):
        async with FakeAPI(status=401) as refusing, FakeAPI() as working:
            thread = app.store.create_thread("Chat")
            lead_id = thread["lead_agent_id"]
            app.post_user_message(thread["id"], "hello")
            # 1. Nothing to sign in with: the lead stops, without a request having been made.
            await until(lambda: app.store.agent_row(lead_id)["status"] == "error", what="the lead to stop")
            assert "No usable Claude credentials" in app.store.agent_row(lead_id)["error"] and not refusing.seen
            # 2. A credential and an endpoint that refuses it: it tries again at once, and stops again.
            app.apply_global_settings({"endpoint": {"base_url": refusing.url, "env": {"ANTHROPIC_API_KEY": "test-key"}}})
            await until(lambda: refusing.seen and app.store.agent_row(lead_id)["status"] == "error", what="the refused call")
            assert "refused the credential" in app.store.agent_row(lead_id)["error"] and not agent_messages(app, thread["id"])
            # 3. The endpoint fixed: another go, on the new address, with no restart.
            app.apply_global_settings({"endpoint": {"base_url": working.url}})
            await lead_replies(app, thread["id"])
            assert working.seen and app.store.agent_row(lead_id)["error"] is None
            # A request that changes nothing wakes nobody.
            turns = app.store.agent_row(lead_id)["turns"]
            app.apply_global_settings({"endpoint": {"base_url": working.url}})
            await asyncio.sleep(0.4)
            assert app.store.agent_row(lead_id)["turns"] == turns
    started(tmp_path, monkeypatch, scenario)


def test_start_up_applies_stored_variables_before_the_first_model_call(tmp_path, monkeypatch):
    clean(monkeypatch, tmp_path)

    async def main():
        async with FakeAPI() as fake:
            before = App(make_cfg(tmp_path, "live"))
            before.apply_global_settings({"endpoint": {"base_url": fake.url, "model_names": {OPUS: "my-opus"}, "env": {
                "ANTHROPIC_AUTH_TOKEN": FAKE_TOKEN, "ANTHROPIC_CUSTOM_HEADERS": f"X-Gateway-Key: {FAKE_HEADER}"}}})
            before.endpoint.close()                         # the service stops; nothing of it is left in the process
            assert "ANTHROPIC_AUTH_TOKEN" not in os.environ and "ANTHROPIC_CUSTOM_HEADERS" not in os.environ

            app = App(make_cfg(tmp_path, "live"))           # a restart on the same data folder
            await app.start()
            try:
                thread = app.store.create_thread("Chat")
                app.post_user_message(thread["id"], "hello")
                await lead_replies(app, thread["id"])
                body, headers = fake.seen[0]                # the very first call already has all of it
                assert headers["authorization"] == f"Bearer {FAKE_TOKEN}" and headers["x-gateway-key"] == FAKE_HEADER
                assert body["model"] == "my-opus"
            finally:
                await app.stop()
            assert "ANTHROPIC_AUTH_TOKEN" not in os.environ          # stopping takes the overrides back out
    asyncio.run(main())
