# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

"""Durable writes for blocked and queued actions.

When the guard throws to stop a write, Frappe rolls back the request's
transaction — which would also discard any audit log or approval request
written inline. So those are enqueued and written here, in their own
transaction, where the rollback cannot reach them.
"""

import frappe
from frappe.utils import add_to_date, now_datetime


def record_block(**kw):
	"""Write one audit log for a blocked (denied) action."""
	try:
		frappe.get_doc(
			{
				"doctype": "Agent Action Log",
				"agent_profile": kw.get("agent_profile"),
				"user": kw.get("user"),
				"operation": kw.get("operation"),
				"decision": kw.get("decision", "Blocked"),
				"document_type": kw.get("document_type"),
				"document_name": kw.get("document_name"),
				"reason": kw.get("reason"),
				"changes": kw.get("diff"),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		frappe.log_error(title="Agent Guard: record_block failed")


def create_request(**kw):
	"""Create an approval request plus its audit log."""
	try:
		expiry_hours = int(kw.get("expiry_hours") or 24)
		request = frappe.get_doc(
			{
				"doctype": "Agent Action Request",
				"agent_profile": kw.get("agent_profile"),
				"user": kw.get("user"),
				"operation": kw.get("operation"),
				"status": "Pending",
				"document_type": kw.get("document_type"),
				"document_name": kw.get("document_name"),
				"proposed_payload": kw.get("payload"),
				"diff": kw.get("diff"),
				"summary": kw.get("summary"),
				"expires_on": add_to_date(now_datetime(), hours=expiry_hours),
				"base_modified": kw.get("base_modified"),
			}
		).insert(ignore_permissions=True)

		frappe.get_doc(
			{
				"doctype": "Agent Action Log",
				"agent_profile": kw.get("agent_profile"),
				"user": kw.get("user"),
				"operation": kw.get("operation"),
				"decision": "Pending Approval",
				"document_type": kw.get("document_type"),
				"document_name": kw.get("document_name"),
				"reason": f"Queued as {request.name}",
				"request": request.name,
				"changes": kw.get("diff"),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()

		if kw.get("ai_summaries"):
			frappe.enqueue(
				"frappe_agent_guard.ai.write_summary", queue="short", request_name=request.name
			)
	except Exception:
		frappe.log_error(title="Agent Guard: create_request failed")
