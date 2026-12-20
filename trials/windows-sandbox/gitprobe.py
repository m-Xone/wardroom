"""Trial only: run an everyday version-control sequence with one backend, inside the sandbox. All work is under the
current directory (the workspace). Nothing here runs Git on any file outside the sandbox.
usage: gitprobe.py {gitexe|pygit2|dulwich}  -- prints per-step results as JSON."""
import json
import os
import subprocess
import sys
import time

backend = sys.argv[1]
steps = []


def step(name, fn):
    t = time.perf_counter()
    try:
        r = fn()
        steps.append((name, "ok", (str(r)[:120] if r else ""), round((time.perf_counter() - t) * 1000)))
    except Exception as e:
        steps.append((name, "FAIL", f"{type(e).__name__}: {e}"[:200], round((time.perf_counter() - t) * 1000)))


def write(p, s):
    with open(p, "w") as f:
        f.write(s)


# -------- a source repo to clone from (local folder), built with the same backend where possible
def gitexe():
    git = os.environ["GITEXE"]

    def g(*a, cwd="repo"):
        r = subprocess.run([git, *a], cwd=cwd, capture_output=True, text=True, errors="replace")
        if r.returncode:
            raise RuntimeError(f"exit {r.returncode}: {(r.stdout + r.stderr).strip()[:160]}")
        return (r.stdout + r.stderr).strip()[:120]

    os.makedirs("repo", exist_ok=True)
    step("version", lambda: subprocess.run([git, "--version"], capture_output=True, text=True).stdout.strip())
    step("init", lambda: g("init", "-q", "."))
    step("config", lambda: (g("config", "user.name", "t"), g("config", "user.email", "t@example.invalid"))[0])
    step("add", lambda: (write("repo/a.txt", "one\n"), g("add", "a.txt"))[1])
    step("commit", lambda: g("commit", "-q", "-m", "one"))
    step("status", lambda: g("status", "--short"))
    step("diff", lambda: (write("repo/a.txt", "two\n"), g("diff", "--stat"))[1])
    step("log", lambda: g("log", "--oneline"))
    step("branch", lambda: g("branch", "feature"))
    step("checkout", lambda: g("checkout", "-q", "feature"))
    step("merge", lambda: (g("checkout", "-q", "-"), g("merge", "feature"))[1])
    step("clone-local", lambda: g("clone", "-q", "repo", "clone", cwd="."))


def pygit2():
    import pygit2
    sig = pygit2.Signature("t", "t@example.invalid")
    repo = {}
    step("version", lambda: pygit2.__version__)

    def init():
        repo["r"] = pygit2.init_repository("repo")
    step("init", init)

    def commit():
        r = repo["r"]
        write("repo/a.txt", "one\n")
        r.index.add("a.txt")
        r.index.write()
        repo["c1"] = r.create_commit("HEAD", sig, sig, "one", r.index.write_tree(), [])
    step("add+commit", commit)
    step("status", lambda: repo["r"].status())
    step("diff", lambda: (write("repo/a.txt", "two\n"), len(repo["r"].diff().patch or ""))[1])
    step("log", lambda: [c.short_id for c in repo["r"].walk(repo["c1"])])
    step("branch", lambda: repo["r"].branches.local.create("feature", repo["r"][repo["c1"]]))
    step("checkout", lambda: repo["r"].checkout("refs/heads/feature"))

    def merge():
        r = repo["r"]
        r.index.read()
        write("repo/b.txt", "x\n")
        r.index.add("b.txt")
        r.index.write()
        c2 = r.create_commit("refs/heads/feature", sig, sig, "two", r.index.write_tree(), [repo["c1"]])
        r.checkout("refs/heads/master" if "refs/heads/master" in r.references else "refs/heads/main")
        r.merge(c2)
    step("merge", merge)
    step("clone-local", lambda: pygit2.clone_repository("repo", "clone"))


def dulwich():
    import dulwich
    from dulwich import porcelain
    step("version", lambda: ".".join(map(str, dulwich.__version__)))
    step("init", lambda: porcelain.init("repo"))
    step("add", lambda: (write("repo/a.txt", "one\n"), porcelain.add("repo", ["repo/a.txt"]))[1])
    step("commit", lambda: porcelain.commit("repo", message=b"one", author=b"t <t@example.invalid>", committer=b"t <t@example.invalid>"))
    step("status", lambda: str(porcelain.status("repo")))
    step("diff", lambda: (write("repo/a.txt", "two\n"), porcelain.add("repo", ["repo/a.txt"]))[1])
    step("log", lambda: porcelain.log("repo"))
    step("branch", lambda: porcelain.branch_create("repo", "feature"))
    step("checkout", lambda: getattr(porcelain, "checkout_branch", porcelain.update_head)("repo", "feature") if hasattr(porcelain, "checkout_branch") else porcelain.update_head("repo", b"refs/heads/feature"))
    step("merge", lambda: porcelain.merge("repo", "feature") if hasattr(porcelain, "merge") else (_ for _ in ()).throw(AttributeError("porcelain.merge not in this version")))
    step("clone-local", lambda: porcelain.clone("repo", "clone"))


{"gitexe": gitexe, "pygit2": pygit2, "dulwich": dulwich}[backend]()
print("STEPS " + json.dumps(steps), flush=True)
os._exit(0)
