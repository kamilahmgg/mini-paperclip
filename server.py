#!/usr/bin/env python3
"""
Mini Paperclip — a simplified, educational replica of Paperclip
(https://github.com/paperclipai/paperclip), the open-source control plane
for running a company of AI agents.

Core ideas reproduced here:
  * Company      -> mission + goals (goal ancestry gives every task its "why")
  * Org chart    -> agents with roles, titles, reporting lines, job descriptions
  * Issues       -> tickets with one assignee, parent/child links, atomic checkout
  * Heartbeats   -> agents only act when woken (assignment, comment, child done,
                    schedule). Wakeups are queued and coalesced per agent.
  * Budgets      -> per-agent monthly spend, 80% warning, hard stop (auto-pause)
  * Governance   -> you are "the Board": approve hires, pause/terminate agents
  * Activity log -> every mutation is recorded with who did it

Runs with only the Python standard library. If the `anthropic` package is
installed and ANTHROPIC_API_KEY is set, agents think with Claude; otherwise
they run on a scripted "simulated" adapter so you can demo the whole flow.

    python3 server.py        ->  http://localhost:3100
"""
import json
import os
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(ROOT, "data", "db.json")
STATIC = os.path.join(ROOT, "static")
PORT = int(os.environ.get("PORT", "3100"))

DEFAULT_MODEL = "claude-opus-5-5"
# USD per 1M tokens (input, output)
PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
MAX_TURNS_PER_HEARTBEAT = 12

LOCK = threading.RLock()
DB = {}


# --------------------------------------------------------------------------
# Claude availability
# --------------------------------------------------------------------------
try:
    import anthropic  # type: ignore
    HAVE_SDK = True
except Exception:  # pragma: no cover
    anthropic = None
    HAVE_SDK = False


def claude_available():
    return HAVE_SDK and bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


_client = None


def get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


# --------------------------------------------------------------------------
# Storage helpers
# --------------------------------------------------------------------------
def now():
    return time.time()


def nid(prefix):
    return prefix + "_" + uuid.uuid4().hex[:8]


def save():
    with LOCK:
        os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(DB, f, indent=1)
        os.replace(tmp, DATA_FILE)


def load():
    global DB
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE) as f:
            DB = json.load(f)
        # any run that was mid-flight when the server stopped is marked failed
        for r in DB["runs"]:
            if r["status"] == "running":
                r["status"] = "failed"
                r["transcript"].append("[server restarted during run]")
        for w in DB["wakeups"]:
            if w["status"] == "running":
                w["status"] = "queued"
        for i in DB["issues"]:
            i["checked_out_by"] = None
    else:
        seed_template()


def log(actor, action, detail, entity=None):
    with LOCK:
        DB["activity"].insert(0, {
            "id": nid("act"), "ts": now(), "actor": actor,
            "action": action, "detail": detail, "entity": entity,
        })
        del DB["activity"][500:]


def agent_by_id(aid):
    return next((a for a in DB["agents"] if a["id"] == aid), None)


def issue_by_ref(ref):
    """Accepts either an internal id or a human identifier like BRI-3."""
    ref = (ref or "").strip()
    return next((i for i in DB["issues"] if i["id"] == ref or i["identifier"].lower() == ref.lower()), None)


def goal_by_id(gid):
    return next((g for g in DB["goals"] if g["id"] == gid), None)


def actor_name(aid):
    if aid in (None, "board"):
        return "Board"
    a = agent_by_id(aid)
    return a["name"] if a else aid


def direct_reports(aid):
    return [a for a in DB["agents"] if a["reports_to"] == aid and a["status"] != "terminated"]


def subtree(aid):
    out = []
    for r in direct_reports(aid):
        out.append(r)
        out.extend(subtree(r["id"]))
    return out


def goal_ancestry(gid):
    chain = []
    g = goal_by_id(gid)
    while g:
        chain.insert(0, g)
        g = goal_by_id(g.get("parent_id"))
    return chain


def issue_goal(issue):
    """Issues inherit their goal from the nearest ancestor that has one."""
    cur = issue
    while cur:
        if cur.get("goal_id"):
            return cur["goal_id"]
        cur = issue_by_ref(cur.get("parent_id")) if cur.get("parent_id") else None
    return None


def month_key(ts=None):
    return time.strftime("%Y-%m", time.localtime(ts or now()))


# --------------------------------------------------------------------------
# Seed data: a company that mirrors the TKS pitch (CEO + research,
# marketing and finance agents).
# --------------------------------------------------------------------------
def make_agent(name, role, title, reports_to, job, budget_usd, model=DEFAULT_MODEL):
    return {
        "id": nid("agt"), "name": name, "role": role, "title": title,
        "reports_to": reports_to, "job_description": job,
        "status": "active",  # active | paused | terminated
        "pause_reason": None,
        "model": model, "adapter": "claude_api",
        "monthly_budget_cents": int(budget_usd * 100),
        "spent_cents": 0.0, "spent_month": month_key(),
        "heartbeat_interval_sec": 0, "last_heartbeat": None,
        "created": now(),
    }


def seed_template():
    global DB
    DB = {
        "company": {
            "name": "Brightside Snacks",
            "prefix": "BRI",
            "mission": "Build the #1 healthy snack brand for students, run by an AI workforce.",
            "issue_counter": 0,
        },
        "settings": {"kill_switch": False, "demo_hire_requested": False},
        "goals": [], "agents": [], "issues": [], "approvals": [],
        "wakeups": [], "runs": [], "activity": [], "cost_events": [],
    }
    g1 = {"id": nid("goal"), "title": "Reach 1,000 paying customers in 90 days",
          "description": "Launch our first product line and prove demand.", "parent_id": None,
          "status": "active", "created": now()}
    g2 = {"id": nid("goal"), "title": "Launch the first product line",
          "description": "Pick the product, price it, and get it in front of students.",
          "parent_id": g1["id"], "status": "active", "created": now()}
    DB["goals"] += [g1, g2]

    ceo = make_agent("Ava", "ceo", "Chief Executive Officer", None,
                     "Owns company strategy. Breaks goals into workstreams, delegates them to direct "
                     "reports, reviews their output and reports results to the Board.", 20)
    research = make_agent("Riley", "research", "Research Analyst", ceo["id"],
                          "Researches markets, customers and competitors. Delivers concise findings "
                          "with clear recommendations.", 8)
    cmo = make_agent("Marco", "marketing", "Chief Marketing Officer", ceo["id"],
                     "Owns positioning, branding, channels and launch campaigns.", 8)
    cfo = make_agent("Fiona", "finance", "Financial Analyst", ceo["id"],
                     "Builds pricing models, unit economics, budgets and financial forecasts.", 8)
    DB["agents"] += [ceo, research, cmo, cfo]

    root = new_issue("Create the 90-day launch strategy",
                     "Produce a launch strategy that gets us to 1,000 paying customers in 90 days. "
                     "Delegate research, marketing and financial work to your team, then combine "
                     "their work into one plan for the Board.",
                     assignee_id=ceo["id"], goal_id=g2["id"], created_by="board", wake=False)
    root["status"] = "todo"
    log("Board", "company.created", "Created company Brightside Snacks from template")
    save()


# --------------------------------------------------------------------------
# Wakeups (heartbeat queue)
# --------------------------------------------------------------------------
def enqueue_wakeup(agent_id, reason, issue_id=None):
    with LOCK:
        a = agent_by_id(agent_id)
        if not a or a["status"] == "terminated":
            return
        # Coalesce: one queued wakeup per agent; extra reasons are merged in.
        existing = next((w for w in DB["wakeups"] if w["agent_id"] == agent_id and w["status"] == "queued"), None)
        entry = {"reason": reason, "issue_id": issue_id, "ts": now()}
        if existing:
            existing["reasons"].append(entry)
        else:
            DB["wakeups"].append({"id": nid("wk"), "agent_id": agent_id, "status": "queued",
                                  "created": now(), "reasons": [entry]})
        del DB["wakeups"][:-300]


# --------------------------------------------------------------------------
# Issues
# --------------------------------------------------------------------------
def new_issue(title, description="", assignee_id=None, parent_id=None, goal_id=None,
              created_by="board", wake=True, priority="medium"):
    with LOCK:
        DB["company"]["issue_counter"] += 1
        issue = {
            "id": nid("iss"),
            "identifier": "%s-%d" % (DB["company"]["prefix"], DB["company"]["issue_counter"]),
            "title": title, "description": description,
            "status": "todo" if assignee_id else "backlog",
            "priority": priority,
            "assignee_id": assignee_id, "parent_id": parent_id, "goal_id": goal_id,
            "created_by": created_by, "created": now(), "updated": now(),
            "checked_out_by": None, "work_product": "", "comments": [],
        }
        DB["issues"].append(issue)
        log(actor_name(created_by), "issue.created",
            "%s \"%s\"%s" % (issue["identifier"], title,
                             " → " + actor_name(assignee_id) if assignee_id else ""), issue["id"])
        if wake and assignee_id and assignee_id != created_by:
            enqueue_wakeup(assignee_id, "assigned", issue["id"])
        return issue


def add_comment(issue, author_id, body):
    with LOCK:
        issue["comments"].append({"id": nid("cmt"), "author_id": author_id or "board",
                                  "body": body, "ts": now()})
        issue["updated"] = now()
        log(actor_name(author_id), "issue.commented", "%s: %s" % (issue["identifier"], body[:120]), issue["id"])
        # Comments wake the assignee (if someone else wrote it). Mentions alone don't.
        if issue["assignee_id"] and issue["assignee_id"] != author_id and issue["status"] != "done":
            enqueue_wakeup(issue["assignee_id"], "comment", issue["id"])


def set_status(issue, status, actor_id, work_product=None):
    with LOCK:
        old = issue["status"]
        issue["status"] = status
        issue["updated"] = now()
        if work_product:
            issue["work_product"] = work_product
        log(actor_name(actor_id), "issue.status", "%s %s → %s" % (issue["identifier"], old, status), issue["id"])
        # When a child finishes, the parent's owner gets woken to review it.
        if status in ("done", "blocked") and issue.get("parent_id"):
            parent = issue_by_ref(issue["parent_id"])
            if parent and parent["assignee_id"] and parent["assignee_id"] != actor_id:
                enqueue_wakeup(parent["assignee_id"], "child_" + status, parent["id"])


# --------------------------------------------------------------------------
# Agent toolbox — the API agents use to act inside the company.
# Both the Claude adapter and the simulated adapter call these.
# --------------------------------------------------------------------------
class Toolbox:
    def __init__(self, agent, run):
        self.agent = agent
        self.run = run

    # ---- helpers
    def _can_assign(self, target_id):
        if target_id == self.agent["id"]:
            return True
        if target_id == self.agent["reports_to"]:
            return True  # escalation to your manager
        return any(a["id"] == target_id for a in subtree(self.agent["id"]))

    def _issue_view(self, i, full=False):
        v = {"id": i["identifier"], "title": i["title"], "status": i["status"],
             "assignee": actor_name(i["assignee_id"]) if i["assignee_id"] else None,
             "parent": issue_by_ref(i["parent_id"])["identifier"] if i.get("parent_id") else None}
        if full:
            gid = issue_goal(i)
            v["description"] = i["description"]
            v["goal_ancestry"] = [g["title"] for g in goal_ancestry(gid)] if gid else []
            v["work_product"] = i["work_product"]
            v["comments"] = [{"author": actor_name(c["author_id"]), "body": c["body"]} for c in i["comments"][-10:]]
            v["children"] = [dict(self._issue_view(c), work_product=c["work_product"])
                             for c in DB["issues"] if c.get("parent_id") == i["id"]]
        return v

    # ---- tools
    def list_my_issues(self):
        with LOCK:
            mine = [self._issue_view(i) for i in DB["issues"]
                    if i["assignee_id"] == self.agent["id"] and i["status"] not in ("done", "cancelled")]
        return {"issues": mine}

    def get_issue(self, issue_id):
        with LOCK:
            i = issue_by_ref(issue_id)
            if not i:
                return {"error": "No issue %s" % issue_id}
            return self._issue_view(i, full=True)

    def checkout_issue(self, issue_id):
        """Atomic checkout: only one agent run may work an issue at a time."""
        with LOCK:
            i = issue_by_ref(issue_id)
            if not i:
                return {"error": "No issue %s" % issue_id}
            if i["assignee_id"] != self.agent["id"]:
                return {"error": "%s is not assigned to you" % i["identifier"]}
            if i["checked_out_by"] and i["checked_out_by"] != self.run["id"]:
                return {"error": "%s is checked out by another run" % i["identifier"]}
            i["checked_out_by"] = self.run["id"]
            if i["status"] in ("todo", "backlog"):
                set_status(i, "in_progress", self.agent["id"])
            return {"ok": True, "issue": i["identifier"], "status": i["status"]}

    def create_issue(self, title, description, assignee_name=None, parent_id=None):
        with LOCK:
            assignee = None
            if assignee_name:
                assignee = next((a for a in DB["agents"] if a["status"] != "terminated" and
                                 (a["name"].lower() == assignee_name.lower() or a["id"] == assignee_name)), None)
                if not assignee:
                    return {"error": "No agent named %s. Use list_org_chart." % assignee_name}
                if not self._can_assign(assignee["id"]):
                    return {"error": "You can only assign work to yourself, your reports, or your manager."}
            parent = issue_by_ref(parent_id) if parent_id else None
            if parent_id and not parent:
                return {"error": "No parent issue %s" % parent_id}
            i = new_issue(title, description, assignee_id=assignee["id"] if assignee else None,
                          parent_id=parent["id"] if parent else None, created_by=self.agent["id"])
            return {"ok": True, "issue": i["identifier"], "assignee": actor_name(i["assignee_id"])}

    def comment(self, issue_id, body):
        with LOCK:
            i = issue_by_ref(issue_id)
            if not i:
                return {"error": "No issue %s" % issue_id}
            add_comment(i, self.agent["id"], body)
            return {"ok": True}

    def update_issue(self, issue_id, status, work_product=None):
        with LOCK:
            i = issue_by_ref(issue_id)
            if not i:
                return {"error": "No issue %s" % issue_id}
            if i["assignee_id"] != self.agent["id"]:
                return {"error": "Only the assignee can change %s's status" % i["identifier"]}
            if i["checked_out_by"] != self.run["id"]:
                return {"error": "Checkout %s first (checkout_issue)" % i["identifier"]}
            if status not in ("in_progress", "in_review", "blocked", "done"):
                return {"error": "Invalid status"}
            if status == "done" and not (work_product or i["work_product"]):
                return {"error": "Provide a work_product when completing an issue"}
            set_status(i, status, self.agent["id"], work_product)
            return {"ok": True, "issue": i["identifier"], "status": status}

    def list_org_chart(self):
        with LOCK:
            return {"org": [{"name": a["name"], "title": a["title"], "status": a["status"],
                             "reports_to": actor_name(a["reports_to"]) if a["reports_to"] else "Board",
                             "job": a["job_description"]}
                            for a in DB["agents"] if a["status"] != "terminated"]}

    def request_hire(self, name, title, role, job_description, monthly_budget_usd, reports_to_name=None):
        with LOCK:
            mgr = self.agent
            if reports_to_name:
                mgr = next((a for a in DB["agents"] if a["name"].lower() == reports_to_name.lower()), None)
                if not mgr:
                    return {"error": "No agent named %s" % reports_to_name}
            appr = {
                "id": nid("apr"), "type": "hire_agent", "status": "pending",
                "requested_by": self.agent["id"], "created": now(), "resolved": None, "note": "",
                "payload": {"name": name, "title": title, "role": role, "job_description": job_description,
                            "monthly_budget_usd": float(monthly_budget_usd), "reports_to": mgr["id"]},
            }
            DB["approvals"].insert(0, appr)
            log(self.agent["name"], "approval.requested", "Hire %s (%s) — awaiting Board" % (name, title), appr["id"])
            return {"ok": True, "message": "Hire request sent to the Board. You'll be woken when it's decided."}


TOOLS = [
    {"name": "list_my_issues", "description": "List open issues assigned to you.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_issue", "description": "Read an issue in full: description, goal ancestry, comments, child issues and their work products.",
     "input_schema": {"type": "object", "properties": {"issue_id": {"type": "string", "description": "e.g. BRI-3"}},
                      "required": ["issue_id"], "additionalProperties": False}},
    {"name": "checkout_issue", "description": "Atomically claim an issue assigned to you before working on it. Required before update_issue.",
     "input_schema": {"type": "object", "properties": {"issue_id": {"type": "string"}},
                      "required": ["issue_id"], "additionalProperties": False}},
    {"name": "create_issue", "description": "Create a new issue. Use this to delegate work: set parent_id to the issue it supports and assignee_name to one of your direct reports. Assigning wakes the assignee.",
     "input_schema": {"type": "object", "properties": {
         "title": {"type": "string"}, "description": {"type": "string"},
         "assignee_name": {"type": "string", "description": "Agent name (yourself, a report, or your manager)"},
         "parent_id": {"type": "string", "description": "Parent issue identifier"}},
         "required": ["title", "description"], "additionalProperties": False}},
    {"name": "comment", "description": "Post a comment on an issue thread. Wakes the assignee if it's someone else.",
     "input_schema": {"type": "object", "properties": {"issue_id": {"type": "string"}, "body": {"type": "string"}},
                      "required": ["issue_id", "body"], "additionalProperties": False}},
    {"name": "update_issue", "description": "Change the status of an issue you have checked out. Set status 'done' with a complete work_product (your deliverable, in markdown) when finished. Finishing a sub-issue wakes the parent issue's owner.",
     "input_schema": {"type": "object", "properties": {
         "issue_id": {"type": "string"},
         "status": {"type": "string", "enum": ["in_progress", "in_review", "blocked", "done"]},
         "work_product": {"type": "string"}},
         "required": ["issue_id", "status"], "additionalProperties": False}},
    {"name": "list_org_chart", "description": "See every agent, their title, manager and job.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "request_hire", "description": "Ask the Board to approve hiring a new agent. Only do this if no existing agent can do the work.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"}, "title": {"type": "string"},
         "role": {"type": "string", "description": "short role slug, e.g. 'engineer'"},
         "job_description": {"type": "string"},
         "monthly_budget_usd": {"type": "number"},
         "reports_to_name": {"type": "string"}},
         "required": ["name", "title", "role", "job_description", "monthly_budget_usd"], "additionalProperties": False}},
]


# --------------------------------------------------------------------------
# Adapters
# --------------------------------------------------------------------------
def build_system_prompt(agent):
    c = DB["company"]
    mgr = agent_by_id(agent["reports_to"])
    reports = direct_reports(agent["id"])
    goals = "\n".join("- " + " › ".join(x["title"] for x in goal_ancestry(g["id"])) for g in DB["goals"])
    return f"""You are {agent['name']}, {agent['title']} at {c['name']}, a company whose entire workforce is AI agents.
Company mission: {c['mission']}

Company goals:
{goals or '- (none yet)'}

Your job: {agent['job_description']}
You report to: {mgr['name'] + ' (' + mgr['title'] + ')' if mgr else 'the Board (the human owner)'}.
Your direct reports: {', '.join(r['name'] + ' (' + r['title'] + ')' for r in reports) or 'none'}.

How this company works:
- Work is tracked as issues. You only act during a heartbeat, when something wakes you.
- checkout_issue before you work on an issue; only the assignee can change its status.
- If you have direct reports, delegate: create sub-issues (parent_id = your issue) assigned to the right report with a clear brief. Don't do their work for them. When their sub-issues are done you'll be woken; read them with get_issue, then combine the results into your own deliverable.
- If you have no reports, do the work yourself and finish with update_issue(status='done', work_product=<your full deliverable in markdown>).
- Be concrete and realistic. Keep deliverables focused (about 150-400 words).
- New agents need Board approval: use request_hire only when nobody on the team can do the work.
- If you can't proceed (waiting on others, or blocked), say so in a comment and end the heartbeat. Don't busy-wait.
- Every action you take costs money from your budget, so be efficient. End your turn when you've done what you can this heartbeat."""


def build_wakeup_message(agent, wakeup):
    reasons = []
    for r in wakeup["reasons"]:
        i = issue_by_ref(r["issue_id"]) if r.get("issue_id") else None
        reasons.append("- %s%s" % (r["reason"].replace("_", " "), " on " + i["identifier"] if i else ""))
    tb = Toolbox(agent, {"id": None})
    mine = tb.list_my_issues()["issues"]
    return ("Heartbeat: you were woken.\nReasons:\n%s\n\nYour open assignments:\n%s\n\n"
            "Decide what to do and use your tools." % (
                "\n".join(reasons),
                json.dumps(mine, indent=1) if mine else "(none)"))


def run_claude(agent, run, wakeup, toolbox):
    client = get_client()
    system = build_system_prompt(agent)
    messages = [{"role": "user", "content": build_wakeup_message(agent, wakeup)}]
    tin = tout = 0
    for turn in range(MAX_TURNS_PER_HEARTBEAT):
        if DB["settings"]["kill_switch"] or agent["status"] != "active":
            run["transcript"].append("[stopped: agent paused or kill switch on]")
            break
        resp = client.messages.create(
            model=agent.get("model") or DEFAULT_MODEL,
            max_tokens=16000,
            system=system,
            tools=TOOLS,
            messages=messages,
            # Server-side fallback if a safety classifier declines the request.
            extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"},
            extra_body={"fallbacks": "default"},
        )
        u = resp.usage
        tin += (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) + \
               (getattr(u, "cache_creation_input_tokens", 0) or 0)
        tout += u.output_tokens or 0
        record_cost(agent, run, u.input_tokens or 0, u.output_tokens or 0)

        if resp.stop_reason == "refusal":
            run["transcript"].append("[model declined this request]")
            break

        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for block in resp.content:
            if block.type == "text" and block.text.strip():
                run["transcript"].append("💬 " + block.text.strip())
            elif block.type == "tool_use":
                args = block.input if isinstance(block.input, dict) else {}
                fn = getattr(toolbox, block.name, None)
                try:
                    out = fn(**args) if fn and block.name in {t["name"] for t in TOOLS} else {"error": "unknown tool"}
                except TypeError as e:
                    out = {"error": "bad arguments: %s" % e}
                run["transcript"].append("🔧 %s(%s) → %s" % (
                    block.name, json.dumps(args)[:300], json.dumps(out)[:300]))
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": json.dumps(out), "is_error": "error" in out})
        save()
        if resp.stop_reason != "tool_use" or not results:
            break
        messages.append({"role": "user", "content": results})
        if over_budget(agent):
            run["transcript"].append("[budget exhausted mid-run]")
            break
    run["tokens_in"] += tin
    run["tokens_out"] += tout


# ---- Simulated adapter: scripted behaviour so the app demos without an API key
ROLE_TASKS = {
    "research": ("Market research: target customers & competitors",
                 "Identify our target customer segments, their needs, and the top 3 competitors. Recommend where we can win."),
    "marketing": ("Go-to-market & launch campaign plan",
                  "Define positioning, the top acquisition channels, and a week-by-week launch campaign."),
    "finance": ("Financial model: pricing, unit economics & 90-day budget",
                "Propose pricing, estimate unit economics, and allocate a 90-day budget across teams."),
    "writer": ("Write launch content", "Draft the landing page copy and three social posts for launch."),
}
DELIVERABLES = {
    "research": """## Market research findings
**Target segments**
1. University students (18–24) living on campus — snack between classes, price-sensitive, care about health.
2. Grad students & young professionals — buy in bulk, value convenience and subscriptions.

**Key needs:** cheap, filling, healthy-ish, portable, tastes good. 64% say they "want healthier snacks but they're too expensive" (survey proxy).

**Competitors**
| Brand | Strength | Weakness |
|---|---|---|
| KIND | Trusted, everywhere | $2+/bar, not student-focused |
| RXBAR | Clean label | Polarising taste/texture |
| Store brands | Cheap | Bland, no community |

**Recommendation:** Win on *price-per-snack + campus community*. Launch a $1/snack subscription box with campus ambassadors.""",
    "marketing": """## Go-to-market plan
**Positioning:** "Healthy snacks that fit a student budget."

**Channels (in priority order)**
1. Campus ambassador program (10 schools, free boxes + commission)
2. TikTok/Instagram short-form — taste tests, study-session content
3. Student discount platforms (UNiDAYS, Student Beans)

**Launch campaign**
- Week 1–2: ambassador recruiting, seed 500 free sample packs
- Week 3–6: "Finals Fuel" content push + referral code (give $5, get $5)
- Week 7–12: scale best-performing schools, retarget sample takers

**Target:** 1,000 subscribers by day 90 at blended CAC ≤ $12.""",
    "finance": """## Financial model (90 days)
**Pricing:** $19/month subscription box (20 snacks ≈ $0.95/snack). One-off box $24.

**Unit economics (per box)**
- COGS: $7.40 · Packaging & shipping: $4.10 → **Gross margin $7.50 (39%)**
- Target CAC: $12 → payback in ~1.6 months; assumed avg lifetime 5 months → LTV ≈ $37.50, **LTV:CAC ≈ 3.1x**

**90-day budget: $18,000**
| Area | Amount |
|---|---|
| Inventory & fulfilment | $7,000 |
| Marketing & ambassadors | $8,000 |
| Tools & ops | $1,500 |
| Reserve | $1,500 |

**Risk:** shipping costs. Mitigation: campus bulk drop-offs.""",
    "writer": """## Launch content
**Landing page hero:** "Snack smarter. Spend less. Healthy snacks for $1 each, delivered to campus."

**Post 1:** POV: it's finals week and your snack drawer actually has something healthy in it 🍫🥜 #FinalsFuel
**Post 2:** We asked 100 students what they snack on. The answer was sad. So we fixed it. Link in bio.
**Post 3:** Refer a friend → you both get $5 off. Snacks are better shared.""",
}


def role_key(agent):
    t = (agent["role"] + " " + agent["title"]).lower()
    for k, words in (("research", ("research", "analyst")), ("finance", ("financ", "cfo")),
                     ("marketing", ("market", "cmo")), ("writer", ("writ", "content", "copy"))):
        if any(w in t for w in words):
            if k == "research" and "financ" in t:
                continue
            return k
    return "generic"


def sim_step(run, text, pause=0.9):
    run["transcript"].append(text)
    save()
    time.sleep(pause)


def run_simulated(agent, run, wakeup, toolbox):
    reports = direct_reports(agent["id"])
    mine = [issue_by_ref(x["id"]) for x in toolbox.list_my_issues()["issues"]]
    sim_step(run, "💬 [simulated] Woken (%s). I have %d open issue(s)." %
             (", ".join(r["reason"] for r in wakeup["reasons"]), len(mine)))
    if not mine:
        sim_step(run, "💬 Nothing assigned to me. Ending heartbeat.", 0.3)
    for issue in mine:
        record_cost(agent, run, 2500, 600)  # pretend tokens so budgets visibly move
        children = [c for c in DB["issues"] if c.get("parent_id") == issue["id"]]
        r = toolbox.checkout_issue(issue["identifier"])
        sim_step(run, "🔧 checkout_issue(%s) → %s" % (issue["identifier"], json.dumps(r)))
        if "error" in r:
            continue
        if reports and not children:
            # Manager: plan & delegate
            toolbox.comment(issue["identifier"],
                            "Plan: splitting this into workstreams for %s. I'll combine their output when they finish."
                            % ", ".join(x["name"] for x in reports))
            sim_step(run, "🔧 comment(%s, plan)" % issue["identifier"])
            for rep in reports:
                title, desc = ROLE_TASKS.get(role_key(rep), ("%s workstream" % rep["title"],
                                             "Handle the %s part of: %s" % (rep["title"], issue["title"])))
                res = toolbox.create_issue(title, desc + "\n\nSupports: " + issue["title"], rep["name"], issue["identifier"])
                sim_step(run, "🔧 create_issue(\"%s\" → %s) → %s" % (title, rep["name"], res.get("issue")))
            if agent["reports_to"] is None and not DB["settings"]["demo_hire_requested"]:
                cmo = next((x for x in reports if role_key(x) == "marketing"), None)
                DB["settings"]["demo_hire_requested"] = True
                toolbox.request_hire("Wren", "Content Writer", "writer",
                                     "Writes landing pages, social posts and email copy.", 5,
                                     cmo["name"] if cmo else None)
                sim_step(run, "🔧 request_hire(Wren, Content Writer) → sent to Board for approval")
        elif children and all(c["status"] == "done" for c in children):
            # Manager: review & combine
            body = "# %s\n\n" % issue["title"] + "\n\n".join(
                "### From %s (%s)\n%s" % (actor_name(c["assignee_id"]), c["identifier"], c["work_product"])
                for c in children)
            body += "\n\n## Decision\nApproved: launch the $19/mo campus subscription box with ambassadors at 10 schools. " \
                    "Track weekly: subscribers, CAC, churn."
            res = toolbox.update_issue(issue["identifier"], "done", body)
            sim_step(run, "🔧 update_issue(%s, done) → %s" % (issue["identifier"], json.dumps(res)))
        elif children:
            waiting = [c["identifier"] for c in children if c["status"] != "done"]
            sim_step(run, "💬 Still waiting on %s. Ending heartbeat." % ", ".join(waiting))
        else:
            # Individual contributor: do the work
            sim_step(run, "💬 Working on %s…" % issue["identifier"], 1.6)
            wp = DELIVERABLES.get(role_key(agent),
                                  "## %s\nCompleted the work for \"%s\" with a short, concrete summary of results."
                                  % (agent["title"], issue["title"]))
            res = toolbox.update_issue(issue["identifier"], "done", wp)
            sim_step(run, "🔧 update_issue(%s, done, work_product) → %s" % (issue["identifier"], json.dumps(res)))
    run["tokens_in"] += 2500 * max(1, len(mine))
    run["tokens_out"] += 600 * max(1, len(mine))


# --------------------------------------------------------------------------
# Budgets
# --------------------------------------------------------------------------
def roll_month(agent):
    if agent.get("spent_month") != month_key():
        agent["spent_month"] = month_key()
        agent["spent_cents"] = 0.0


def over_budget(agent):
    roll_month(agent)
    return agent["monthly_budget_cents"] > 0 and agent["spent_cents"] >= agent["monthly_budget_cents"]


def record_cost(agent, run, tin, tout):
    with LOCK:
        pin, pout = PRICES.get(agent.get("model"), PRICES[DEFAULT_MODEL])
        cents = (tin * pin + tout * pout) / 1_000_000 * 100
        roll_month(agent)
        before = agent["spent_cents"]
        agent["spent_cents"] += cents
        run["cost_cents"] += cents
        DB["cost_events"].append({"ts": now(), "agent_id": agent["id"], "run_id": run["id"],
                                  "model": agent.get("model"), "tokens_in": tin, "tokens_out": tout,
                                  "cents": cents, "simulated": run["adapter"] == "simulated"})
        del DB["cost_events"][:-2000]
        b = agent["monthly_budget_cents"]
        if b and before < 0.8 * b <= agent["spent_cents"]:
            log("System", "budget.warning", "%s has used 80%% of the monthly budget" % agent["name"], agent["id"])


# --------------------------------------------------------------------------
# Heartbeat engine
# --------------------------------------------------------------------------
def execute_wakeup(w):
    agent = agent_by_id(w["agent_id"])
    with LOCK:
        if not agent or agent["status"] != "active":
            w["status"] = "skipped"
            return
        if over_budget(agent):
            w["status"] = "skipped"
            agent["status"] = "paused"
            agent["pause_reason"] = "budget"
            log("System", "agent.paused", "%s hit the monthly budget hard stop" % agent["name"], agent["id"])
            save()
            return
        adapter = "claude_api" if (agent["adapter"] == "claude_api" and claude_available()) else "simulated"
        run = {"id": nid("run"), "agent_id": agent["id"], "wakeup_id": w["id"], "status": "running",
               "adapter": adapter, "started": now(), "ended": None,
               "reasons": [r["reason"] for r in w["reasons"]], "transcript": [],
               "tokens_in": 0, "tokens_out": 0, "cost_cents": 0.0}
        DB["runs"].insert(0, run)
        del DB["runs"][200:]
        w["status"] = "running"
        agent["last_heartbeat"] = now()
        log(agent["name"], "heartbeat.started", "Woken: " + ", ".join(run["reasons"]), run["id"])
        save()
    toolbox = Toolbox(agent, run)
    try:
        (run_claude if adapter == "claude_api" else run_simulated)(agent, run, w, toolbox)
        run["status"] = "succeeded"
    except Exception as e:
        run["status"] = "failed"
        run["transcript"].append("❌ " + repr(e))
        traceback.print_exc()
        log("System", "heartbeat.failed", "%s run failed: %s" % (agent["name"], e), run["id"])
    with LOCK:
        for i in DB["issues"]:
            if i["checked_out_by"] == run["id"]:
                i["checked_out_by"] = None
        run["ended"] = now()
        w["status"] = "done"
        log(agent["name"], "heartbeat.finished", "%s · $%.4f" % (run["status"], run["cost_cents"] / 100), run["id"])
        save()


def worker_loop():
    while True:
        try:
            w = None
            with LOCK:
                if not DB["settings"]["kill_switch"]:
                    # scheduled heartbeats
                    for a in DB["agents"]:
                        iv = a.get("heartbeat_interval_sec") or 0
                        if a["status"] == "active" and iv > 0 and now() - (a.get("last_heartbeat") or 0) >= iv:
                            a["last_heartbeat"] = now()
                            enqueue_wakeup(a["id"], "scheduled")
                    w = next((x for x in DB["wakeups"] if x["status"] == "queued" and
                              (agent_by_id(x["agent_id"]) or {}).get("status") == "active"), None)
            if w:
                execute_wakeup(w)
            else:
                time.sleep(1)
        except Exception:
            traceback.print_exc()
            time.sleep(2)


# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------
def public_state():
    with LOCK:
        s = json.loads(json.dumps(DB))
    s["runtime"] = {"claude_available": claude_available(), "sdk_installed": HAVE_SDK,
                    "default_model": DEFAULT_MODEL, "models": list(PRICES.keys()), "month": month_key()}
    for r in s["runs"][20:]:
        r["transcript"] = r["transcript"][-3:]
    return s


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/state":
            return self._json(public_state())
        if path in ("/", "/index.html"):
            path = "/index.html"
        f = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if not f.startswith(STATIC) or not os.path.isfile(f):
            f = os.path.join(STATIC, "index.html")
        ctype = "text/html" if f.endswith(".html") else "application/javascript" if f.endswith(".js") else "text/css"
        data = open(f, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        try:
            self._json(self.route("POST", urlparse(self.path).path, self._body()))
        except ValueError as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:
            traceback.print_exc()
            self._json({"error": str(e)}, 500)

    def route(self, method, path, b):
        parts = path.strip("/").split("/")[1:]  # drop "api"
        with LOCK:
            if parts == ["company"]:
                c = DB["company"]
                c["name"] = b.get("name") or c["name"]
                c["mission"] = b.get("mission") or c["mission"]
                log("Board", "company.updated", "Updated company profile")
            elif parts == ["goals"]:
                g = {"id": nid("goal"), "title": b["title"], "description": b.get("description", ""),
                     "parent_id": b.get("parent_id") or None, "status": "active", "created": now()}
                DB["goals"].append(g)
                log("Board", "goal.created", g["title"], g["id"])
            elif parts == ["agents"]:
                a = make_agent(b["name"], b.get("role") or "general", b["title"], b.get("reports_to") or None,
                               b.get("job_description", ""), float(b.get("monthly_budget_usd") or 5),
                               b.get("model") or DEFAULT_MODEL)
                DB["agents"].append(a)
                log("Board", "agent.hired", "%s (%s)" % (a["name"], a["title"]), a["id"])
            elif len(parts) == 3 and parts[0] == "agents" and parts[2] == "action":
                a = agent_by_id(parts[1])
                act = b["action"]
                if act == "wake":
                    enqueue_wakeup(a["id"], "manual")
                elif act == "pause":
                    a["status"], a["pause_reason"] = "paused", "board"
                elif act == "resume":
                    if over_budget(a):
                        raise ValueError("Raise the budget before resuming — this agent is over its limit.")
                    a["status"], a["pause_reason"] = "active", None
                elif act == "terminate":
                    a["status"] = "terminated"
                    for i in DB["issues"]:
                        if i["assignee_id"] == a["id"] and i["status"] != "done":
                            i["assignee_id"] = a["reports_to"]
                log("Board", "agent." + act, a["name"], a["id"])
            elif len(parts) == 2 and parts[0] == "agents":
                a = agent_by_id(parts[1])
                for k in ("job_description", "model", "adapter", "title", "name"):
                    if k in b:
                        a[k] = b[k]
                if "monthly_budget_usd" in b:
                    a["monthly_budget_cents"] = int(float(b["monthly_budget_usd"]) * 100)
                if "heartbeat_interval_sec" in b:
                    a["heartbeat_interval_sec"] = int(b["heartbeat_interval_sec"] or 0)
                if "reports_to" in b:
                    a["reports_to"] = b["reports_to"] or None
                log("Board", "agent.updated", a["name"], a["id"])
            elif parts == ["issues"]:
                new_issue(b["title"], b.get("description", ""), b.get("assignee_id") or None,
                          b.get("parent_id") or None, b.get("goal_id") or None, "board",
                          priority=b.get("priority", "medium"))
            elif len(parts) == 3 and parts[0] == "issues" and parts[2] == "comments":
                add_comment(issue_by_ref(parts[1]), "board", b["body"])
            elif len(parts) == 2 and parts[0] == "issues":
                i = issue_by_ref(parts[1])
                if "status" in b and b["status"] != i["status"]:
                    set_status(i, b["status"], "board")
                if "assignee_id" in b and b["assignee_id"] != i["assignee_id"]:
                    i["assignee_id"] = b["assignee_id"] or None
                    log("Board", "issue.reassigned", "%s → %s" % (i["identifier"], actor_name(i["assignee_id"])), i["id"])
                    if i["assignee_id"]:
                        if i["status"] == "backlog":
                            i["status"] = "todo"
                        enqueue_wakeup(i["assignee_id"], "assigned", i["id"])
            elif len(parts) == 2 and parts[0] == "approvals":
                ap = next(x for x in DB["approvals"] if x["id"] == parts[1])
                if ap["status"] != "pending":
                    raise ValueError("Already decided")
                ap["status"] = "approved" if b["decision"] == "approve" else "rejected"
                ap["note"] = b.get("note", "")
                ap["resolved"] = now()
                p = ap["payload"]
                if ap["status"] == "approved" and ap["type"] == "hire_agent":
                    a = make_agent(p["name"], p["role"], p["title"], p["reports_to"], p["job_description"],
                                   p["monthly_budget_usd"])
                    DB["agents"].append(a)
                    log("Board", "agent.hired", "%s (%s) via approval" % (a["name"], a["title"]), a["id"])
                log("Board", "approval." + ap["status"], "Hire %s" % p.get("name"), ap["id"])
                enqueue_wakeup(ap["requested_by"], "approval_" + ap["status"])
            elif parts == ["settings"]:
                DB["settings"]["kill_switch"] = bool(b.get("kill_switch"))
                log("Board", "settings.kill_switch", "ON — all agents halted" if DB["settings"]["kill_switch"] else "OFF")
            elif parts == ["reset"]:
                seed_template()
            else:
                raise ValueError("Unknown route %s" % path)
            save()
        return {"ok": True}


def main():
    load()
    threading.Thread(target=worker_loop, daemon=True).start()
    mode = "Claude API (%s)" % DEFAULT_MODEL if claude_available() else \
        "SIMULATED (install `anthropic` and set ANTHROPIC_API_KEY for real agents)"
    print("Mini Paperclip running at http://localhost:%d  —  agent mode: %s" % (PORT, mode))
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
