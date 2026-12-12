# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

"""Read control for agents.

Frappe calls this for single-document permission checks (which is what the MCP
server's read tools use). We only have an opinion when the session user is a
registered agent and the policy denies reading that doctype; otherwise we
return None and let Frappe's own permission system decide.
"""

import frappe

from frappe_agent_guard import guard


def has_permission(doc, ptype=None, user=None):
	if ptype != "read":
		return None
	if doc is None or getattr(doc, "doctype", None) in guard.SKIP_DOCTYPES:
		return None
	if not guard._settings()["enabled"]:
		return None

	profile = guard.current_agent_profile()
	if not profile or profile.enforcement_mode in ("Disabled", "Monitor"):
		return None

	level = guard._policy_level(profile, doc.doctype, "read")
	if level == "Deny":
		return False
	return None
