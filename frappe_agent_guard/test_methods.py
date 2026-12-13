# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

"""Method control: which calls a request makes, and which an agent may make."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from frappe_agent_guard import methods


def profile(action="Deny", allowed=""):
	return frappe._dict(method_action=action, allowed_methods=allowed)


class TestRequestedCalls(UnitTestCase):
	def calls(self, path, form=None, body=None):
		return [c["method"] for c in methods.requested_calls(path, frappe._dict(form or {}), body)]

	def test_v1_and_v2_method_paths(self):
		self.assertEqual(self.calls("/api/method/erpnext.x.y"), ["erpnext.x.y"])
		self.assertEqual(self.calls("/api/v1/method/erpnext.x.y"), ["erpnext.x.y"])
		self.assertEqual(self.calls("/api/v2/method/erpnext.x.y"), ["erpnext.x.y"])

	def test_v2_doctype_module_function(self):
		with patch("frappe.modules.utils.load_doctype_module", return_value=frappe._dict(__name__="app.mod.note")):
			self.assertEqual(self.calls("/api/v2/method/Note/do_it"), ["app.mod.note.do_it"])

	def test_document_methods(self):
		self.assertEqual(self.calls("/api/v2/document/Payment Entry/ACC-PAY-1/method/set_status"), ["Payment Entry:set_status"])
		self.assertEqual(self.calls("/api/v2/document/Item/A/B/method/x"), ["Item:x"])
		self.assertEqual(self.calls("/api/resource/Payment Entry/ACC-PAY-1", {"run_method": "set_status"}), ["Payment Entry:set_status"])

	def test_run_doc_method_and_cmd(self):
		self.assertEqual(
			self.calls("/api/method/run_doc_method", {"docs": '{"doctype": "Payment Entry", "name": "P1"}', "method": "x"}),
			["Payment Entry:x"],
		)
		self.assertEqual(self.calls("/", {"cmd": "erpnext.x.y"}), ["erpnext.x.y"])

	def test_document_rest_is_not_a_method_call(self):
		self.assertEqual(self.calls("/api/v2/document/Payment Entry"), [])
		self.assertEqual(self.calls("/api/resource/Payment Entry/P1"), [])
		self.assertEqual(self.calls("/app/payment-entry"), [])

	def test_mcp_tool_calls(self):
		body = [
			{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "call_method", "arguments": {"method": "erpnext.x.y"}}},
			{
				"jsonrpc": "2.0",
				"id": 2,
				"method": "tools/call",
				"params": {"name": "call_document_method", "arguments": {"doctype": "Journal Entry", "name": "J1", "method": "submit"}},
			},
			{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_document", "arguments": {}}},
			{"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
		]
		self.assertEqual(self.calls("/api/v2/mcp", body=body), ["erpnext.x.y", "Journal Entry:submit"])


class TestIsAllowed(UnitTestCase):
	def test_safe_methods_always_allowed(self):
		self.assertTrue(methods.is_allowed(profile(), "frappe.client.get_list"))
		self.assertTrue(methods.is_allowed(profile(), "Payment Entry:submit"))
		self.assertTrue(methods.is_allowed(profile(), "Payment Entry:cancel"))

	def test_other_methods_denied_by_default(self):
		self.assertFalse(methods.is_allowed(profile(), "erpnext.accounts.utils.reconcile"))
		self.assertFalse(methods.is_allowed(profile(), "Payment Entry:rename"))
		self.assertFalse(methods.is_allowed(profile(), "frappe.client.rename_doc"))

	def test_allowed_list_and_wildcards(self):
		p = profile(allowed="erpnext.accounts.utils.get_balance_on\nPayment Entry:get_*\n")
		self.assertTrue(methods.is_allowed(p, "erpnext.accounts.utils.get_balance_on"))
		self.assertTrue(methods.is_allowed(p, "Payment Entry:get_outstanding"))
		self.assertFalse(methods.is_allowed(p, "Payment Entry:set_status"))

	def test_allow_all(self):
		self.assertTrue(methods.is_allowed(profile("Allow"), "anything.at.all"))
