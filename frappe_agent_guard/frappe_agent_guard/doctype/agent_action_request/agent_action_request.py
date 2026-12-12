# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class AgentActionRequest(Document):
	@frappe.whitelist()
	def approve(self, note: str | None = None):
		"""Approve the request and apply the agent's proposed change server-side."""
		self._guard_pending()
		self.db_set("status", "Approved")
		self.db_set("decided_by", frappe.session.user)
		self.db_set("decided_on", now_datetime())
		if note:
			self.db_set("decision_note", note)

		try:
			applied_name = self._apply()
		except Exception:
			self.db_set("status", "Failed")
			self.db_set("decision_note", (note or "") + "\n" + frappe.get_traceback(with_context=False))
			frappe.db.commit()
			raise

		self.db_set("status", "Applied")
		self.db_set("applied_document", applied_name)
		_log(self, "Approved", f"Approved by {frappe.session.user}; applied as {applied_name}")
		return applied_name

	@frappe.whitelist()
	def reject(self, note: str | None = None):
		self._guard_pending()
		self.db_set("status", "Rejected")
		self.db_set("decided_by", frappe.session.user)
		self.db_set("decided_on", now_datetime())
		if note:
			self.db_set("decision_note", note)
		_log(self, "Rejected", f"Rejected by {frappe.session.user}")

	def _guard_pending(self):
		if self.status != "Pending":
			frappe.throw(_("This request is {0}, not Pending.").format(frappe.bold(self.status)))

	def _apply(self) -> str:
		"""Re-run the agent's intended operation, bypassing the guard once."""
		payload = json.loads(self.proposed_payload or "{}")
		frappe.flags.agent_guard_bypass = True
		try:
			if self.operation == "create":
				doc = frappe.get_doc(payload)
				doc.insert()
				return doc.name
			if self.operation == "write":
				doc = frappe.get_doc(self.document_type, self.document_name)
				doc.update(payload)
				doc.save()
				return doc.name
			if self.operation == "submit":
				doc = frappe.get_doc(self.document_type, self.document_name)
				if payload:
					doc.update(payload)
				doc.submit()
				return doc.name
			if self.operation == "cancel":
				doc = frappe.get_doc(self.document_type, self.document_name)
				doc.cancel()
				return doc.name
			if self.operation == "delete":
				frappe.delete_doc(self.document_type, self.document_name)
				return self.document_name
			frappe.throw(_("Unknown operation {0}").format(self.operation))
		finally:
			frappe.flags.agent_guard_bypass = False


def _log(request, decision, reason):
	frappe.get_doc(
		{
			"doctype": "Agent Action Log",
			"agent_profile": request.agent_profile,
			"user": request.user,
			"operation": request.operation,
			"decision": decision,
			"document_type": request.document_type,
			"document_name": request.applied_document or request.document_name,
			"request": request.name,
			"reason": reason,
			"changes": request.proposed_payload,
		}
	).insert(ignore_permissions=True)


def expire_stale_requests():
	"""Scheduled: mark pending requests past their expiry as Expired."""
	stale = frappe.get_all(
		"Agent Action Request",
		filters={"status": "Pending", "expires_on": ["<", now_datetime()]},
		pluck="name",
	)
	for name in stale:
		frappe.db.set_value("Agent Action Request", name, "status", "Expired")
