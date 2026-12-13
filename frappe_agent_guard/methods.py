# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

"""Method control for agents.

The guard governs documents through their lifecycle events. A whitelisted
method can write to the database without firing any of them (doc.db_set,
frappe.db.set_value, raw SQL), so the document policy never sees what happens
inside it. This module decides which methods an agent may call at all.

It runs as an auth hook: after Frappe knows who is calling (session cookie,
API token or OAuth bearer) and before the request is routed. It covers every
way a method is reached: /api/method, /api/v2/method, document methods over
both REST versions, run_doc_method, the old ``cmd`` form field, and the
call_method / call_document_method tools of the MCP server.
"""

import fnmatch
import json

import frappe
from frappe import _

from frappe_agent_guard import guard

# Methods that only read, or that write through the normal document lifecycle,
# where the document policy already applies. Always allowed.
SAFE_METHODS = frozenset(
	{
		"frappe.client.get",
		"frappe.client.get_list",
		"frappe.client.get_value",
		"frappe.client.get_count",
		"frappe.client.get_single_value",
		"frappe.client.validate_link",
		"frappe.client.insert",
		"frappe.client.insert_many",
		"frappe.client.save",
		"frappe.client.set_value",
		"frappe.client.submit",
		"frappe.client.cancel",
		"frappe.client.delete",
		"frappe.auth.get_logged_user",
		"frappe.desk.search.search_link",
		"frappe.desk.search.search_widget",
		"frappe.desk.reportview.get",
		"frappe.desk.reportview.get_list",
		"frappe.desk.reportview.get_count",
		"frappe.desk.form.load.getdoc",
		"frappe.desk.form.load.getdoctype",
		"frappe.ping",
		"ping",
		"login",
		"logout",
		"upload_file",
		"frappe.handler.upload_file",
	}
)

# Document methods that run the document lifecycle (before_submit, before_cancel).
SAFE_DOCUMENT_METHODS = frozenset({"submit", "cancel"})

RUN_DOC_METHOD = ("run_doc_method", "frappe.handler.run_doc_method", "frappe.api.v2.run_doc_method")


def check_request():
	"""Auth hook: refuse a method call the agent's profile does not allow."""
	if frappe.session.user not in guard._agent_users():
		return  # not an agent: one cached lookup and out
	if not guard._settings()["enabled"]:
		return
	profile = guard.current_agent_profile()
	if not profile or profile.enforcement_mode == "Disabled":
		return

	request = frappe.local.request
	calls = requested_calls(request.path, frappe.local.form_dict, _body(request))
	for call in calls:
		if is_allowed(profile, call["method"]):
			if call["method"] not in SAFE_METHODS and not _is_safe_document_method(call["method"]):
				_record(profile, call, "Allowed", "Allowed by the agent's method list")
			continue

		if profile.enforcement_mode == "Monitor":
			_record(profile, call, "Monitored", "Monitor mode: not blocked")
			continue

		reason = _("Method {0} is not on this agent's allowed methods.").format(call["method"])
		_record(profile, call, "Blocked", reason)
		frappe.throw(
			_("Agent Guard blocked this call: {0}").format(reason),
			frappe.PermissionError,
			title=_("Blocked by Agent Guard"),
		)


def is_allowed(profile, method: str) -> bool:
	if method in SAFE_METHODS or _is_safe_document_method(method):
		return True
	if profile.get("method_action") == "Allow":
		return True
	return any(fnmatch.fnmatchcase(method, rule) for rule in allowed_rules(profile))


def allowed_rules(profile) -> list[str]:
	return [line.strip() for line in (profile.get("allowed_methods") or "").splitlines() if line.strip()]


def _is_safe_document_method(method: str) -> bool:
	doctype, sep, name = method.rpartition(":")
	return bool(sep and doctype) and name in SAFE_DOCUMENT_METHODS


# --------------------------------------------------------------------------- #
# Working out what the request calls
# --------------------------------------------------------------------------- #
def requested_calls(path: str, form: dict, body) -> list[dict]:
	"""Every method this request would run, as {"method", "doctype", "name"}.

	A plain method is its dotted path; a document method is "DocType:method".
	"""
	calls = []
	form = form or {}
	if form.get("cmd"):
		calls += _rpc(form.get("cmd"), form)

	parts = [p for p in (path or "").split("/") if p]
	if not parts or parts[0] != "api":
		return calls
	parts = parts[1:]
	version = "v1"
	if parts and parts[0] in ("v1", "v2"):
		version = parts.pop(0)
	if not parts:
		return calls
	kind = parts[0]

	if kind == "method" and len(parts) >= 2:
		if version == "v2" and len(parts) == 3:
			calls.append(_controller_function(parts[1], parts[2]))  # /method/<doctype>/<method>
		else:
			calls += _rpc("/".join(parts[1:]), form)

	elif version == "v2" and kind == "document" and len(parts) >= 5 and parts[-2] == "method":
		calls.append(_document_call(parts[1], "/".join(parts[2:-2]), parts[-1]))

	elif version == "v1" and kind == "resource" and len(parts) >= 3 and form.get("run_method"):
		calls.append(_document_call(parts[1], "/".join(parts[2:]), form.get("run_method")))

	elif version == "v2" and kind == "mcp":
		calls += _mcp_calls(body)

	return calls


def _rpc(method: str, form: dict) -> list[dict]:
	if method in RUN_DOC_METHOD:
		document = form.get("docs") or form.get("document")
		doctype, name = form.get("dt"), form.get("dn")
		if document:
			try:
				data = frappe.parse_json(document)
				doctype, name = data.get("doctype"), data.get("name")
			except Exception:
				pass
		return [_document_call(doctype or "", name, form.get("method") or "")]
	return [{"method": method, "doctype": None, "name": None}]


def _document_call(doctype: str, name, method: str) -> dict:
	return {"method": f"{doctype}:{method}", "doctype": doctype or None, "name": name or None}


def _controller_function(doctype: str, method: str) -> dict:
	"""/api/v2/method/<doctype>/<method> runs a function in the doctype's module."""
	try:
		from frappe.modules.utils import load_doctype_module

		path = f"{load_doctype_module(doctype).__name__}.{method}"
	except Exception:
		path = f"{doctype}.{method}"
	return {"method": path, "doctype": None, "name": None}


def _mcp_calls(body) -> list[dict]:
	messages = body if isinstance(body, list) else [body]
	calls = []
	for message in messages:
		if not isinstance(message, dict) or message.get("method") != "tools/call":
			continue
		params = message.get("params") or {}
		args = params.get("arguments") or {}
		if params.get("name") == "call_method":
			calls += _rpc(args.get("method") or "", args.get("args") or {})
		elif params.get("name") == "call_document_method":
			calls.append(_document_call(args.get("doctype") or "", args.get("name"), args.get("method") or ""))
	return calls


def _body(request):
	if request.method != "POST" or not request.path.rstrip("/").endswith("/mcp"):
		return None
	try:
		return json.loads(request.get_data(as_text=True) or "null")
	except ValueError:
		return None


# --------------------------------------------------------------------------- #
# Audit
# --------------------------------------------------------------------------- #
def _record(profile, call, decision, reason):
	# A block throws and rolls the request back, so this goes through the same
	# queue (with its after-rollback fallback) as blocked document actions.
	guard._persist(
		"record_block",
		agent_profile=profile.name,
		user=frappe.session.user,
		operation="call",
		decision=decision,
		document_type=call.get("doctype"),
		document_name=call.get("name"),
		reason=reason,
		diff=f"Call {call['method']}",
	)
