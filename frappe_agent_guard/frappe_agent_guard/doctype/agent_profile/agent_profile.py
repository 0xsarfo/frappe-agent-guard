# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class AgentProfile(Document):
	def validate(self):
		self._check_duplicate_policy_rows()

	def _check_duplicate_policy_rows(self):
		seen = set()
		for row in self.policies:
			if not row.document_type:
				continue
			if row.document_type in seen:
				frappe.throw(
					_("Document Type {0} is listed more than once in the policy.").format(
						frappe.bold(row.document_type)
					)
				)
			seen.add(row.document_type)

	def on_update(self):
		# The guard caches the user -> profile map; drop it when a profile changes.
		frappe.cache().delete_value("agent_guard_agent_users")

	def on_trash(self):
		frappe.cache().delete_value("agent_guard_agent_users")
