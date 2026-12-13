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
_OWN_DOCTYPES = {
	"Agent Profile",
	"Agent Policy",
	"Agent Action Log",
	"Agent Action Request",
	"Agent Guard Settings",
}

# Frappe writes these as side effects of other actions, not as things an agent
# intends. Governing them is noise, so they are skipped.
_INTERNAL_DOCTYPES = {
	"Version",
	"Comment",
	"Communication",
	"Activity Log",
	"Access Log",
	"View Log",
	"Route History",
	"Notification Log",
	"Email Queue",
	"Email Queue Recipient",
	"Document Follow",
	"Scheduled Job Log",
	"Error Log",
	"DocShare",
}

# Schema and configuration doctypes. These are written by migrations, fixtures
# and app installs, never by an agent doing business work, and guarding them can
# break schema sync. They are always skipped.
_SCHEMA_DOCTYPES = {
	"DocType",
	"DocField",
	"DocPerm",
	"Custom Field",
	"Property Setter",
	"Customize Form",
	"Module Def",
	"Package",
	"Client Script",
	"Server Script",
	"Patch Log",
	"Installed Application",
}

SKIP_DOCTYPES = _OWN_DOCTYPES | _INTERNAL_DOCTYPES | _SCHEMA_DOCTYPES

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
	if (
		frappe.flags.in_install
		or frappe.flags.in_migrate
		or frappe.flags.in_patch
		or frappe.flags.in_import
	):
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

	# Deny and Require Approval both throw, which rolls back this transaction.
	# So their audit log / request are written by a background job (persist.py),
	# in a transaction the rollback cannot touch.
	diff = _diff_text(doc, operation)

	if level == "Deny":
		_persist(
			"record_block",
			agent_profile=profile.name,
			user=frappe.session.user,
			operation=operation,
			decision="Blocked",
			document_type=doc.doctype,
			document_name=doc.name,
			reason="Denied by policy",
			diff=diff,
		)
		frappe.throw(
			_("Agent Guard blocked this action: {0} on {1} is not permitted for agent {2}.").format(
				operation, doc.doctype, profile.name
			),
			frappe.PermissionError,
			title=_("Blocked by Agent Guard"),
		)

	# Require Approval -> queue it and stop the write.
	_persist(
		"create_request",
		agent_profile=profile.name,
		user=frappe.session.user,
		operation=operation,
		document_type=doc.doctype,
		document_name=doc.name,
		payload=json.dumps(_proposed_payload(doc, operation), indent=2, default=str),
		base_modified=_stored_modified(doc, operation),
		diff=diff,
		summary=_rule_summary(doc, operation),
		# The expiry counts from now, when the agent asked, not from when a worker
		# gets round to writing the request.
		expires_on=str(add_to_date(now_datetime(), hours=settings["expiry_hours"])),
		ai_summaries=settings["ai_summaries"],
	)
	frappe.throw(
		_(
			"Agent Guard queued this action for human approval: {0} on {1}. "
			"It will apply once a reviewer approves it in Agent Action Request."
		).format(operation, doc.doctype),
		title=_("Pending Approval"),
	)


# --------------------------------------------------------------------------- #
# Queueing and logging
# --------------------------------------------------------------------------- #
def _persist(method, **kw):
	"""Hand the record of a blocked or queued action to persist.py.

	The guard throws right after this, and the throw rolls back the request's
	transaction, so the record cannot be written inline. Normally it goes to a
	background job, which Frappe pushes to Redis at once (not after commit).
	If the queue cannot take it (Redis down, queue full), the record is written
	straight after the rollback instead, marked as such, with an Error Log entry,
	so a queue outage never leaves a blocked action without a trace.
	"""
	try:
		frappe.enqueue(f"frappe_agent_guard.persist.{method}", queue="short", **kw)
	except Exception:
		error = frappe.get_traceback(with_context=False)
		frappe.db.after_rollback.add(
			lambda: frappe.get_attr("frappe_agent_guard.persist.write_without_queue")(method, kw, error)
		)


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


def _stored_modified(doc, operation):
	"""The document version the agent acted on, so approval can refuse stale intent.

	Frappe loads the stored copy at the start of save/submit/cancel
	(_doc_before_save, the same copy its own "modified after you opened it" check
	uses). Reading the database here instead is wrong: validation in the same
	save may already have written the row (ERPNext's Payment Entry does).
	A delete has no before-save copy, but its doc was just loaded from the database.
	"""
	if operation == "create":
		return None
	before = doc.get_doc_before_save()
	value = before.modified if before else doc.get("modified")
	return str(value) if value else None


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

	text = f"{operation.title()} {doc.doctype} {doc.name}"
	if operation in ("cancel", "delete"):
		text += _affected_text(doc)
	return text


# --------------------------------------------------------------------------- #
# What a cancel or delete reaches beyond the document itself
# --------------------------------------------------------------------------- #
AFFECTED_LIMIT = 50


def _affected_documents(doc) -> tuple[list[tuple[str, str, str]], bool]:
	"""Submitted documents a cancel or delete of ``doc`` reaches.

	Two directions, because a reviewer who only sees the payment approves half
	of what happens:
	- documents that point at it (a Bank Transaction matched to the payment),
	  the same list Frappe's own "cancel all linked documents" dialog walks;
	- submitted documents it points at (the invoices a Payment Entry is
	  allocated to), whose balances change when it is cancelled.
	Returns (doctype, name, how) rows and whether the list was cut short.
	"""
	cached = doc.flags.get("agent_guard_affected")
	if cached is not None:
		return cached  # the diff and the summary both ask
	found, seen, truncated = [], {(doc.doctype, doc.name)}, False

	def add(doctype, name, how):
		if (doctype, name) not in seen:
			seen.add((doctype, name))
			found.append((doctype, name, how))

	try:
		from frappe.desk.form.linked_with import collect_cancellation_blockers

		docs, truncated = collect_cancellation_blockers(doc.doctype, doc.name, limit=AFFECTED_LIMIT)
		for d in docs:
			add(d["doctype"], d["name"], "links to it")
	except Exception:
		frappe.log_error(title="Agent Guard: could not list linked documents")

	for doctype, name in _outgoing_links(doc):
		if len(found) >= AFFECTED_LIMIT:
			truncated = True
			break
		if frappe.db.get_value(doctype, name, "docstatus") == 1:
			add(doctype, name, "referenced by it")

	doc.flags.agent_guard_affected = (found, truncated)
	return found, truncated


def _outgoing_links(doc):
	"""(doctype, name) of every submittable document ``doc`` or its rows link to."""
	for d in [doc, *doc.get_all_children()]:
		meta = frappe.get_meta(d.doctype)
		for df in meta.get_link_fields() + meta.get_dynamic_link_fields():
			if df.fieldname == "amended_from":
				continue
			target = df.options if df.fieldtype == "Link" else d.get(df.options)
			value = d.get(df.fieldname)
			if not (target and value) or target in SKIP_DOCTYPES:
				continue
			try:
				if not frappe.get_meta(target).is_submittable:
					continue
			except frappe.DoesNotExistError:
				continue
			yield target, value


def _affected_text(doc) -> str:
	found, truncated = _affected_documents(doc)
	if not found:
		return "\nNo other submitted documents are linked to it."
	lines = [f"- {dt} {name} ({how})" for dt, name, how in found]
	more = f"\n(more than {AFFECTED_LIMIT}: list cut short)" if truncated else ""
	return f"\nThis also affects {len(found)} submitted document(s):\n" + "\n".join(lines) + more


def _rule_summary(doc, operation) -> str:
	title = doc.get_title() or doc.name or ""
	verb = {
		"create": "create a new",
		"write": "modify",
		"submit": "submit",
		"cancel": "cancel",
		"delete": "delete",
	}.get(operation, operation)
	summary = f"Agent wants to {verb} {doc.doctype} {title}".strip()
	if operation in ("cancel", "delete"):
		found, truncated = _affected_documents(doc)
		if found:
			summary += f" (also affects {len(found)}{'+' if truncated else ''} linked submitted document(s))"
	return summary
