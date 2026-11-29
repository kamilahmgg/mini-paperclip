# Mini Paperclip

A simplified replica of [Paperclip](https://github.com/paperclipai/paperclip), the open-source
platform for running a company where AI agents are the employees. Built as a TKS Build project.

## Run it

```bash
python3 server.py
```

Then open http://localhost:3100. You don't need to install anything. Without an API key, agents run in
**simulated mode**: they follow a script, so you can demo the whole flow for free.

### Have the agents think with Claude

```bash
python3 -m pip install anthropic
export ANTHROPIC_API_KEY=sk-ant-...      # from console.anthropic.com
python3 server.py
```

Agents use `claude-opus-5-5` by default. You can switch any agent to `claude-sonnet-5-5` or
`claude-haiku-5-5` (cheaper) on its page. Each agent has its own monthly budget, so spending stops
at the limit.

## Demo script (about 60 seconds)

1. **Org Chart**: the Board (you) sits above the CEO (Ava), who manages Research (Riley), Marketing (Marco) and Finance (Fiona).
2. **Agents → Ava → ⚡ Wake now**: Ava reads her issue *"Create the 90-day launch strategy"* and splits it into sub-issues, one for each report.
3. Assigning work **wakes** each report. They check out their issue, do the work and mark it done with a work product.
4. When all sub-issues are done, Ava is woken again. She combines her team's work into one strategy for the Board.
5. **Inbox**: Ava has asked to hire a Content Writer. Approve the request and Wren joins the org chart under Marco.
6. **Costs / Activity**: show the spend for each agent and the full audit log.

## How it maps to Paperclip

| Paperclip concept | Here |
|---|---|
| Company, mission, **goal ancestry** | `Goals` page. Every issue inherits a goal, and agents see the goal chain in their context |
| **Org chart**: roles, titles, reporting lines | Agents can only delegate down their own reporting line, or escalate to their manager |
| **Issues**: one assignee, parent/child, **atomic checkout** | `checkout_issue` locks an issue to a single heartbeat run |
| **Heartbeats**: agents act only when woken | Wake reasons: assigned, comment, child done, approval, schedule, manual. Duplicate wakeups for the same agent are merged |
| **Budgets**: warning + hard stop | 80% warning in the activity log; at 100% the agent is paused automatically |
| **Governance**: the Board approves hires, pause/terminate | `Inbox` approvals, kill switch, pause / resume / terminate |
| **Activity log** | Every change is recorded with who made it |
| **Adapters** (Claude Code, Codex, HTTP…) | `claude_api` adapter (real LLM) and a `simulated` adapter |

## Architecture

```
server.py
 ├─ HTTP API + JSON storage (data/db.json)
 ├─ Heartbeat worker: takes the next queued wakeup, checks the budget, runs the agent's adapter
 ├─ Toolbox: the agents' "employee API"
 │    list_my_issues · get_issue · checkout_issue · create_issue (delegate)
 │    comment · update_issue (finish with work product) · list_org_chart · request_hire
 └─ Adapters
      claude_api → Claude tool-use loop (max 12 turns per heartbeat; cost recorded on every call)
      simulated  → scripted behaviour for demos
static/index.html → dashboard UI (Dashboard, Inbox, Issues, Goals, Org Chart, Agents, Costs, Activity)
```

The key idea: **the orchestrator, not the LLM, owns the company's state.** Agents can only change
things through tools, and each tool enforces the rules (who can assign to whom, checkout locks,
budgets, Board approval). That is how Paperclip turns separate chatbots into a coordinated workforce.

## Ideas to extend it
- Routines: recurring tasks on a cron schedule (e.g. a weekly metrics report)
- Give agents real tools: web search for the research agent, a spreadsheet for finance
- Run several heartbeats in parallel (the checkout locks are already in place)
- Multiple companies on one server
