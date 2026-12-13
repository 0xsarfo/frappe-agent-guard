# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

app_name = "frappe_agent_guard"
app_title = "Frappe Agent Guard"
app_publisher = "Elliot Brenya Sarfo"
app_description = "Scope, log, and approve what AI agents do in Frappe/ERPNext."
app_email = "hello@trustcheckapp.com"
app_license = "mit"
required_apps = ["frappe"]

# Govern every write a document makes. The handlers return immediately unless
# the acting user is a registered agent, so the cost on normal traffic is one
# cache lookup.
doc_events = {
	"*": {
		"before_insert": "frappe_agent_guard.guard.on_create",
		"before_save": "frappe_agent_guard.guard.on_update",
		"before_submit": "frappe_agent_guard.guard.on_submit",
		"before_cancel": "frappe_agent_guard.guard.on_cancel",
		"on_trash": "frappe_agent_guard.guard.on_delete",
	}
}

# Method control: runs once Frappe knows who is calling, before routing.
auth_hooks = ["frappe_agent_guard.methods.check_request"]

# Read control for agents (single-document reads, e.g. MCP get_doc).
has_permission = {
	"*": "frappe_agent_guard.permissions.has_permission",
}

scheduler_events = {
	"hourly": [
		"frappe_agent_guard.frappe_agent_guard.doctype.agent_action_request.agent_action_request.expire_stale_requests",
	],
}

# Clear the guard's caches when the agent/user list could have changed.
doc_events.setdefault("User", {})
