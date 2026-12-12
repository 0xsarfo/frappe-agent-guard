// Copyright (c) 2026, Elliot Brenya Sarfo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Agent Action Request", {
	refresh(frm) {
		if (frm.doc.status !== "Pending") {
			return;
		}

		frm.add_custom_button(__("Approve & Apply"), () => {
			frappe.prompt(
				[{ fieldtype: "Small Text", fieldname: "note", label: __("Note (optional)") }],
				(values) => {
					frm.call({
						doc: frm.doc,
						method: "approve",
						args: { note: values.note },
						freeze: true,
						freeze_message: __("Applying the agent's action..."),
						// A refused approval (expired or outdated) closes the request
						// on the server: reload so the new status shows.
						error: () => frm.reload_doc(),
					}).then((r) => {
						frappe.show_alert({
							message: __("Applied as {0}", [r.message]),
							indicator: "green",
						});
						frm.reload_doc();
					});
				},
				__("Approve this action?"),
				__("Approve & Apply")
			);
		}).addClass("btn-primary");

		frm.add_custom_button(__("Reject"), () => {
			frappe.prompt(
				[{ fieldtype: "Small Text", fieldname: "note", label: __("Reason") }],
				(values) => {
					frm.call({
						doc: frm.doc,
						method: "reject",
						args: { note: values.note },
						freeze: true,
					}).then(() => frm.reload_doc());
				},
				__("Reject this action?"),
				__("Reject")
			);
		});
	},
});
