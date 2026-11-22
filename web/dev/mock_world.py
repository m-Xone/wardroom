"""In-memory world + SSE fan-out for the Wardroom mock server (dev only)."""
import copy
import json
import time

from mock_data import APPS, FILES, MEMORY, SETTINGS, nid, now

ZERO = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0}


class World:
    def __init__(self):
        self.threads, self.messages, self.agents, self.missions = {}, {}, {}, {}
        self.tasks, self.bus, self.sandboxes, self.memory, self.schedules = {}, {}, {}, {}, {}
        self.transcripts = {}          # agent_id -> [TranscriptItem]
        self.files = {}                # thread_id -> {path: text|None}
        self.settings = copy.deepcopy(SETTINGS)
        self.apps = {}
        self.subs = set()
        self.event_id = 0
        self.log = []                  # persisted envelopes for Last-Event-ID replay
        self.started = time.time()
        self.mission_jobs = {}         # mission_id -> asyncio.Task

    # ---- events ----
    def emit(self, type_, data, thread_id=None, agent_id=None, ephemeral=False):
        env = {"id": None, "ts": now(), "thread_id": thread_id, "agent_id": agent_id, "type": type_, "data": data}
        if not ephemeral:
            self.event_id += 1
            env["id"] = self.event_id
            self.log.append(env)
            del self.log[:-3000]
        for q in list(self.subs):
            q.put_nowait(env)

    @staticmethod
    def frame(env):
        head = f"id: {env['id']}\n" if env["id"] is not None else ""
        return f"{head}event: {env['type']}\ndata: {json.dumps(env)}\n\n".encode()

    # ---- views ----
    def thread_view(self, t):
        agents = [a for a in self.agents.values() if a["thread_id"] == t["id"]]
        active = [a for a in agents if a["status"] in ("running", "queued")]
        open_m = [m for m in self.missions.values() if m["thread_id"] == t["id"] and m["status"] in ("queued", "running")]
        msgs = self.messages.get(t["id"], [])
        last = next((m for m in reversed(msgs) if m["role"] != "notice"), None)
        out = dict(t)
        out.update(state="working" if active else ("waiting" if open_m else "idle"), open_missions=len(open_m),
                   active_agents=len([a for a in agents if a["status"] in ("running", "queued", "waiting")]),
                   last_message={"role": last["role"], "preview": last["content"][:160], "created_at": last["created_at"]} if last else None)
        return out

    def touch_thread(self, tid):
        t = self.threads.get(tid)
        if t:
            t["updated_at"] = now()
            self.emit("thread.updated", {"thread": self.thread_view(t)}, tid)

    def mission_view(self, m):
        ts = [t for t in self.tasks.values() if t["mission_id"] == m["id"]]
        out = dict(m)
        out["counts"] = {"tasks": len(ts), "done": sum(t["status"] == "done" for t in ts),
                         "running": sum(t["status"] == "running" for t in ts), "failed": sum(t["status"] == "failed" for t in ts)}
        return out

    def usage(self, agents):
        u = dict(ZERO, requests=0)
        for a in agents:
            for k in ZERO:
                u[k] += a["usage"][k]
            u["requests"] += a["turns"]
        u["cost_usd"] = round(u["cost_usd"], 4)
        return u

    # ---- mutations ----
    def new_thread(self, title="New thread"):
        tid = nid("th")
        lead = self.new_agent(tid, "lead", "Lead", emit=False)
        t = {"id": tid, "title": title, "created_at": now(), "updated_at": now(), "archived": False, "lead_agent_id": lead["id"],
             "settings": {"model": self.settings["defaults"]["lead_model"], "effort": self.settings["defaults"]["lead_effort"],
                          "verbosity": "normal", "tone": "", "instructions": ""}, "unread": 0}
        self.threads[tid] = t
        self.messages[tid], self.bus[tid] = [], []
        self.files[tid] = dict(FILES)
        self.emit("thread.created", {"thread": self.thread_view(t)}, tid)
        self.emit("agent.created", {"agent": lead}, tid, lead["id"])
        return t

    def new_agent(self, tid, role, name, mission_id=None, emit=True):
        d = self.settings["defaults"]
        a = {"id": nid("ag"), "thread_id": tid, "mission_id": mission_id, "task_id": None, "role": role, "name": name,
             "model": d["role_models"].get(role, d["lead_model"] if role == "lead" else d["crew_model"]),
             "effort": d["lead_effort"] if role == "lead" else d["crew_effort"], "status": "idle", "activity": "",
             "pending_inbox": 0, "turns": 0, "created_at": now(), "last_active_at": now(), "usage": dict(ZERO), "error": None}
        self.agents[a["id"]] = a
        self.transcripts[a["id"]] = []
        if emit:
            self.emit("agent.created", {"agent": a}, tid, a["id"])
        return a

    def set_agent(self, a, **kw):
        a.update(kw)
        a["last_active_at"] = now()
        self.emit("agent.updated", {"agent": a}, a["thread_id"], a["id"])
        self.touch_thread(a["thread_id"])

    def add_message(self, tid, role, content, agent_id=None, meta=None):
        msgs = self.messages[tid]
        m = {"id": nid("msg"), "thread_id": tid, "seq": len(msgs) + 1, "role": role, "agent_id": agent_id,
             "content": content, "created_at": now(), "meta": meta or {}}
        msgs.append(m)
        if role != "user":
            self.threads[tid]["unread"] += 1
        self.emit("message.created", {"message": m}, tid, agent_id)
        self.touch_thread(tid)
        return m

    def add_step(self, a, role, blocks):
        tr = self.transcripts[a["id"]]
        item = {"seq": len(tr) + 1, "role": role, "created_at": now(), "blocks": blocks}
        tr.append(item)
        self.emit("agent.step", {"agent_id": a["id"], "item": item}, a["thread_id"], a["id"])
        return item

    def new_task(self, tid, **kw):
        t = {"id": nid("tk"), "thread_id": tid, "mission_id": None, "key": "", "kind": "work", "title": "", "description": "",
             "role": None, "status": "ready", "assignee_agent_id": None, "depends_on": [], "review_of": None, "reviewers": [],
             "attempt": 1, "result": None, "created_by": "user", "created_at": now(), "updated_at": now()}
        t.update(kw)
        self.tasks[t["id"]] = t
        self.emit("task.created", {"task": t}, tid)
        return t

    def set_task(self, t, **kw):
        t.update(kw)
        t["updated_at"] = now()
        self.emit("task.updated", {"task": t}, t["thread_id"])
        if t["mission_id"] in self.missions:
            self.emit("mission.updated", {"mission": self.mission_view(self.missions[t["mission_id"]])}, t["thread_id"])

    def add_bus(self, tid, mission_id, frm, to, to_name, body):
        m = {"id": nid("bm"), "thread_id": tid, "mission_id": mission_id, "from_agent_id": frm["id"], "from_name": frm["name"],
             "to": to, "to_name": to_name, "body": body, "created_at": now()}
        self.bus[tid].append(m)
        self.emit("bus.message", {"message": m}, tid, frm["id"])

    def new_memory(self, body, source="user"):
        m = {"id": nid("me"), "kind": "memory", "scope": "global", "thread_id": None, "title": "", "content": "", "tags": [],
             "pinned": False, "source": source, "created_at": now(), "updated_at": now()}
        m.update({k: v for k, v in body.items() if k in m and k not in ("id", "source")})
        m["source"] = body.get("source", source)
        self.memory[m["id"]] = m
        self.emit("memory.changed", {"op": "created", "memory": m, "id": m["id"]})
        return m

    def app_view(self, name):
        a = self.apps[name]
        return {"name": name, "kind": a["kind"], "url": f"http://{name}.localhost:7800/", "status": a["status"],
                "status_detail": a["status_detail"], "release": a["release"],
                "releases": [{"n": n, "created_at": now(-86400 * (a["top"] - n + 1)), "note": "initial" if n == 1 else ""}
                             for n in range(a["top"], 0, -1)],
                "manifest": {"kind": a["kind"], "start": "node server.js", "install": "npm ci", "port": 3000, "env": {},
                             "spa": False, "description": a["description"], "thread_id": a["thread_id"]},
                "created_at": now(-86400 * 9), "updated_at": a["updated_at"]}

    def seed(self):
        for m in MEMORY:
            self.new_memory(m, m["source"])
        t1 = self.new_thread("Kyoto trip planner")
        t2 = self.new_thread("Weekly reading list")
        t3 = self.new_thread("Old tax questions")
        t3["archived"] = True
        self.add_message(t2["id"], "user", "Summarise my saved articles every Friday.")
        self.add_message(t2["id"], "agent", "Will do. I scheduled a **weekly wake-up** for Friday 09:00.", t2["lead_agent_id"])
        self.add_message(t3["id"], "user", "What was the deadline again?")
        self.add_message(t1["id"], "user", "Plan a 5-day Kyoto trip for late November and build me a little web app for it.")
        self.add_message(t1["id"], "agent", "On it. I am opening a mission so a crew can research, build and deploy it.\n\n"
                         "| Step | Who |\n|---|---|\n| Research | Researcher |\n| Build | Engineer |\n", t1["lead_agent_id"])
        self.add_message(t1["id"], "notice", "Model changed", meta={"kind": "settings_changed", "changes": {"model": "claude-opus-5-5"}})
        for tid in (t1["id"], t2["id"], t3["id"]):
            self.threads[tid]["unread"] = 0
        self.threads[t2["id"]]["unread"] = 1
        self.new_task(t1["id"], kind="todo", title="Book flights to KIX", description="Check **Finnair** via Helsinki.")
        self.new_task(t1["id"], kind="todo", title="Renew passport", status="running")
        self.new_task(t1["id"], kind="todo", title="Pick travel dates", status="done", created_by=t1["lead_agent_id"])
        self.new_memory({"kind": "memory", "scope": "thread", "thread_id": t1["id"], "title": "Travel dates",
                         "content": "Nov 21 to Nov 26, flexible by one day.", "tags": ["travel"]}, "agent")
        self.new_memory({"kind": "note", "scope": "thread", "thread_id": t1["id"], "title": "Budget ceiling",
                         "content": "Hard ceiling **2,400 EUR** all in.", "tags": ["budget"]})
        for tid, note, every, off in ((t2["id"], "Weekly article summary", 604800, 3 * 86400), (t1["id"], "Check flight prices again", None, 7200)):
            sc = {"id": nid("sc"), "thread_id": tid, "agent_id": self.threads[tid]["lead_agent_id"], "note": note,
                  "next_run_at": now(off), "every_seconds": every, "enabled": True}
            self.schedules[sc["id"]] = sc
        for a in APPS:
            self.apps[a["name"]] = dict(a, top=a["release"], thread_id=t1["id"], updated_at=now(-3600))
        return t1
