# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class AgentGuardSettings(Document):
	def on_update(self):
		# Settings changes affect every request: clear the cached snapshot.
		frappe.cache().delete_value("agent_guard_settings")
