# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Integration tests: render once, upload, provider, daily check.

S3 is replaced by an in-memory store with the same rules (the real storage rules are tested
against moto in ``tests/test_storage.py``). ``frappe.attach_print`` is replaced too, so the tests
need no PDF engine and can count renders. Each test runs inside a savepoint.
"""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import getdate, nowdate

from erpnext_archive import documents, invoice, reconcile
from erpnext_archive.storage import ChecksumMismatch, LockMismatch, StoredObject, sha256_hex


class FakeStorage:
	"""In-memory stand-in for ArchiveStorage with the same never-overwrite rule."""

	def __init__(self):
		self.objects: dict[str, dict] = {}
		self.tags: dict[str, dict] = {}

	def put(self, key, data, *, content_type="application/pdf", lock=None, metadata=None):
		digest = sha256_hex(data)
		if key in self.objects:
			if self.objects[key]["sha256"] != digest:
				raise ChecksumMismatch(key)
			if lock is not None:
				existing_lock = self.objects[key]["lock"]
				if (
					existing_lock is None
					or existing_lock.mode != lock.mode
					or existing_lock.retain_until < lock.retain_until
				):
					raise LockMismatch(key)
			return StoredObject(key, "v1", digest, created=False)
		self.objects[key] = {"data": data, "sha256": digest, "lock": lock}
		return StoredObject(key, "v1", digest, created=True)

	def check(self, key, sha256, lock_mode=None, min_retain_until=None):
		obj = self.objects.get(key)
		if obj is None:
			return "fehlt"
		if obj["sha256"] != sha256:
			return "pruefsumme"
		if lock_mode and (obj["lock"] is None or obj["lock"].mode != lock_mode):
			return "sperre"
		if min_retain_until is not None and (
			obj["lock"] is None or obj["lock"].retain_until < min_retain_until
		):
			return "sperre"
		return None

	def tag(self, key, tags):
		self.tags[key] = tags


class FakePrint:
	def __init__(self):
		self.calls = 0

	def __call__(self, doctype, name, file_name=None, **kwargs):
		self.calls += 1
		# A real (blank) PDF: Frappe validates PDF uploads. The title makes each render unique.
		import io

		from pypdf import PdfWriter

		writer = PdfWriter()
		writer.add_blank_page(width=72, height=72)
		writer.add_metadata({"/Title": f"{name} render {self.calls}"})
		buffer = io.BytesIO()
		writer.write(buffer)
		return {"fname": f"{file_name}.pdf", "fcontent": buffer.getvalue()}


def _template_invoice():
	name = frappe.db.get_value(
		"Sales Invoice",
		{"docstatus": 1, "is_return": 0, "update_stock": 0, "is_pos": 0},
		"name",
		order_by="creation desc",
	)
	if not name:
		return None
	return frappe.get_doc("Sales Invoice", name)


def make_invoice(submit=True):
	"""A fresh invoice with customer, company and first item of an existing one — no links, no payments."""
	template = _template_invoice()
	item = template.items[0]
	doc = frappe.new_doc("Sales Invoice")
	doc.update(
		{
			"company": template.company,
			"customer": template.customer,
			"currency": template.currency,
			"selling_price_list": template.selling_price_list,
			"posting_date": nowdate(),
			"set_posting_time": 1,
			"due_date": nowdate(),
			"debit_to": template.debit_to,
		}
	)
	doc.append(
		"items",
		{
			"item_code": item.item_code,
			"qty": 1,
			"rate": 10,
			"uom": item.uom,
			"income_account": item.income_account,
			"cost_center": item.cost_center,
		},
	)
	doc.set_missing_values()
	doc.insert(ignore_permissions=True)
	if submit:
		doc.submit()
	return doc


class TestArchiveInvoice(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not _template_invoice():
			raise unittest.SkipTest("no submitted Sales Invoice to copy on this site")

	def setUp(self):
		frappe.db.savepoint("archive_test")
		self.storage = FakeStorage()
		self.printer = FakePrint()
		self.patches = [
			patch("frappe.attach_print", self.printer),
			patch.object(invoice, "get_storage", lambda settings, bucket_kind="invoices": self.storage),
			patch.object(invoice, "enqueue_upload", lambda doctype, name: None),
		]
		for p in self.patches:
			p.start()
		self.configure(enabled=0)

	def tearDown(self):
		for p in self.patches:
			p.stop()
		frappe.db.rollback(save_point="archive_test")
		frappe.clear_document_cache("Archive Settings", "Archive Settings")

	def configure(self, **values):
		settings = frappe.get_doc("Archive Settings")
		settings.update(
			{
				"bucket_invoices": "archive-test",
				"bucket_documents": "archive-documents-test",
				"lock_documents": 0,
				"region": "eu-central-1",
				"key_prefix": "dev/",
				"mode": "Preview",
				"start_date": nowdate(),
				"retention_years": 8,
				"document_retention_years": 0,
				"test_lock_days": 0,
				"sample_percent": 0,
				**values,
			}
		)
		settings.set("companies", [])
		for i, company in enumerate(frappe.get_all("Company", pluck="name", order_by="name")):
			settings.append("companies", {"company": company, "prefix": f"c{i}"})
		settings.save(ignore_permissions=True)
		frappe.clear_document_cache("Archive Settings", "Archive Settings")
		return settings

	# ------------------------------------------------------------------ render once

	def test_renders_once_and_keeps_the_file(self):
		self.configure(enabled=1)
		doc = make_invoice()
		first = invoice.get_archived_pdf(doc.doctype, doc.name)
		second = invoice.get_archived_pdf(doc.doctype, doc.name)
		self.assertEqual(self.printer.calls, 1)
		self.assertEqual(first["fcontent"], second["fcontent"])
		row = frappe.db.get_value(doc.doctype, doc.name, ["archive_file", "archive_sha256"], as_dict=True)
		self.assertEqual(row.archive_sha256, sha256_hex(first["fcontent"]))
		self.assertTrue(frappe.db.get_value("File", {"file_url": row.archive_file}, "is_private"))

	def test_missing_file_is_not_rendered_again(self):
		self.configure(enabled=1)
		doc = make_invoice()
		invoice.get_archived_pdf(doc.doctype, doc.name)
		file_url = frappe.db.get_value(doc.doctype, doc.name, "archive_file")
		frappe.db.delete("File", {"file_url": file_url})
		with self.assertRaises(invoice.ArchiveUnavailable):
			invoice.get_archived_pdf(doc.doctype, doc.name)
		self.assertEqual(self.printer.calls, 1)

	def test_draft_is_not_archived(self):
		self.configure(enabled=1)
		doc = make_invoice(submit=False)
		with self.assertRaises(invoice.ArchiveUnavailable):
			invoice.get_archived_pdf(doc.doctype, doc.name)

	# ------------------------------------------------------------------ upload

	def test_upload_uses_key_layout_and_marks_uploaded(self):
		self.configure(enabled=1)
		doc = make_invoice()
		invoice.get_archived_pdf(doc.doctype, doc.name)
		self.assertEqual(invoice.upload(doc.doctype, doc.name), "Uploaded")
		row = frappe.db.get_value(doc.doctype, doc.name, ["archive_status", "archive_key"], as_dict=True)
		prefix = next(r.prefix for r in invoice.get_settings().companies if r.company == doc.company)
		self.assertEqual(
			row.archive_key, f"dev/{prefix}/{getdate(doc.posting_date).year}/rechnung/{doc.name}.pdf"
		)
		self.assertIsNone(self.storage.objects[row.archive_key]["lock"], "Preview uploads without a lock")

	def test_production_upload_is_locked(self):
		self.configure(enabled=1, mode="Production")
		doc = make_invoice()
		self.assertEqual(invoice.upload(doc.doctype, doc.name), "Uploaded")
		obj = self.storage.objects[frappe.db.get_value(doc.doctype, doc.name, "archive_key")]
		self.assertEqual(obj["lock"].mode, "COMPLIANCE")
		self.assertEqual(obj["lock"].retain_until.year, getdate(doc.posting_date).year + 8)

	def test_test_lock_uses_governance(self):
		self.configure(enabled=1, mode="Production", test_lock_days=1)
		doc = make_invoice()
		invoice.upload(doc.doctype, doc.name)
		obj = self.storage.objects[frappe.db.get_value(doc.doctype, doc.name, "archive_key")]
		self.assertEqual(obj["lock"].mode, "GOVERNANCE")

	def test_conflicting_object_is_a_deviation(self):
		self.configure(enabled=1)
		doc = make_invoice()
		invoice.get_archived_pdf(doc.doctype, doc.name)
		key = invoice.object_key(invoice.get_settings(), doc)
		self.storage.objects[key] = {"data": b"other", "sha256": sha256_hex(b"other"), "lock": None}
		self.assertEqual(invoice.upload(doc.doctype, doc.name), "Deviation")
		self.assertEqual(self.storage.objects[key]["data"], b"other")

	# ------------------------------------------------------------------ on_submit / provider

	def test_preview_without_sample_does_not_render_on_submit(self):
		self.configure(enabled=1, sample_percent=0)
		make_invoice()
		self.assertEqual(self.printer.calls, 0)

	def test_production_renders_on_submit(self):
		self.configure(enabled=1, mode="Production")
		doc = make_invoice()
		self.assertEqual(self.printer.calls, 1)
		self.assertEqual(frappe.db.get_value(doc.doctype, doc.name, "archive_status"), "Pending")

	def test_provider(self):
		doc = make_invoice()
		self.assertIsNone(invoice.provide_invoice_pdf(doc.doctype, doc.name), "disabled")
		self.configure(enabled=1)
		self.assertIsNone(invoice.provide_invoice_pdf(doc.doctype, doc.name), "preview without file")
		self.configure(enabled=1, mode="Production")
		pdf = invoice.provide_invoice_pdf(doc.doctype, doc.name)
		self.assertEqual(pdf, invoice.provide_invoice_pdf(doc.doctype, doc.name))
		self.assertEqual(self.printer.calls, 1)
		self.assertIsNone(invoice.provide_invoice_pdf("Sales Order", "X"))

	# ------------------------------------------------------------------ daily check

	def test_reconcile_reuploads_missing_object_without_rendering(self):
		self.configure(enabled=1, mode="Production")
		doc = make_invoice()
		invoice.upload(doc.doctype, doc.name)
		self.storage.objects.clear()
		_counts, problems = reconcile.check(invoice.get_settings(), self.storage)
		self.assertEqual(self.printer.calls, 1)
		self.assertIn(frappe.db.get_value(doc.doctype, doc.name, "archive_key"), self.storage.objects)
		self.assertFalse([p for p in problems if doc.name in p])

	def test_reconcile_reports_missing_file(self):
		self.configure(enabled=1, mode="Production")
		doc = make_invoice()
		frappe.db.delete("File", {"file_url": frappe.db.get_value(doc.doctype, doc.name, "archive_file")})
		_counts, problems = reconcile.check(invoice.get_settings(), self.storage)
		self.assertTrue([p for p in problems if doc.name in p])
		self.assertEqual(frappe.db.get_value(doc.doctype, doc.name, "archive_status"), "Deviation")
		self.assertEqual(self.printer.calls, 1)

	def test_reconcile_reports_missing_config(self):
		self.configure(enabled=1, mode="Production")
		with (
			patch.object(invoice, "get_storage", side_effect=invoice.ArchiveConfigError("no keys")),
			patch.object(reconcile, "ping") as ping,
			patch.object(frappe.db, "commit"),  # run() commits; keep the test inside its savepoint
		):
			result = reconcile.run()
		self.assertFalse(result["ok"])
		ping.assert_called_once()
		self.assertFalse(ping.call_args.args[0])

	def test_cancel_tags_object(self):
		self.configure(enabled=1, mode="Production")
		doc = make_invoice()
		invoice.upload(doc.doctype, doc.name)
		invoice.tag_cancelled(doc.doctype, doc.name, storage=self.storage)
		self.assertEqual(
			self.storage.tags[frappe.db.get_value(doc.doctype, doc.name, "archive_key")], {"storniert": "1"}
		)

	# ------------------------------------------------------------------ document bucket locks

	def test_document_bucket_compliance_lock_and_preview_invoice_safety(self):
		settings = self.configure(enabled=1, mode="Preview", lock_documents=1, retention_years=8)
		company = settings.companies[0].company
		doc_storage = FakeStorage()
		stored = documents.archive_document(
			b"%PDF-doc",
			company=company,
			document_year=2026,
			kind="beleg",
			number="PINV-26-0001",
			settings=settings,
			storage=doc_storage,
		)
		obj = doc_storage.objects[stored.key]
		self.assertEqual(obj["lock"].mode, "COMPLIANCE")
		self.assertEqual(obj["lock"].retain_until.year, 2034)
		self.assertEqual((obj["lock"].retain_until.month, obj["lock"].retain_until.day), (12, 31))

		# Preview invoices remain unlocked even when lock_documents=1
		inv = make_invoice()
		invoice.get_archived_pdf(inv.doctype, inv.name)
		self.assertEqual(invoice.upload(inv.doctype, inv.name), "Uploaded")
		inv_obj = self.storage.objects[frappe.db.get_value(inv.doctype, inv.name, "archive_key")]
		self.assertIsNone(inv_obj["lock"])

	def test_document_bucket_without_lock(self):
		settings = self.configure(enabled=1, mode="Production", lock_documents=0)
		company = settings.companies[0].company
		doc_storage = FakeStorage()
		stored = documents.archive_document(
			b"%PDF-plain-doc",
			company=company,
			document_year=2026,
			kind="beleg",
			number="PINV-26-0002",
			settings=settings,
			storage=doc_storage,
		)
		self.assertIsNone(doc_storage.objects[stored.key]["lock"])
