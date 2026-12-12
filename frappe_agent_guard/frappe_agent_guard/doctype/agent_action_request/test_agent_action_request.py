# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

"""Approval freshness: expired, outdated and double approvals are refused.

Uses the core Note doctype so the tests need nothing but Frappe. approve() and
the refusals commit on purpose (the status must survive the throw), so every
record made here is removed again in tearDownClass.
"""

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime

AGENT = "agent-guard-test@example.com"
PROFILE = "Agent Guard Test Agent"
PREFIX = "AG freshness test"


def make_note(content="first"):
	return frappe.get_doc({"doctype": "Note", "title": f"{PREFIX} {frappe.generate_hash(length=6)}", "content": content}).insert()


def make_request(operation, note=None, payload=None, base_modified=None, expires_in_hours=24):
	return frappe.get_doc(
		{
			"doctype": "Agent Action Request",
			"agent_profile": PROFILE,
			"user": AGENT,
			"operation": operation,
			"status": "Pending",
			"document_type": "Note",
			"document_name": note.name if note else None,
			"proposed_payload": json.dumps(payload or {}),
			"expires_on": add_to_date(now_datetime(), hours=expires_in_hours),
			"base_modified": base_modified,
		}
	).insert(ignore_permissions=True)


class TestAgentActionRequest(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		if not frappe.db.exists("User", AGENT):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": AGENT,
					"first_name": "Guard Test Agent",
					"send_welcome_email": 0,
					"roles": [{"role": "System Manager"}],
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Agent Profile", PROFILE):
			frappe.get_doc(
				{
					"doctype": "Agent Profile",
					"agent_name": PROFILE,
					"user": AGENT,
					"enabled": 1,
					"enforcement_mode": "Enforce",
					"default_action": "Require Approval",
					# Create is allowed so the agent can own a Note (Note write is owner-only).
					"policies": [{"document_type": "Note", "create": "Allow", "write": "Require Approval"}],
				}
			).insert(ignore_permissions=True)
		frappe.cache().delete_value("agent_guard_agent_users")
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.delete("Agent Action Log", {"user": AGENT})
		frappe.db.delete("Agent Action Request", {"user": AGENT})
		frappe.db.delete("Note", {"title": ["like", f"{PREFIX}%"]})
		frappe.db.delete("Agent Policy", {"parent": PROFILE})
		frappe.db.delete("Agent Profile", {"name": PROFILE})
		frappe.delete_doc("User", AGENT, force=True, ignore_permissions=True)
		frappe.cache().delete_value("agent_guard_agent_users")
		frappe.db.commit()
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_guard_records_the_version_the_agent_saw(self):
		frappe.set_user(AGENT)
		note = make_note()  # create: Allow
		seen = frappe.db.get_value("Note", note.name, "modified")

		doc = frappe.get_doc("Note", note.name)
		doc.content = "agent edit"
		with patch("frappe.enqueue") as enqueue:
			with self.assertRaises(frappe.ValidationError):
				doc.save()
		frappe.set_user("Administrator")

		queued = [c.kwargs for c in enqueue.call_args_list if c.args[0].endswith("create_request")]
		self.assertEqual(len(queued), 1)
		self.assertEqual(queued[0]["operation"], "write")
		self.assertEqual(frappe.utils.get_datetime(queued[0]["base_modified"]), seen)

	def test_version_ignores_writes_made_during_the_same_save(self):
		"""ERPNext validation can write the row mid-save; the version must still be the one the agent saw."""
		frappe.set_user(AGENT)
		note = make_note()
		seen = frappe.db.get_value("Note", note.name, "modified")

		def validate_that_writes(doc, *args, **kwargs):
			frappe.db.set_value("Note", doc.name, "public", 1)  # bumps modified in this transaction

		doc = frappe.get_doc("Note", note.name)
		doc.content = "agent edit"
		with patch("frappe.enqueue") as enqueue, patch.object(type(doc), "validate", validate_that_writes, create=True):
			with self.assertRaises(frappe.ValidationError):
				doc.save()
		frappe.set_user("Administrator")

		queued = [c.kwargs for c in enqueue.call_args_list if c.args[0].endswith("create_request")]
		self.assertEqual(frappe.utils.get_datetime(queued[0]["base_modified"]), seen)

	def test_unchanged_write_applies(self):
		note = make_note()
		req = make_request("write", note, {"content": "agent edit"}, note.modified)
		req.approve()
		req.reload()
		self.assertEqual(req.status, "Applied")
		self.assertEqual(frappe.db.get_value("Note", note.name, "content"), "agent edit")

	def test_write_refused_when_document_changed_after_request(self):
		note = make_note()
		req = make_request("write", note, {"content": "agent edit"}, note.modified)

		human = frappe.get_doc("Note", note.name)
		human.content = "human edit"
		human.save()

		with self.assertRaises(frappe.ValidationError):
			req.approve()
		req.reload()
		self.assertEqual(req.status, "Outdated")
		self.assertEqual(frappe.db.get_value("Note", note.name, "content"), "human edit")
		self.assertTrue(
			frappe.db.exists("Agent Action Log", {"request": req.name, "decision": "Outdated"})
		)

	def test_write_refused_when_document_deleted(self):
		note = make_note()
		req = make_request("write", note, {"content": "agent edit"}, note.modified)
		frappe.delete_doc("Note", note.name)

		with self.assertRaises(frappe.ValidationError):
			req.approve()
		req.reload()
		self.assertEqual(req.status, "Outdated")

	def test_expired_request_refused_before_hourly_job(self):
		req = make_request("create", payload={"doctype": "Note", "title": f"{PREFIX} late"}, expires_in_hours=-1)

		with self.assertRaises(frappe.ValidationError):
			req.approve()
		req.reload()
		self.assertEqual(req.status, "Expired")
		self.assertFalse(frappe.db.exists("Note", {"title": f"{PREFIX} late"}))

	def test_second_approve_refused(self):
		req = make_request("create", payload={"doctype": "Note", "title": f"{PREFIX} once"})
		req.approve()

		stale_copy = frappe.get_doc("Agent Action Request", req.name)
		stale_copy.status = "Pending"  # as if loaded before the first approval landed
		with self.assertRaises(frappe.ValidationError):
			stale_copy.approve()
		self.assertEqual(frappe.db.count("Note", {"title": f"{PREFIX} once"}), 1)
