# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Unit tests for Archive Settings validation, invoice/document lock policies, and moto S3 uploads.

Runs completely standalone without a Frappe site or database (stubs the tiny Frappe surface used by
``invoice.py``, ``documents.py``, and ``archive_settings.py`` when Frappe is not installed).
"""

import importlib
import sys
import types
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

import boto3
from moto import mock_aws

REGION = "eu-central-1"


def _ensure_frappe_stub():
	if "frappe" in sys.modules:
		return

	frappe_mod = types.ModuleType("frappe")

	class ValidationError(Exception):
		pass

	class DoesNotExistError(Exception):
		pass

	frappe_mod.ValidationError = ValidationError
	frappe_mod.DoesNotExistError = DoesNotExistError
	frappe_mod._ = lambda text: text
	frappe_mod.conf = {}

	def throw(msg):
		raise ValidationError(msg)

	frappe_mod.throw = throw
	frappe_mod.whitelist = lambda *args, **kwargs: lambda fn: fn

	utils_mod = types.ModuleType("frappe.utils")

	def cint(val):
		try:
			return int(val)
		except (TypeError, ValueError):
			return 0

	utils_mod.cint = cint
	utils_mod.getdate = lambda val: val
	utils_mod.now_datetime = lambda: datetime.now(UTC)

	model_mod = types.ModuleType("frappe.model")
	document_mod = types.ModuleType("frappe.model.document")

	class Document:
		def get(self, key, default=None):
			return getattr(self, key, default)

	document_mod.Document = Document
	model_mod.document = document_mod

	frappe_mod.utils = utils_mod
	frappe_mod.model = model_mod

	sys.modules["frappe"] = frappe_mod
	sys.modules["frappe.utils"] = utils_mod
	sys.modules["frappe.model"] = model_mod
	sys.modules["frappe.model.document"] = document_mod


_ensure_frappe_stub()

import frappe

from erpnext_archive import documents, invoice, storage
from erpnext_archive.erpnext_archive.doctype.archive_settings.archive_settings import (
	ArchiveSettings,
)


class _Settings(ArchiveSettings):
	def __init__(self, **values):
		defaults = {
			"enabled": 1,
			"mode": "Preview",
			"start_date": "2026-01-01",
			"sample_percent": 0,
			"retention_years": 8,
			"document_retention_years": 0,
			"test_lock_days": 0,
			"reconcile_days": 35,
			"bucket_invoices": "invoices-preview",
			"bucket_documents": "documents-bucket",
			"lock_documents": 0,
			"region": REGION,
			"key_prefix": "",
			"companies": [SimpleNamespace(company="Acme Corp", prefix="acme")],
		}
		defaults.update(values)
		for k, v in defaults.items():
			setattr(self, k, v)


class TestLockPolicy(unittest.TestCase):
	def test_preview_mode_never_locks_invoices(self):
		settings = _Settings(mode="Preview", lock_documents=0, retention_years=8, test_lock_days=0)
		self.assertFalse(invoice.is_locked(settings, storage.BUCKET_INVOICES))
		self.assertIsNone(invoice.lock_for(settings, 2026))
		self.assertIsNone(invoice.expected_lock_mode(settings))

		# Even when document locking is enabled, Preview invoices stay unlocked.
		settings_doc_lock = _Settings(mode="Preview", lock_documents=1, retention_years=8, test_lock_days=0)
		self.assertFalse(invoice.is_locked(settings_doc_lock, storage.BUCKET_INVOICES))
		self.assertIsNone(invoice.lock_for(settings_doc_lock, 2026))
		self.assertIsNone(invoice.expected_lock_mode(settings_doc_lock))

	def test_production_mode_locks_invoices_with_compliance_8_years(self):
		settings = _Settings(mode="Production", lock_documents=0, retention_years=8, test_lock_days=0)
		self.assertTrue(invoice.is_locked(settings, storage.BUCKET_INVOICES))
		lock = invoice.lock_for(settings, 2026)
		self.assertEqual(lock.mode, "COMPLIANCE")
		self.assertEqual(lock.retain_until, datetime(2034, 12, 31, 23, 59, 59, tzinfo=UTC))
		self.assertEqual(invoice.expected_lock_mode(settings), "COMPLIANCE")

		# Document bucket remains unlocked when lock_documents=0
		self.assertFalse(invoice.is_locked(settings, storage.BUCKET_DOCUMENTS))
		self.assertIsNone(documents.lock_for(settings, 2026))
		self.assertIsNone(documents.expected_lock_mode(settings))

	def test_document_bucket_compliance_lock_enabled_and_disabled(self):
		unlocked = _Settings(mode="Preview", lock_documents=0)
		self.assertIsNone(documents.lock_for(unlocked, 2026))
		self.assertIsNone(documents.expected_lock_mode(unlocked))

		locked = _Settings(mode="Preview", lock_documents=1, retention_years=8)
		doc_lock = documents.lock_for(locked, 2026)
		self.assertEqual(doc_lock.mode, "COMPLIANCE")
		self.assertEqual(doc_lock.retain_until, datetime(2034, 12, 31, 23, 59, 59, tzinfo=UTC))
		self.assertEqual(documents.expected_lock_mode(locked), "COMPLIANCE")

	def test_configurable_retention_years_shared_and_document_override(self):
		shared_10 = _Settings(
			mode="Production", lock_documents=1, retention_years=10, document_retention_years=0
		)
		self.assertEqual(
			invoice.lock_for(shared_10, 2026).retain_until,
			datetime(2036, 12, 31, 23, 59, 59, tzinfo=UTC),
		)
		self.assertEqual(
			documents.lock_for(shared_10, 2026).retain_until,
			datetime(2036, 12, 31, 23, 59, 59, tzinfo=UTC),
		)

		override_6 = _Settings(
			mode="Production", lock_documents=1, retention_years=8, document_retention_years=6
		)
		self.assertEqual(
			invoice.lock_for(override_6, 2026).retain_until,
			datetime(2034, 12, 31, 23, 59, 59, tzinfo=UTC),
		)
		self.assertEqual(
			documents.lock_for(override_6, 2026).retain_until,
			datetime(2032, 12, 31, 23, 59, 59, tzinfo=UTC),
		)

	def test_test_lock_days_switches_active_locks_to_governance(self):
		settings = _Settings(mode="Production", lock_documents=1, test_lock_days=1)
		self.assertEqual(invoice.lock_for(settings, 2026).mode, "GOVERNANCE")
		self.assertEqual(documents.lock_for(settings, 2026).mode, "GOVERNANCE")
		self.assertEqual(invoice.expected_lock_mode(settings), "GOVERNANCE")
		self.assertEqual(documents.expected_lock_mode(settings), "GOVERNANCE")

		# Preview invoices remain unlocked even with test_lock_days > 0
		preview = _Settings(mode="Preview", lock_documents=1, test_lock_days=1)
		self.assertIsNone(invoice.lock_for(preview, 2026))
		self.assertEqual(documents.lock_for(preview, 2026).mode, "GOVERNANCE")

	def test_unknown_bucket_kind_raises(self):
		settings = _Settings()
		with self.assertRaises(ValueError):
			invoice.is_locked(settings, "unknown")
		with self.assertRaises(ValueError):
			invoice.retention_years_for(settings, "unknown")


class TestArchiveSettingsValidation(unittest.TestCase):
	def test_lock_documents_requires_document_bucket(self):
		settings = _Settings(bucket_documents="", lock_documents=1)
		with self.assertRaises(frappe.ValidationError):
			settings.validate()

	def test_document_retention_years_range(self):
		_Settings(document_retention_years=0).validate()
		_Settings(document_retention_years=8).validate()
		_Settings(document_retention_years=10).validate()
		for bad in (-1, 11):
			with self.assertRaises(frappe.ValidationError):
				_Settings(document_retention_years=bad).validate()


class TestDocumentAndInvoiceBucketsMoto(unittest.TestCase):
	def setUp(self):
		self.mock = mock_aws()
		self.mock.start()
		self.client = boto3.client("s3", region_name=REGION)
		self._prev_conf = dict(frappe.conf)
		frappe.conf["archive_s3_key"] = "test-key"
		frappe.conf["archive_s3_secret"] = "test-secret"
		frappe.conf.pop("archive_s3_endpoint", None)

	def tearDown(self):
		frappe.conf.clear()
		frappe.conf.update(self._prev_conf)
		self.mock.stop()

	def _create_bucket(self, name: str, *, locked: bool):
		kwargs = {"Bucket": name, "CreateBucketConfiguration": {"LocationConstraint": REGION}}
		if locked:
			kwargs["ObjectLockEnabledForBucket"] = True
		self.client.create_bucket(**kwargs)
		self.client.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})

	def test_document_bucket_with_compliance_lock_and_invoice_preview_without_lock(self):
		doc_year = datetime.now(UTC).year
		self._create_bucket("invoices-preview", locked=False)
		self._create_bucket("documents-locked", locked=True)
		settings = _Settings(
			mode="Preview",
			bucket_invoices="invoices-preview",
			bucket_documents="documents-locked",
			lock_documents=1,
			retention_years=8,
			key_prefix="",
		)

		# Document goes to locked bucket with 8-year COMPLIANCE retention until 31.12.
		stored_doc = documents.archive_document(
			b"%PDF-incoming-bill",
			company="Acme Corp",
			document_year=doc_year,
			kind="beleg",
			number="PINV-0001",
			metadata={"external_id": "42"},
			settings=settings,
		)
		self.assertTrue(stored_doc.created)
		self.assertEqual(stored_doc.key, f"acme/{doc_year}/beleg/PINV-0001.pdf")
		doc_head = self.client.head_object(Bucket="documents-locked", Key=stored_doc.key)
		self.assertEqual(doc_head["ObjectLockMode"], "COMPLIANCE")
		self.assertEqual(
			doc_head["ObjectLockRetainUntilDate"],
			datetime(doc_year + 8, 12, 31, 23, 59, 59, tzinfo=UTC),
		)
		self.assertEqual(doc_head["Metadata"]["external_id"], "42")

		# Invoice goes to preview bucket without Object Lock
		inv_storage = invoice.get_storage(settings, storage.BUCKET_INVOICES)
		stored_inv = inv_storage.put(
			f"acme/{doc_year}/rechnung/INV-0001.pdf",
			b"%PDF-shadow-invoice",
			lock=invoice.lock_for(settings, doc_year),
		)
		inv_head = self.client.head_object(Bucket="invoices-preview", Key=stored_inv.key)
		self.assertNotIn("ObjectLockMode", inv_head)

	def test_document_bucket_without_lock_on_plain_preview_bucket(self):
		doc_year = datetime.now(UTC).year
		self._create_bucket("documents-preview", locked=False)
		settings = _Settings(
			mode="Preview",
			bucket_documents="documents-preview",
			lock_documents=0,
			key_prefix="dev/",
		)
		stored = documents.archive_document(
			b"%PDF-preview-doc",
			company="Acme Corp",
			document_year=doc_year,
			kind="beleg",
			number="PINV-0002",
			settings=settings,
		)
		self.assertEqual(stored.key, f"dev/acme/{doc_year}/beleg/PINV-0002.pdf")
		head = self.client.head_object(Bucket="documents-preview", Key=stored.key)
		self.assertNotIn("ObjectLockMode", head)

	def test_document_bucket_compliance_lock_fails_on_plain_bucket(self):
		doc_year = datetime.now(UTC).year
		self._create_bucket("documents-plain", locked=False)
		settings = _Settings(
			mode="Production",
			bucket_documents="documents-plain",
			lock_documents=1,
			retention_years=8,
		)
		with self.assertRaises(Exception):
			documents.archive_document(
				b"%PDF-should-fail",
				company="Acme Corp",
				document_year=doc_year,
				kind="beleg",
				number="PINV-0003",
				settings=settings,
			)

	def test_disabled_archive_refuses_document_upload(self):
		self._create_bucket("documents-locked", locked=True)
		settings = _Settings(enabled=0, bucket_documents="documents-locked", lock_documents=1)
		with self.assertRaises(invoice.ArchiveConfigError):
			documents.archive_document(
				b"%PDF-disabled",
				company="Acme Corp",
				document_year=2026,
				kind="beleg",
				number="PINV-0004",
				settings=settings,
			)


if __name__ == "__main__":
	unittest.main()
