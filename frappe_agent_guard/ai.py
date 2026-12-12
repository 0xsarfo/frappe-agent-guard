# Copyright (c) 2026, Elliot Brenya Sarfo and contributors
# For license information, please see license.txt

"""Optional, best-effort plain-language summaries of a pending action.

Agent Guard never needs a model to work. This runs only when a site owner
turns on AI summaries and provides a key, and any failure is swallowed so the
approval queue keeps working with the rule-based summary.
"""

import json

import frappe


def write_summary(request_name: str):
	try:
		settings = frappe.get_cached_doc("Agent Guard Settings")
		if not settings.enable_ai_summaries:
			return
		key = settings.get_password("ai_api_key", raise_exception=False)
		if not key:
			return

		request = frappe.get_doc("Agent Action Request", request_name)
		if request.status != "Pending":
			return

		prompt = (
			"In one plain sentence for a reviewer, say what this ERP action would do "
			"and flag anything risky (money, new counterparties, deletions). "
			"Do not add a preamble.\n\n"
			f"Operation: {request.operation}\n"
			f"Document type: {request.document_type}\n"
			f"Document: {request.document_name}\n"
			f"Changes:\n{request.diff}\n"
		)

		text = _call(settings.ai_provider, settings.ai_model, key, prompt)
		if text:
			request.db_set("summary", text.strip()[:280])
	except Exception:
		frappe.log_error(title="Agent Guard AI summary failed")


def _call(provider, model, key, prompt):
	import requests

	if provider == "Claude":
		resp = requests.post(
			"https://api.anthropic.com/v1/messages",
			headers={
				"x-api-key": key,
				"anthropic-version": "2023-06-01",
				"content-type": "application/json",
			},
			data=json.dumps(
				{
					"model": model or "claude-haiku-5-5",
					"max_tokens": 120,
					"messages": [{"role": "user", "content": prompt}],
				}
			),
			timeout=20,
		)
		resp.raise_for_status()
		blocks = resp.json().get("content", [])
		return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")

	if provider == "OpenAI":
		resp = requests.post(
			"https://api.openai.com/v1/chat/completions",
			headers={"Authorization": f"Bearer {key}", "content-type": "application/json"},
			data=json.dumps(
				{
					"model": model or "gpt-4o-mini",
					"max_tokens": 120,
					"messages": [{"role": "user", "content": prompt}],
				}
			),
			timeout=20,
		)
		resp.raise_for_status()
		return resp.json()["choices"][0]["message"]["content"]

	return None
