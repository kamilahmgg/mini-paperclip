// Mini Paperclip: Gemini proxy (Vercel serverless function)
//
// The browser runs the agents and their tools; this function only forwards
// each agent turn to Google's Gemini API with YOUR key, which never leaves
// the server. Set these in Vercel → Project → Settings → Environment Variables:
//   GEMINI_API_KEY        (required) your key from Google AI Studio
//   GEMINI_MODEL          (optional) default "gemini-3.5-flash-lite"
//   RATE_LIMIT_PER_HOUR   (optional) requests per visitor per hour, default 150

const MODEL = process.env.GEMINI_MODEL || "gemini-3.5-flash-lite";
const LIMIT_PER_HOUR = Number(process.env.RATE_LIMIT_PER_HOUR || 150);
const MAX_SYSTEM_CHARS = 12000;
const MAX_BODY_CHARS = 200000;
const MAX_TURNS = 60;

// The tools agents may call. Fixed here on the server, so the proxy can only be
// used for Mini Paperclip agent turns (matches TOOL_DEFS in index.html).
const TOOLS = [
  { name: "list_my_issues", description: "List the open issues assigned to you. Returns id, title, status, parent.", parametersJsonSchema: { type: "object", properties: {} } },
  { name: "get_issue", description: "Read one issue in full: description, goal ancestry, comments, and child issues with their work products.", parametersJsonSchema: { type: "object", properties: { issue_id: { type: "string", description: "e.g. BRI-3" } }, required: ["issue_id"] } },
  { name: "checkout_issue", description: "Claim an issue assigned to you before working on it. Required before update_issue.", parametersJsonSchema: { type: "object", properties: { issue_id: { type: "string" } }, required: ["issue_id"] } },
  { name: "create_issue", description: "Create an issue. To delegate, set parent_id to the issue it supports and assignee_name to one of your direct reports. Assigning wakes the assignee.", parametersJsonSchema: { type: "object", properties: { title: { type: "string" }, description: { type: "string" }, assignee_name: { type: "string" }, parent_id: { type: "string" } }, required: ["title", "description"] } },
  { name: "comment", description: "Post a comment on an issue. Wakes the assignee if it is someone else.", parametersJsonSchema: { type: "object", properties: { issue_id: { type: "string" }, body: { type: "string" } }, required: ["issue_id", "body"] } },
  { name: "update_issue", description: "Change the status of an issue you have checked out. Use status 'done' with a complete markdown work_product (your deliverable) when finished. Finishing a sub-issue wakes the parent issue's owner.", parametersJsonSchema: { type: "object", properties: { issue_id: { type: "string" }, status: { type: "string", enum: ["in_progress", "in_review", "blocked", "done"] }, work_product: { type: "string" } }, required: ["issue_id", "status"] } },
  { name: "list_org_chart", description: "See every agent: name, title, manager and job.", parametersJsonSchema: { type: "object", properties: {} } },
  { name: "request_hire", description: "Ask the Board to approve hiring a new agent. Only when no existing agent can do the work.", parametersJsonSchema: { type: "object", properties: { name: { type: "string" }, title: { type: "string" }, role: { type: "string" }, job_description: { type: "string" }, monthly_budget_usd: { type: "number" }, reports_to_name: { type: "string" } }, required: ["name", "title", "job_description"] } },
];

// Best-effort limit per visitor (per server instance).
const hits = new Map();
function allow(ip) {
  const now = Date.now(), hour = 3600 * 1000;
  const list = (hits.get(ip) || []).filter(t => now - t < hour);
  if (list.length >= LIMIT_PER_HOUR) { hits.set(ip, list); return false; }
  list.push(now); hits.set(ip, list);
  if (hits.size > 5000) hits.clear();
  return true;
}

function send(res, status, obj) {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.setHeader("Cache-Control", "no-store");
  res.end(JSON.stringify(obj));
}

function validContents(contents) {
  if (!Array.isArray(contents) || contents.length === 0 || contents.length > MAX_TURNS) return false;
  return contents.every(c => c && (c.role === "user" || c.role === "model") && Array.isArray(c.parts) && c.parts.length > 0);
}

module.exports = async function handler(req, res) {
  const key = process.env.GEMINI_API_KEY;

  if (req.method === "GET") return send(res, 200, { ok: !!key, provider: "gemini", model: MODEL });
  if (req.method !== "POST") return send(res, 405, { error: "Use POST" });
  if (!key) return send(res, 503, { error: "GEMINI_API_KEY is not set on the server" });

  // Only accept calls from this site's own pages.
  const origin = req.headers.origin;
  if (origin) {
    try { if (new URL(origin).host !== req.headers.host) return send(res, 403, { error: "Not allowed from this site" }); }
    catch (e) { return send(res, 403, { error: "Not allowed" }); }
  }

  const ip = String(req.headers["x-forwarded-for"] || req.socket?.remoteAddress || "unknown").split(",")[0].trim();
  if (!allow(ip)) return send(res, 429, { error: "Hourly limit reached. Try again later." });

  let body = req.body;
  if (typeof body === "string") { try { body = JSON.parse(body); } catch (e) { return send(res, 400, { error: "Invalid JSON" }); } }
  if (!body || typeof body !== "object") return send(res, 400, { error: "Missing body" });
  if (JSON.stringify(body).length > MAX_BODY_CHARS) return send(res, 413, { error: "Request too large" });

  const system = String(body.system || "").slice(0, MAX_SYSTEM_CHARS);
  if (!validContents(body.contents)) return send(res, 400, { error: "Invalid contents" });

  const payload = {
    systemInstruction: { parts: [{ text: "You are an agent inside Mini Paperclip, a simulated company run by AI agents. Act only through the provided tools and keep deliverables concise.\n\n" + system }] },
    contents: body.contents,
    tools: [{ functionDeclarations: TOOLS }],
    generationConfig: { maxOutputTokens: 4096 },
  };

  try {
    const r = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(MODEL)}:generateContent`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-goog-api-key": key },
      body: JSON.stringify(payload),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      const msg = (data && data.error && data.error.message) || ("Gemini returned " + r.status);
      return send(res, r.status === 429 ? 429 : 502, { error: msg });
    }
    return send(res, 200, { candidates: data.candidates || [], usageMetadata: data.usageMetadata || {}, model: MODEL });
  } catch (e) {
    return send(res, 502, { error: "Could not reach Gemini" });
  }
};
