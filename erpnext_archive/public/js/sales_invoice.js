// Copyright (c) 2026, Adomio and contributors
// For license information, please see license.txt

frappe.ui.form.on("Sales Invoice", {
	refresh(frm) {
		if (frm.doc.docstatus !== 1 || frm.doc.archive_status === "Uploaded") return;
		if (!frappe.user.has_role(["Accounts Manager", "System Manager"])) return;
		frm.add_custom_button(
			__("Archive now"),
			() =>
				frappe
					.call({
						method: "erpnext_archive.invoice.archive_now",
						args: { doctype: frm.doctype, name: frm.docname },
						freeze: true,
					})
					.then(() => frm.reload_doc()),
			__("Actions")
		);
	},
});
