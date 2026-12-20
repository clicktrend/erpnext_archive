app_name = "erpnext_archive"
app_title = "Archive"
app_publisher = "Adomio and contributors"
app_description = "Archive ERPNext invoices once, unchanged, in S3 with Object Lock — the PDF the customer got is the PDF that is kept."
app_email = "mitgravur@gmail.com"
app_license = "gpl-3.0"

required_apps = ["erpnext"]

# Render the PDF once on submit (synchronously, so a mail sent in the same request can carry
# exactly this file), upload it in a job after the commit. Cancelling never deletes anything.
doc_events = {
	"Sales Invoice": {
		"on_submit": "erpnext_archive.invoice.on_submit",
		"on_cancel": "erpnext_archive.invoice.on_cancel",
	},
}

# Daily reconciliation: every invoice that should be archived has an object with the same
# checksum (and lock). Missing objects are uploaded from the stored file, never re-rendered.
scheduler_events = {
	"daily": [
		"erpnext_archive.reconcile.run",
	],
}

# "Archive now" on submitted invoices that are not uploaded yet.
doctype_js = {"Sales Invoice": "public/js/sales_invoice.js"}

# Seam for apps that send invoices: they call every function listed under this hook name
# (``frappe.get_hooks("invoice_pdf_provider")``) and use the first non-empty result instead
# of ``frappe.attach_print``. No app imports erpnext_archive.
invoice_pdf_provider = ["erpnext_archive.invoice.provide_invoice_pdf"]

# Multi-attachment seam (e.g. XRechnung XML + PDF, or single hybrid ZUGFeRD/plain PDF).
invoice_attachments_provider = ["erpnext_archive.invoice.provide_invoice_attachments"]

# Custom fields on Sales Invoice are (re-)created on every migrate, not shipped as fixtures.
after_install = "erpnext_archive.install.after_install"
after_migrate = "erpnext_archive.install.after_migrate"
