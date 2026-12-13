# Frappe Agent Guard

Scope, log, and approve what AI agents do in Frappe and ERPNext.

Frappe v16 ships a built-in [MCP server](https://docs.frappe.io/framework/guides-integration/mcp), so an AI agent (Claude, Codex, or a Raven agent) can read and write documents on your site. Agent Guard is the layer that decides **what the agent is allowed to do, keeps a record of everything it does, and holds risky actions for a human** before they happen.

It works at the data layer, not the model layer, so it is provider-agnostic — the same whether the agent is driven by Claude, GPT, or a local model. It needs no AI API key to run.

## How it works

The MCP server runs every agent write through Frappe's normal document lifecycle, signed in as a Frappe user. Agent Guard hooks the standard document events and recognises an agent by matching the session user to an **Agent Profile**. Nothing in the MCP server is patched or wrapped, so upgrades are safe.

For a normal (non-agent) user, every handler returns after a single cache lookup, so there is no measurable cost on ordinary traffic.

## What you get

- **Agent Profile** — register the Frappe user an agent signs in as, and its policy.
- **Per-document-type policy** — for each DocType, set read/create/write/submit/cancel/delete to **Allow**, **Require Approval**, or **Deny**. Anything not listed falls back to the profile's default action.
- **Enforcement modes** — *Enforce* (act on the policy), *Monitor* (log everything, block nothing — for a safe rollout), or *Disabled*.
- **Agent Action Log** — one immutable record of every agent action: who, what, which document, the field diff, and the decision.
- **Agent Action Request** — a Require-Approval action is captured here and the write is stopped. A reviewer approves or rejects it in the Desk; on approval, Agent Guard performs the action server-side. Approval is refused, and the request closed as **Expired** or **Outdated**, when the request is past its expiry or when the document changed after the agent asked (each request records the document version the agent saw). Two reviewers approving at once cannot both apply it. The expiry counts from when the agent asked. Blocked actions and requests are written by a background job so the rollback cannot erase them; if the job queue is down, they are written straight after the rollback instead and an Error Log entry is raised.
- **Policy checked again at approval** — if an admin tightens an action to **Deny** (or removes the agent's profile) while a request waits, approving it is refused and the request is closed as **Refused**. A request never applies under a rule that no longer exists.
- **Cancel and delete show what else they reach** — the request lists every submitted document the action touches beyond the document itself: documents that link to it (a matched Bank Transaction) and submitted documents it points at (the invoices a Payment Entry is allocated to). The reviewer sees the whole change, not half of it.
- **Method control** — a whitelisted method can write to the database without document events (`doc.db_set`, `frappe.db.set_value`, raw SQL), so the document policy cannot see inside it. Agent Guard checks every method an agent calls: over `/api/method`, `/api/v2/method`, document methods on both REST versions, `run_doc_method`, and the MCP server's `call_method` and `call_document_method` tools. Methods that only read, or that write through the normal document lifecycle (`frappe.client.insert`, `submit`, `cancel` …), are always allowed. Anything else is **denied by default**: list the methods the agent needs in the profile's **Allowed Methods** (dotted paths, or `DocType:method`; `*` matches anything), or set **Other Methods** to Allow. Blocked calls get HTTP 403 and an Agent Action Log row; in Monitor mode they are logged and let through. The check runs as an auth hook, so it sees agents signed in by cookie, API token or OAuth. Treat the agent's user as an API user: the Desk itself calls many methods and will not work for it.
- **Optional AI summaries** — turn on a plain-language summary of each pending action ("submit a ₵12,000 payment to a new supplier"). Off by default; works with any provider; your key is stored encrypted in the site and never leaves it.

## Install

```bash
bench get-app https://github.com/0xsarfo/frappe-agent-guard
bench --site your-site install-app frappe_agent_guard
bench --site your-site migrate
```

## Quick start

1. Create a Frappe user for your agent (or reuse one) and connect your MCP client to it.
2. **Agent Profile** → New: set the user, pick **Monitor** first to watch what the agent does.
3. Add policy rows for the DocTypes the agent should touch.
4. Switch the profile to **Enforce** when you are happy with the rules.
5. Pending actions show up in **Agent Action Request**; approve or reject them there.

## License

MIT
