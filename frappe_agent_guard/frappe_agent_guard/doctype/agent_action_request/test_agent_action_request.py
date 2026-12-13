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

	def test_expiry_counts_from_when_the_agent_asked(self):
		frappe.set_user(AGENT)
		note = make_note()
		doc = frappe.get_doc("Note", note.name)
		doc.content = "agent edit"
		asked = now_datetime()
		with patch("frappe.enqueue") as enqueue:
			with self.assertRaises(frappe.ValidationError):
				doc.save()
		frappe.set_user("Administrator")

		from frappe_agent_guard.guard import _settings

		queued = [c.kwargs for c in enqueue.call_args_list if c.args[0].endswith("create_request")][0]
		expected = add_to_date(asked, hours=_settings()["expiry_hours"])
		self.assertLess(abs((frappe.utils.get_datetime(queued["expires_on"]) - expected).total_seconds()), 60)

	def test_request_survives_when_job_queue_is_down(self):
		"""Redis down: the agent still gets the guard's message and the request is still written."""
		from redis.exceptions import ConnectionError as RedisConnectionError

		frappe.set_user(AGENT)
		note = make_note()
		frappe.db.commit()  # the rollback below must not take the note with it

		doc = frappe.get_doc("Note", note.name)
		doc.content = "agent edit while queue is down"
		with patch("frappe.enqueue", side_effect=RedisConnectionError("queue down")):
			with self.assertRaises(frappe.ValidationError) as raised:
				doc.save()
		self.assertIn("Agent Guard", str(raised.exception))

		frappe.db.rollback()  # what the web request does after the throw
		frappe.set_user("Administrator")

		req = frappe.db.get_value(
			"Agent Action Request",
			{"document_name": note.name, "user": AGENT, "status": "Pending"},
			["name", "base_modified"],
			as_dict=True,
		)
		self.assertTrue(req)
		self.assertEqual(frappe.utils.get_datetime(req.base_modified), frappe.utils.get_datetime(note.modified))
		self.assertEqual(frappe.db.get_value("Note", note.name, "content"), note.content)
		log_reason = frappe.db.get_value("Agent Action Log", {"request": req.name}, "reason")
		self.assertIn("job queue unreachable", log_reason)

		errors = frappe.get_all(
			"Error Log",
			filters={"method": "Agent Guard: job queue unreachable", "error": ["like", f"%{note.name}%"]},
			pluck="name",
		)
		self.assertEqual(len(errors), 1)
		frappe.db.delete("Error Log", {"name": ["in", errors]})
		frappe.db.commit()

	def _set_note_policy(self, **levels):
		profile = frappe.get_doc("Agent Profile", PROFILE)
		row = next(r for r in profile.policies if r.document_type == "Note")
		row.update(levels)
		profile.save(ignore_permissions=True)
		frappe.db.commit()

	def test_approve_refused_when_policy_changed_to_deny(self):
		"""An admin tightens the rule while the request waits: the old request must not apply."""
		note = make_note()
		req = make_request("write", note, {"content": "agent edit"}, note.modified)

		self._set_note_policy(write="Deny")
		try:
			with self.assertRaises(frappe.ValidationError):
				req.approve()
		finally:
			self._set_note_policy(write="Require Approval")

		req.reload()
		self.assertEqual(req.status, "Refused")
		self.assertIn("changed to Deny", req.decision_note)
		self.assertEqual(frappe.db.get_value("Note", note.name, "content"), "first")
		self.assertTrue(frappe.db.exists("Agent Action Log", {"request": req.name, "decision": "Refused"}))

	def test_approve_still_applies_when_policy_unchanged(self):
		note = make_note()
		req = make_request("write", note, {"content": "agent edit"}, note.modified)
		self._set_note_policy(write="Require Approval")
		req.approve()
		req.reload()
		self.assertEqual(req.status, "Applied")

	def test_cancel_request_lists_linked_documents(self):
		"""The reviewer of a cancel sees what else it reaches, not only the document itself."""
		from frappe_agent_guard import guard

		note = make_note()
		linked = [{"doctype": "Bank Transaction", "name": "BT-0001", "docstatus": 1}]
		with patch("frappe.desk.form.linked_with.collect_cancellation_blockers", return_value=(linked, False)):
			text = guard._diff_text(note, "cancel")
			summary = guard._rule_summary(frappe.get_doc("Note", note.name), "cancel")
		self.assertIn("This also affects 1 submitted document(s)", text)
		self.assertIn("Bank Transaction BT-0001 (links to it)", text)
		self.assertIn("also affects 1 linked submitted document(s)", summary)

	def test_outgoing_links_reach_submitted_targets_only(self):
		"""A payment's invoice rows count; links to non-submittable masters do not."""
		from frappe_agent_guard import guard

		note = make_note()
		with patch("frappe.desk.form.linked_with.collect_cancellation_blockers", return_value=([], False)), patch.object(
			guard, "_outgoing_links", return_value=iter([("Sales Invoice", "SINV-1"), ("Sales Invoice", "SINV-DRAFT")])
		), patch("frappe.db.get_value", side_effect=lambda dt, name, field: 1 if name == "SINV-1" else 0):
			found, truncated = guard._affected_documents(note)
		self.assertEqual(found, [("Sales Invoice", "SINV-1", "referenced by it")])
		self.assertFalse(truncated)
