"""Throwaway mock of wardroom-core for frontend development (docs/API.md sections 1 and 2).

Run:  .venv-dev/Scripts/python.exe web/dev/mock_server.py [port]     (default 7799)
Serves web/ at / and an in-memory API under /api, with an SSE stream that simulates a mission.
"""
import asyncio
import pathlib
import sys

from aiohttp import web

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from mock_data import now, nid  # noqa: E402
from mock_sim import lead_reply, run_mission  # noqa: E402
from mock_world import World  # noqa: E402

WEB = pathlib.Path(__file__).resolve().parent.parent
routes = web.RouteTableDef()
W: World = None  # type: ignore


def err(status, msg):
    return web.json_response({"error": msg}, status=status)


def need(store, key, what):
    obj = store.get(key)
    if obj is None:
        raise web.HTTPNotFound(text=f'{{"error": "{what} not found"}}', content_type="application/json")
    return obj


OK = {"ok": True}

# ---- threads ----
@routes.get("/api/threads")
async def threads(req):
    arch = req.query.get("archived", "0") == "1"
    ts = [W.thread_view(t) for t in W.threads.values() if t["archived"] == arch]
    return web.json_response(sorted(ts, key=lambda t: t["updated_at"], reverse=True))


@routes.post("/api/threads")
async def create_thread(req):
    body = await req.json()
    msg = (body.get("message") or "").strip()
    t = W.new_thread(body.get("title") or (msg[:48] if msg else "New thread"))
    if msg:
        W.add_message(t["id"], "user", msg)
        asyncio.ensure_future(lead_reply(W, t["id"], msg))
    return web.json_response(W.thread_view(t))


@routes.get("/api/threads/{id}")
async def get_thread(req):
    return web.json_response(W.thread_view(need(W.threads, req.match_info["id"], "Thread")))


@routes.patch("/api/threads/{id}")
async def patch_thread(req):
    t = need(W.threads, req.match_info["id"], "Thread")
    body = await req.json()
    for k in ("title", "archived"):
        if k in body:
            t[k] = body[k]
    if "settings" in body:
        t["settings"].update(body["settings"])
        W.add_message(t["id"], "notice", "Thread settings changed", meta={"kind": "settings_changed", "changes": body["settings"]})
    W.touch_thread(t["id"])
    return web.json_response(W.thread_view(t))


@routes.delete("/api/threads/{id}")
async def delete_thread(req):
    tid = req.match_info["id"]
    need(W.threads, tid, "Thread")
    del W.threads[tid]
    for store in (W.agents, W.missions, W.tasks, W.sandboxes):
        for k in [k for k, v in store.items() if v["thread_id"] == tid]:
            del store[k]
    W.emit("thread.deleted", {"thread_id": tid}, tid)
    return web.json_response(OK)


@routes.get("/api/threads/{id}/messages")
async def messages(req):
    need(W.threads, req.match_info["id"], "Thread")
    after, limit = int(req.query.get("after_seq", 0)), int(req.query.get("limit", 500))
    return web.json_response([m for m in W.messages[req.match_info["id"]] if m["seq"] > after][:limit])


@routes.post("/api/threads/{id}/messages")
async def post_message(req):
    tid = req.match_info["id"]
    need(W.threads, tid, "Thread")
    content = ((await req.json()).get("content") or "").strip()
    if not content:
        return err(400, "content is required")
    if "fail" == content.lower():
        return err(500, "Simulated failure (send any other text)")
    m = W.add_message(tid, "user", content)
    asyncio.ensure_future(lead_reply(W, tid, content))
    return web.json_response(m)


@routes.post("/api/threads/{id}/read")
async def read(req):
    t = need(W.threads, req.match_info["id"], "Thread")
    t["unread"] = 0
    W.emit("thread.updated", {"thread": W.thread_view(t)}, t["id"])
    return web.json_response(OK)


@routes.post("/api/threads/{id}/interrupt")
async def interrupt_thread(req):
    for a in W.agents.values():
        if a["thread_id"] == req.match_info["id"] and a["status"] == "running":
            a["_interrupt"] = True
    return web.json_response(OK)


@routes.get("/api/threads/{id}/todos")
async def todos(req):
    return web.json_response([t for t in W.tasks.values() if t["thread_id"] == req.match_info["id"] and t["kind"] == "todo"])


@routes.post("/api/threads/{id}/todos")
async def add_todo(req):
    body = await req.json()
    return web.json_response(W.new_task(req.match_info["id"], kind="todo", title=body["title"], description=body.get("description", "")))


@routes.patch("/api/tasks/{id}")
async def patch_task(req):
    t = need(W.tasks, req.match_info["id"], "Task")
    body = await req.json()
    W.set_task(t, **{k: body[k] for k in ("title", "description", "status") if k in body})
    return web.json_response(t)


@routes.delete("/api/tasks/{id}")
async def delete_task(req):
    t = need(W.tasks, req.match_info["id"], "Task")
    del W.tasks[t["id"]]
    W.emit("task.deleted", {"task_id": t["id"]}, t["thread_id"])
    return web.json_response(OK)


@routes.get("/api/threads/{id}/schedules")
async def schedules(req):
    return web.json_response([s for s in W.schedules.values() if s["thread_id"] == req.match_info["id"]])


@routes.delete("/api/schedules/{id}")
async def delete_schedule(req):
    s = need(W.schedules, req.match_info["id"], "Schedule")
    del W.schedules[s["id"]]
    W.emit("schedule.changed", {"thread_id": s["thread_id"]}, s["thread_id"])
    return web.json_response(OK)

# ---- activity ----
@routes.get("/api/threads/{id}/activity")
async def thread_activity(req):
    tid = req.match_info["id"]
    t = need(W.threads, tid, "Thread")
    agents = [a for a in W.agents.values() if a["thread_id"] == tid]
    return web.json_response({
        "thread": W.thread_view(t), "agents": agents,
        "missions": [W.mission_view(m) for m in W.missions.values() if m["thread_id"] == tid],
        "tasks": [x for x in W.tasks.values() if x["thread_id"] == tid], "bus": W.bus.get(tid, [])[-300:],
        "sandboxes": [s for s in W.sandboxes.values() if s["thread_id"] == tid], "usage": W.usage(agents)})


@routes.get("/api/activity")
async def activity(req):
    agents = [a for a in W.agents.values() if a["status"] in ("running", "queued", "waiting")]
    return web.json_response({
        "agents": agents, "missions": [W.mission_view(m) for m in W.missions.values() if m["status"] in ("queued", "running")],
        "threads": [{"id": t["id"], "title": t["title"]} for t in W.threads.values()],
        "usage_today": W.usage(W.agents.values()), "queue_depth": sum(a["pending_inbox"] for a in W.agents.values())})


@routes.get("/api/agents/{id}")
async def agent(req):
    return web.json_response(need(W.agents, req.match_info["id"], "Agent"))


@routes.get("/api/agents/{id}/transcript")
async def transcript(req):
    need(W.agents, req.match_info["id"], "Agent")
    items, limit = W.transcripts[req.match_info["id"]], int(req.query.get("limit", 200))
    if "before_seq" in req.query:
        out = [i for i in items if i["seq"] < int(req.query["before_seq"])][-limit:]
    else:
        out = [i for i in items if i["seq"] > int(req.query.get("after_seq", 0))][:limit]
    return web.json_response({"items": out, "last_seq": items[-1]["seq"] if items else 0})


@routes.post("/api/agents/{id}/message")
async def message_agent(req):
    a = need(W.agents, req.match_info["id"], "Agent")
    text = (await req.json()).get("content", "")
    W.add_step(a, "user", [{"type": "inbox", "kind": "user_message", "from": "user", "text": text}])
    W.set_agent(a, pending_inbox=a["pending_inbox"] + 1)
    return web.json_response(OK)


@routes.post("/api/agents/{id}/interrupt")
async def interrupt_agent(req):
    need(W.agents, req.match_info["id"], "Agent")["_interrupt"] = True
    return web.json_response(OK)


@routes.get("/api/missions/{id}")
async def mission(req):
    return web.json_response(W.mission_view(need(W.missions, req.match_info["id"], "Mission")))


@routes.post("/api/missions/{id}/cancel")
async def cancel_mission(req):
    m = need(W.missions, req.match_info["id"], "Mission")
    job = W.mission_jobs.get(m["id"])
    if job and not job.done():
        job.cancel()
        await asyncio.sleep(0.05)
    return web.json_response(W.mission_view(m))


def thread_files(req):
    need(W.threads, req.match_info["id"], "Thread")
    return W.files[req.match_info["id"]], req.query.get("path", "").strip("/")


@routes.get("/api/threads/{id}/files")
async def files(req):
    fs, path = thread_files(req)
    prefix, seen, entries = (path + "/") if path else "", set(), []
    for p, text in fs.items():
        if not p.startswith(prefix):
            continue
        rest = p[len(prefix):]
        name = rest.split("/")[0]
        if name in seen:
            continue
        seen.add(name)
        is_dir = "/" in rest
        entries.append({"name": name, "path": prefix + name, "type": "dir" if is_dir else "file",
                        "size": 0 if is_dir else (2048 if text is None else len(text.encode())), "modified_at": now(-600)})
    return web.json_response({"path": path, "entries": entries})


@routes.get("/api/threads/{id}/files/content")
async def file_content(req):
    fs, path = thread_files(req)
    if path not in fs:
        return err(404, "File not found")
    text = fs[path]
    return web.json_response({"path": path, "size": 2048 if text is None else len(text.encode()), "truncated": False,
                              "binary": text is None, "text": text or ""})


@routes.get("/api/threads/{id}/files/raw")
async def file_raw(req):
    fs, path = thread_files(req)
    if path not in fs:
        return err(404, "File not found")
    ctype = "image/svg+xml" if path.endswith(".svg") else "application/octet-stream" if fs[path] is None else "text/plain"
    return web.Response(body=(fs[path] or "\x00" * 2048).encode(), content_type=ctype)


@routes.post("/api/sandboxes/{id}/{action:stop|destroy}")
async def sandbox_action(req):
    sb = need(W.sandboxes, req.match_info["id"], "Sandbox")
    sb.update(status="stopped" if req.match_info["action"] == "stop" else "destroyed", previews=[])
    W.emit("sandbox.updated", {"sandbox": sb}, sb["thread_id"])
    return web.json_response(sb)

# ---- memory ----
@routes.get("/api/memory")
async def memory(req):
    q = req.query
    items = list(W.memory.values())
    for k in ("kind", "scope", "thread_id"):
        if q.get(k):
            items = [m for m in items if m[k] == q[k]]
    if q.get("q"):
        needle = q["q"].lower()
        items = [m for m in items if needle in (m["title"] + m["content"] + " ".join(m["tags"])).lower()]
    items.sort(key=lambda m: m["updated_at"], reverse=True)
    items.sort(key=lambda m: not m["pinned"])
    return web.json_response(items)


@routes.post("/api/memory")
async def create_memory(req):
    return web.json_response(W.new_memory(await req.json()))


@routes.patch("/api/memory/{id}")
async def patch_memory(req):
    m = need(W.memory, req.match_info["id"], "Memory")
    body = await req.json()
    m.update({k: body[k] for k in ("title", "content", "tags", "pinned", "kind", "scope", "thread_id") if k in body})
    m["updated_at"] = now()
    W.emit("memory.changed", {"op": "updated", "memory": m, "id": m["id"]})
    return web.json_response(m)


@routes.delete("/api/memory/{id}")
async def delete_memory(req):
    m = need(W.memory, req.match_info["id"], "Memory")
    del W.memory[m["id"]]
    W.emit("memory.changed", {"op": "deleted", "id": m["id"]})
    return web.json_response(OK)

# ---- apps ----
@routes.get("/api/apps")
async def apps(req):
    ok = W.settings["stoa"]["available"]
    return web.json_response({"available": ok, "base_url": W.settings["stoa"]["base_url"],
                              "apps": [W.app_view(n) for n in W.apps] if ok else []})


@routes.post("/api/apps/{name}/{action:start|stop|restart|rollback}")
async def app_action(req):
    a = need(W.apps, req.match_info["name"], "App")
    action = req.match_info["action"]
    if action == "rollback":
        body = await req.json() if req.can_read_body else {}
        a["release"] = int(body.get("release") or max(1, a["release"] - 1))
    a.update(status="stopped" if action == "stop" else "running", status_detail="", updated_at=now())
    W.emit("app.changed", {"name": req.match_info["name"]})
    return web.json_response(W.app_view(req.match_info["name"]))


@routes.delete("/api/apps/{name}")
async def delete_app(req):
    need(W.apps, req.match_info["name"], "App")
    del W.apps[req.match_info["name"]]
    W.emit("app.changed", {"name": req.match_info["name"]})
    return web.json_response(OK)


@routes.get("/api/apps/{name}/logs")
async def app_logs(req):
    need(W.apps, req.match_info["name"], "App")
    n = int(req.query.get("tail", 200))
    lines = [f"2026-11-15T12:{i // 60 % 60:02d}:{i % 60:02d}Z GET /api/itinerary 200 {3 + i % 9}ms" for i in range(n)]
    return web.json_response({"text": "\n".join(lines)})

# ---- settings ----
@routes.get("/api/settings")
async def settings(req):
    return web.json_response(W.settings)


@routes.patch("/api/settings")
async def patch_settings(req):
    body = await req.json()
    for k in ("profile", "defaults", "limits"):
        if k in body:
            W.settings[k].update(body[k])
    W.emit("settings.changed", {})
    return web.json_response(W.settings)


@routes.route("*", "/api/settings/api-key")
async def api_key(req):
    present = req.method == "PUT"
    W.settings["llm"]["api_key"] = {"present": present, "source": "file" if present else "none"}
    W.emit("settings.changed", {})
    return web.json_response(W.settings)


@routes.get("/api/health")
async def health(req):
    import time
    return web.json_response({"ok": True, "version": W.settings["version"], "uptime_s": int(time.time() - W.started)})

# ---- SSE ----
@routes.get("/api/events")
async def events(req):
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    await resp.prepare(req)
    q = asyncio.Queue()
    last = req.headers.get("Last-Event-ID") or req.query.get("after")
    if last and last.isdigit():
        for env in W.log:
            if env["id"] > int(last):
                q.put_nowait(env)
    W.subs.add(q)
    try:
        await resp.write(b": connected\n\n")
        while True:
            try:
                env = await asyncio.wait_for(q.get(), 15)
                await resp.write(W.frame(env))
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
        pass
    finally:
        W.subs.discard(q)
    return resp


@routes.get("/")
async def index(req):
    return web.FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


async def loop_missions(app):
    """Keep a mission running so every page has live data to show."""
    global W
    W = World()
    t1 = W.seed()

    async def forever():
        await asyncio.sleep(1.5)
        while True:
            await asyncio.wait([asyncio.ensure_future(run_mission(W, t1["id"], "Kyoto trip planner app"))])
            await asyncio.sleep(25)
    app["sim"] = asyncio.ensure_future(forever())


@web.middleware
async def no_cache(req, handler):
    resp = await handler(req)
    if not req.path.startswith("/api"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def main():
    app = web.Application(middlewares=[no_cache])
    app.on_startup.append(loop_missions)
    app.add_routes(routes)
    app.router.add_static("/", WEB, show_index=False)
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 7799
    print(f"Wardroom mock on http://localhost:{port}/")
    web.run_app(app, host="127.0.0.1", port=port, print=None)


if __name__ == "__main__":
    main()
