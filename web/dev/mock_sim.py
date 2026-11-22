"""Scripted simulation of agent turns and a mission for the Wardroom mock server (dev only)."""
import asyncio
import json
import random

from mock_data import BUS_LINES, CREW, LEAD_REPLY, PLAN, SCRIPTS, nid, now

SPEED = 2.0  # raise to slow the simulation down


async def nap(s):
    await asyncio.sleep(s * SPEED)


async def stream(w, a, index, kind, text, name=None):
    """Emit agent.delta chunks for one live block."""
    i = 0
    while i < len(text):
        n = random.randint(3, 11)
        data = {"agent_id": a["id"], "turn": a["turns"], "index": index, "kind": kind, "text": text[i:i + n]}
        if name:
            data["name"] = name
        w.emit("agent.delta", data, a["thread_id"], a["id"], ephemeral=True)
        i += n
        await nap(0.035)


def bill(w, a, out_chars):
    u = a["usage"]
    u["input_tokens"] += random.randint(900, 4200)
    u["cache_read_tokens"] += random.randint(2000, 9000)
    u["output_tokens"] += max(20, out_chars // 4)
    u["cost_usd"] = round(u["cost_usd"] + random.uniform(0.004, 0.03), 4)


async def sandbox_run(w, a, sb, command, output, exit_code):
    ex = nid("ex")
    w.emit("sandbox.output", {"sandbox_id": sb["id"], "exec_id": ex, "agent_id": a["id"], "command": command, "text": ""},
           a["thread_id"], a["id"], ephemeral=True)
    for line in output.splitlines(keepends=True):
        await nap(0.45)
        w.emit("sandbox.output", {"sandbox_id": sb["id"], "exec_id": ex, "agent_id": a["id"], "text": line},
               a["thread_id"], a["id"], ephemeral=True)
    w.emit("sandbox.output", {"sandbox_id": sb["id"], "exec_id": ex, "agent_id": a["id"], "text": "", "done": True, "exit_code": exit_code},
           a["thread_id"], a["id"], ephemeral=True)
    sb["last_used_at"] = now()
    w.emit("sandbox.updated", {"sandbox": sb}, a["thread_id"])


async def agent_turn(w, a, script, inbox=None, activity="Working", sandbox=None):
    """Run one scripted turn: optional inbox delivery, then think / tool / text steps."""
    a["turns"] += 1
    w.set_agent(a, status="running", activity=activity, pending_inbox=0)
    w.emit("agent.turn_started", {"agent_id": a["id"], "turn": a["turns"]}, a["thread_id"], a["id"])
    if inbox:
        w.add_step(a, "user", [dict(type="inbox", **inbox)])
    final = ""
    stop = "end_turn"
    try:
        for step in script:
            if a.pop("_interrupt", False):
                stop = "interrupted"
                break
            kind = step[0]
            if kind == "think":
                w.set_agent(a, activity="Thinking")
                await stream(w, a, 0, "thinking", step[1])
                w.add_step(a, "assistant", [{"type": "thinking", "text": step[1]}])
            elif kind == "text":
                w.set_agent(a, activity="Writing up")
                await stream(w, a, 0, "text", step[1])
                w.add_step(a, "assistant", [{"type": "text", "text": step[1]}])
                final = step[1]
            elif kind in ("tool", "exec"):
                if kind == "exec":
                    name, inp, result, err = "sandbox_exec", {"command": step[1], "sandbox": "main"}, step[2], step[3] != 0
                else:
                    name, inp, result, err = step[1], step[2], step[3], step[4]
                w.set_agent(a, activity=f"Calling {name}")
                await stream(w, a, 0, "tool_input", json.dumps(inp), name)
                tid = nid("toolu")
                w.add_step(a, "assistant", [{"type": "tool_use", "id": tid, "name": name, "input": inp}])
                if kind == "exec" and sandbox:
                    await sandbox_run(w, a, sandbox, step[1], step[2], step[3])
                else:
                    await nap(0.7)
                w.add_step(a, "user", [{"type": "tool_result", "tool_use_id": tid, "is_error": err, "text": result}])
            elif kind == "server_tool":
                w.set_agent(a, activity=f"Searching: {step[2].get('query', '')}")
                await nap(0.9)
                w.add_step(a, "assistant", [{"type": "server_tool", "name": step[1], "input": step[2]},
                                            {"type": "server_tool_result", "name": step[1], "text": step[3]}])
            bill(w, a, sum(len(str(x)) for x in step[1:]))
            await nap(0.25)
    except asyncio.CancelledError:
        w.emit("agent.turn_finished", {"agent_id": a["id"], "turn": a["turns"], "stop": "interrupted"}, a["thread_id"], a["id"])
        w.set_agent(a, status="idle", activity="", task_id=None)
        raise
    w.emit("agent.turn_finished", {"agent_id": a["id"], "turn": a["turns"], "stop": stop}, a["thread_id"], a["id"])
    w.set_agent(a, status="idle", activity="", task_id=None)
    return final


async def lead_reply(w, tid, user_text):
    lead = w.agents[w.threads[tid]["lead_agent_id"]]
    wants_work = any(k in user_text.lower() for k in ("build", "mission", "research", "deploy", "plan "))
    lead["turns"] += 1
    w.set_agent(lead, status="running", activity="Reading your message")
    w.emit("agent.turn_started", {"agent_id": lead["id"], "turn": lead["turns"]}, tid, lead["id"])
    w.add_step(lead, "user", [{"type": "inbox", "kind": "user_message", "from": "user", "text": user_text}])
    await stream(w, lead, 0, "thinking", "The user wants " + ("real work done, so I should write a work order." if wants_work else "a quick answer."))
    w.set_agent(lead, activity="Writing a reply")
    text = "Understood. I am opening a mission for this now; you can watch the crew in **Mission control**." if wants_work else LEAD_REPLY
    await stream(w, lead, 1, "text", text)
    w.add_step(lead, "assistant", [{"type": "thinking", "text": "Decide between answering and delegating."}, {"type": "text", "text": text}])
    bill(w, lead, len(text))
    w.add_message(tid, "agent", text, lead["id"])
    w.emit("agent.turn_finished", {"agent_id": lead["id"], "turn": lead["turns"], "stop": "end_turn"}, tid, lead["id"])
    w.set_agent(lead, status="idle", activity="")
    if wants_work:
        asyncio.ensure_future(run_mission(w, tid, user_text[:60]))


async def run_mission(w, tid, title="Kyoto trip planner app"):
    director = next((a for a in w.agents.values() if a["thread_id"] == tid and a["role"] == "director"), None) \
        or w.new_agent(tid, "director", "Director")
    m = {"id": nid("mi"), "thread_id": tid, "title": title, "brief": f"## Goal\n\n{title}\n\n- Research first\n- Ship a working app",
         "status": "queued", "director_agent_id": director["id"], "created_at": now(), "started_at": None, "finished_at": None, "report": None}
    w.missions[m["id"]] = m
    w.mission_jobs[m["id"]] = asyncio.current_task()
    w.emit("mission.created", {"mission": w.mission_view(m)}, tid)
    w.add_message(tid, "notice", title, meta={"kind": "mission_started", "mission_id": m["id"]})
    await nap(1.0)
    m.update(status="running", started_at=now())
    w.emit("mission.updated", {"mission": w.mission_view(m)}, tid)
    try:
        await agent_turn(w, director, [("think", "Six tasks. Research and design can run in parallel."),
                                       ("text", "Planning the task graph and staffing a crew of eight.")],
                         inbox={"kind": "mission_kickoff", "from": "lead", "text": m["brief"]}, activity="Planning the mission")
        crew = {}
        for role, name in CREW:
            a = next((x for x in w.agents.values() if x["thread_id"] == tid and x["name"] == name), None) or w.new_agent(tid, role, name, m["id"])
            a["mission_id"] = m["id"]
            crew[role] = a
        by_key = {}
        for key, ttl, role, deps, reviewers in PLAN:
            by_key[key] = w.new_task(tid, mission_id=m["id"], key=key, title=ttl, role=role, reviewers=reviewers,
                                     description=f"**{ttl}**\n\nDeliver a short written result and any files in the workspace.",
                                     depends_on=[by_key[d]["id"] for d in deps], status="blocked" if deps else "ready", created_by=director["id"])
        sb = {"id": nid("sb"), "thread_id": tid, "name": "main", "image": "wardroom-sandbox:latest", "runtime": "runsc", "network": "egress",
              "status": "creating", "created_by": crew["engineer"]["id"], "created_at": now(), "last_used_at": now(), "previews": []}
        w.sandboxes[sb["id"]] = sb
        w.emit("sandbox.updated", {"sandbox": sb}, tid)
        bus = iter(BUS_LINES)

        def chatter():
            line = next(bus, None)
            if line:
                frm = director if line[0] == "director" else crew[line[0]]
                w.add_bus(tid, m["id"], frm, line[1], line[2], line[3])

        async def work(task, review_no=0):
            a = crew[task["role"]]
            w.set_task(task, status="running", assignee_agent_id=a["id"])
            a["task_id"] = task["id"]
            out = await agent_turn(w, a, SCRIPTS.get(task["role"], SCRIPTS["planner"]), sandbox=sb,
                                   inbox={"kind": "task_assignment", "from": "director", "text": f"{task['key']}: {task['title']}"},
                                   activity=f"Working on {task['key']}")
            chatter()
            for r in task["reviewers"]:
                rv = w.new_task(tid, mission_id=m["id"], key=f"R{task['key'][1:]}", kind="review", role=r, review_of=task["id"],
                                title=f"Review {task['key']}: {task['title']}", status="ready", created_by=director["id"])
                w.set_task(task, status="review")
                ra = crew[r]
                w.set_task(rv, status="running", assignee_agent_id=ra["id"])
                ra["task_id"] = rv["id"]
                verdict = await agent_turn(w, ra, SCRIPTS[r], activity=f"Reviewing {task['key']}",
                                           inbox={"kind": "task_assignment", "from": "director", "text": rv["title"]})
                w.set_task(rv, status="done", result=verdict)
                chatter()
            w.set_task(task, status="done", result=out or "Done.")
            for t in by_key.values():
                if t["status"] == "blocked" and all(w.tasks[d]["status"] == "done" for d in t["depends_on"]):
                    w.set_task(t, status="ready")

        sb.update(status="running", previews=[{"port": 3000, "url": "http://p-ab12cd.localhost:7800/"}])
        w.emit("sandbox.updated", {"sandbox": sb}, tid)
        chatter()
        await asyncio.gather(work(by_key["T1"]), work(by_key["T2"]))
        await asyncio.gather(work(by_key["T3"]), work(by_key["T4"]), work(by_key["T5"]))
        await work(by_key["T6"])
        w.apps["trip-planner"].update(release=w.apps["trip-planner"]["top"] + 1, top=w.apps["trip-planner"]["top"] + 1, updated_at=now(), status="running")
        w.emit("app.changed", {"name": "trip-planner"})
        m.update(status="done", finished_at=now(), report="## Report\n\nAll **6 tasks** done. App is live at "
                 "[trip-planner](http://trip-planner.localhost:7800/).\n\n- Itinerary: 5 days\n- Budget: 1,980 EUR")
    except asyncio.CancelledError:
        m.update(status="cancelled", finished_at=now())
        for t in w.tasks.values():
            if t["mission_id"] == m["id"] and t["status"] not in ("done", "failed"):
                w.set_task(t, status="cancelled")
    w.emit("mission.updated", {"mission": w.mission_view(m)}, tid)
    w.add_message(tid, "notice", m["title"], meta={"kind": "mission_finished", "mission_id": m["id"], "status": m["status"]})
    if m["status"] == "done":
        lead = w.agents[w.threads[tid]["lead_agent_id"]]
        w.add_message(tid, "agent", "The mission is finished. Your planner is live and the report is attached to the mission card.", lead["id"])
    w.touch_thread(tid)
