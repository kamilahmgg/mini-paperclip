# Mini Paperclip on Vercel (Gemini agents)

This folder is the Vercel version of Mini Paperclip. The page is the same as
`docs/index.html`; when it finds `api/agent.js` running next to it, the agents
think with Google's Gemini instead of the demo script.

`api/agent.js` keeps the Gemini API key on the server. Set these in
Vercel → Project → Settings → Environment Variables:

| Name | Required | What it does |
|---|---|---|
| `GEMINI_API_KEY` | yes | Your key from Google AI Studio |
| `GEMINI_MODEL` | no | Defaults to `gemini-3.5-flash-lite` |
| `RATE_LIMIT_PER_HOUR` | no | AI calls per visitor per hour, default 150 |

When importing the repo in Vercel, set **Root Directory** to `vercel`.
