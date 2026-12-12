# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

"""Read control for agents.

Frappe calls this for single-document permission checks (which is what the MCP
server's read tools use). We only ever want to *deny* reading a document whose
policy forbids it; for everything else we must step aside.

Frappe's ``has_controller_permissions`` treats a controller ``has_permission``
hook as able to deny but never to grant: it walks every registered hook and the
first falsy return (``False`` *or* ``None``) denies the action. So to step aside
we must return ``True`` -- returning ``None`` would deny every write on every
doctype for every non-Administrator user, since this hook is registered on "*".
We return ``False`` only to block a read the policy denies.
"""

import frappe

from frappe_agent_guard import guard


def has_permission(doc, ptype=None, user=None):
	# Only reads can be denied here; writes are governed in guard._enforce.
	if ptype != "read":
		return True
	if doc is None or getattr(doc, "doctype", None) in guard.SKIP_DOCTYPES:
		return True
	if not guard._settings()["enabled"]:
		return True

	profile = guard.current_agent_profile()
	if not profile or profile.enforcement_mode in ("Disabled", "Monitor"):
		return True

	# Deny only when the policy says so; otherwise step aside.
	return guard._policy_level(profile, doc.doctype, "read") != "Deny"
