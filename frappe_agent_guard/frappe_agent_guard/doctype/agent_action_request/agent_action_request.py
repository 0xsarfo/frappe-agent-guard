# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_datetime, now_datetime


class AgentActionRequest(Document):
	@frappe.whitelist()
	def approve(self, note: str | None = None):
		"""Approve the request and apply the agent's proposed change server-side."""
		self._guard_pending()
		self._refuse_if_expired()
		self._refuse_if_outdated()
		self._refuse_if_policy_now_denies()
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
		# Lock the row and re-read the status, so two reviewers deciding at the
		# same moment cannot both pass this check: the second one waits, then
		# sees the first one's decision.
		status = frappe.db.get_value(self.doctype, self.name, "status", for_update=True)
		if status != "Pending":
			frappe.throw(_("This request is {0}, not Pending.").format(frappe.bold(status)))

	def _refuse_if_expired(self):
		if self.expires_on and get_datetime(self.expires_on) < now_datetime():
			self._close("Expired", _("Expired on {0}; not applied.").format(self.expires_on))
			frappe.throw(
				_("This request expired on {0}. Ask the agent to try again.").format(self.expires_on),
				title=_("Request Expired"),
			)

	def _refuse_if_outdated(self):
		"""Refuse when the document changed (or vanished) after the agent asked."""
		if self.operation == "create" or not self.base_modified:
			return
		current = frappe.db.get_value(self.document_type, self.document_name, "modified")
		if current is None:
			why = _("{0} {1} no longer exists.").format(self.document_type, self.document_name)
		elif get_datetime(current) != get_datetime(self.base_modified):
			why = _("{0} {1} was changed at {2}, after the agent's request (it saw the version from {3}).").format(
				self.document_type, self.document_name, current, self.base_modified
			)
		else:
			return
		self._close("Outdated", why + " " + _("Not applied."))
		frappe.throw(why + " " + _("Ask the agent to look again and resubmit."), title=_("Request Outdated"))

	def _refuse_if_policy_now_denies(self):
		"""Refuse when the agent's policy was tightened to Deny after it asked.

		The request records what the agent wanted, not the rule it was asked under.
		If an admin has since switched this action to Deny, or removed the agent's
		profile, approving must not apply it with the guard stood down.
		"""
		from frappe_agent_guard.guard import _policy_level

		if not frappe.db.exists("Agent Profile", self.agent_profile):
			why = _("Agent Profile {0} no longer exists.").format(self.agent_profile)
		else:
			profile = frappe.get_doc("Agent Profile", self.agent_profile)  # fresh, not cached
			if profile.enforcement_mode != "Enforce" or not profile.enabled:
				return
			if _policy_level(profile, self.document_type, self.operation) != "Deny":
				return
			why = _("The policy for {0} on {1} was changed to Deny after the agent asked.").format(
				self.operation, self.document_type
			)
		self._close("Refused", why + " " + _("Not applied."))
		frappe.throw(why + " " + _("Not applied."), title=_("Request Refused"))

	def _close(self, status, reason):
		"""Close the request and log why, committed so the throw that follows cannot undo it."""
		self.db_set("status", status)
		self.db_set("decided_by", frappe.session.user)
		self.db_set("decided_on", now_datetime())
		self.db_set("decision_note", reason)
		_log(self, status, reason)
		frappe.db.commit()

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
	# approve() also refuses an expired request itself, so the gap between
	# expiry and this hourly run cannot be used to approve one.
