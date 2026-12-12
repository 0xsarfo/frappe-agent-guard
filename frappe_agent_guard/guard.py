# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

"""Agent Guard enforcement engine.

The built-in Frappe MCP server runs every agent write through the normal
document lifecycle, as the Frappe user the agent signed in as. So we do not
touch the MCP server: we hook the standard document events and recognise an
agent by matching the session user to an Agent Profile.
"""

import json

import frappe
from frappe import _
from frappe.utils import add_to_date, now_datetime

# Our own doctypes must never be governed, or logging an action would recurse.
SKIP_DOCTYPES = {
	"Agent Profile",
	"Agent Policy",
	"Agent Action Log",
	"Agent Action Request",
	"Agent Guard Settings",
}

# Document metadata we do not store in a proposed payload.
_VOLATILE_FIELDS = {
	"owner",
	"creation",
	"modified",
	"modified_by",
	"docstatus",
	"idx",
	"_comments",
	"_assign",
	"_user_tags",
	"_liked_by",
	"__islocal",
	"__unsaved",
	"__onload",
}


# --------------------------------------------------------------------------- #
# Cached lookups
# --------------------------------------------------------------------------- #
def _settings():
	cached = frappe.cache().get_value("agent_guard_settings")
	if cached is not None:
		return cached
	try:
		s = frappe.get_cached_doc("Agent Guard Settings")
		data = {
			"enabled": bool(s.enabled),
			"log_reads": bool(s.log_reads),
			"expiry_hours": int(s.default_approval_expiry_hours or 24),
			"ai_summaries": bool(s.enable_ai_summaries),
		}
	except Exception:
		# Before migrate/install the single doc may not exist yet.
		data = {"enabled": True, "log_reads": False, "expiry_hours": 24, "ai_summaries": False}
	frappe.cache().set_value("agent_guard_settings", data)
	return data


def _agent_users():
	"""Map of user -> Agent Profile name for every enabled, non-disabled profile."""
	cached = frappe.cache().get_value("agent_guard_agent_users")
	if cached is not None:
		return cached
	mapping = {}
	try:
		rows = frappe.get_all(
			"Agent Profile",
			filters={"enabled": 1},
			fields=["name", "user", "enforcement_mode"],
		)
		for r in rows:
			if r.user and r.enforcement_mode != "Disabled":
				mapping[r.user] = r.name
	except Exception:
		pass
	frappe.cache().set_value("agent_guard_agent_users", mapping)
	return mapping


def current_agent_profile():
	"""Return the cached Agent Profile doc for the session user, or None."""
	profile_name = _agent_users().get(frappe.session.user)
	if not profile_name:
		return None
	try:
		return frappe.get_cached_doc("Agent Profile", profile_name)
	except Exception:
		return None


# --------------------------------------------------------------------------- #
# Policy resolution
# --------------------------------------------------------------------------- #
def _policy_level(profile, doctype, operation):
	"""Allow | Require Approval | Deny for one doctype and operation."""
	for row in profile.policies:
		if row.document_type == doctype:
			return (row.get(operation) or profile.default_action or "Require Approval")
	return profile.default_action or "Require Approval"


# --------------------------------------------------------------------------- #
# Document-event handlers (wired in hooks.py)
# --------------------------------------------------------------------------- #
def on_create(doc, method=None):
	_enforce(doc, "create")


def on_update(doc, method=None):
	# before_save also fires during insert; create is handled by on_create.
	if getattr(doc.flags, "in_insert", False):
		return
	_enforce(doc, "write")


def on_submit(doc, method=None):
	_enforce(doc, "submit")


def on_cancel(doc, method=None):
	_enforce(doc, "cancel")


def on_delete(doc, method=None):
	_enforce(doc, "delete")


def _enforce(doc, operation):
	# An approved request replays the action once with the guard stood down.
	if frappe.flags.get("agent_guard_bypass"):
		return
	if doc.doctype in SKIP_DOCTYPES:
		return
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return

	settings = _settings()
	if not settings["enabled"]:
		return

	profile = current_agent_profile()
	if not profile:
		return  # not an agent: nothing to govern

	if profile.enforcement_mode == "Monitor":
		_log(profile, doc, operation, "Monitored", reason="Monitor mode: not blocked")
		return

	level = _policy_level(profile, doc.doctype, operation)

	if level == "Allow":
		_log(profile, doc, operation, "Allowed")
		return

	if level == "Deny":
		_log(profile, doc, operation, "Blocked", reason="Denied by policy")
		frappe.throw(
			_("Agent Guard blocked this action: {0} on {1} is not permitted for agent {2}.").format(
				operation, doc.doctype, profile.name
			),
			frappe.PermissionError,
			title=_("Blocked by Agent Guard"),
		)

	# Require Approval -> queue it and stop the write.
	request = _queue_request(profile, doc, operation, settings)
	_log(profile, doc, operation, "Pending Approval", reason=f"Queued as {request}", request=request)
	frappe.throw(
		_(
			"Agent Guard queued this action for human approval: {0} on {1}. "
			"Request {2} is pending; it will apply once a reviewer approves."
		).format(operation, doc.doctype, request),
		title=_("Pending Approval"),
	)


# --------------------------------------------------------------------------- #
# Queueing and logging
# --------------------------------------------------------------------------- #
def _queue_request(profile, doc, operation, settings):
	payload = _proposed_payload(doc, operation)
	diff = _diff_text(doc, operation)
	request = frappe.get_doc(
		{
			"doctype": "Agent Action Request",
			"agent_profile": profile.name,
			"user": frappe.session.user,
			"operation": operation,
			"status": "Pending",
			"document_type": doc.doctype,
			"document_name": doc.name,
			"proposed_payload": json.dumps(payload, indent=2, default=str),
			"diff": diff,
			"summary": _rule_summary(doc, operation),
			"expires_on": add_to_date(now_datetime(), hours=settings["expiry_hours"]),
		}
	).insert(ignore_permissions=True)

	if settings["ai_summaries"]:
		frappe.enqueue(
			"frappe_agent_guard.ai.write_summary",
			queue="short",
			request_name=request.name,
		)
	return request.name


def _log(profile, doc, operation, decision, reason=None, request=None):
	frappe.get_doc(
		{
			"doctype": "Agent Action Log",
			"agent_profile": profile.name,
			"user": frappe.session.user,
			"operation": operation,
			"decision": decision,
			"document_type": doc.doctype,
			"document_name": doc.name,
			"reason": reason,
			"request": request,
			"changes": _diff_text(doc, operation),
		}
	).insert(ignore_permissions=True)


# --------------------------------------------------------------------------- #
# Payload + diff helpers
# --------------------------------------------------------------------------- #
def _clean(data: dict) -> dict:
	return {k: v for k, v in data.items() if k not in _VOLATILE_FIELDS and not k.startswith("__")}


def _proposed_payload(doc, operation) -> dict:
	if operation in ("create", "write"):
		return _clean(doc.as_dict())
	return {}  # submit / cancel / delete act on an existing document


def _diff_text(doc, operation) -> str:
	if operation == "create":
		fields = {k: v for k, v in _clean(doc.as_dict()).items() if v not in (None, "", [], 0)}
		lines = [f"{k}: {v}" for k, v in sorted(fields.items()) if not isinstance(v, list)]
		return "Create " + doc.doctype + "\n" + "\n".join(lines[:40])

	if operation == "write":
		before = doc.get_doc_before_save()
		if not before:
			return f"Update {doc.doctype} {doc.name}"
		lines = []
		for field in doc.meta.get_valid_columns():
			old, new = before.get(field), doc.get(field)
			if old != new:
				lines.append(f"{field}: {old!r} -> {new!r}")
		return f"Update {doc.doctype} {doc.name}\n" + "\n".join(lines[:40])

	return f"{operation.title()} {doc.doctype} {doc.name}"


def _rule_summary(doc, operation) -> str:
	title = doc.get_title() or doc.name or ""
	verb = {
		"create": "create a new",
		"write": "modify",
		"submit": "submit",
		"cancel": "cancel",
		"delete": "delete",
	}.get(operation, operation)
	return f"Agent wants to {verb} {doc.doctype} {title}".strip()
