# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

# The bucket policy of a production invoice bucket caps the remaining retention at 4018 days
# (11 years from year end), so a mistyped value fails at the policy instead of locking for ever.
MAX_RETENTION_YEARS = 10


class ArchiveSettings(Document):
	def validate(self):
		if self.key_prefix:
			self.key_prefix = self.key_prefix.strip().lstrip("/")
			if self.key_prefix and not self.key_prefix.endswith("/"):
				self.key_prefix += "/"
		years = cint(self.retention_years)
		if not 1 <= years <= MAX_RETENTION_YEARS:
			frappe.throw(_("Retention must be between 1 and {0} years.").format(MAX_RETENTION_YEARS))
		doc_years = cint(self.get("document_retention_years"))
		if doc_years != 0 and not 1 <= doc_years <= MAX_RETENTION_YEARS:
			frappe.throw(
				_("Document retention must be 0 (inherit) or between 1 and {0} years.").format(
					MAX_RETENTION_YEARS
				)
			)
		if not 0 <= cint(self.sample_percent) <= 100:
			frappe.throw(_("Sample must be between 0 and 100 %."))
		if cint(self.test_lock_days) < 0:
			frappe.throw(_("Test lock cannot be negative."))
		if cint(self.get("lock_documents")) and not self.bucket_documents:
			frappe.throw(_("Set the document bucket before enabling document bucket locking."))
		seen = set()
		for row in self.companies:
			row.prefix = (row.prefix or "").strip().strip("/")
			if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", row.prefix):
				frappe.throw(
					_("Prefix {0}: use lowercase letters, digits, dot, dash or underscore.").format(
						row.prefix
					)
				)
			if row.company in seen:
				frappe.throw(_("Company {0} is listed twice.").format(row.company))
			seen.add(row.company)
		if self.enabled:
			if not self.bucket_invoices:
				frappe.throw(_("Set the invoice bucket before enabling the archive."))
			if not self.companies:
				frappe.throw(_("Add a prefix for at least one company before enabling the archive."))
			if self.mode == "Production" and not self.start_date:
				frappe.throw(_("Production mode needs an 'Archive From' date."))
