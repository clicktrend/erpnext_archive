# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Storage rules against moto — no Frappe site needed.

Run: ``pip install boto3 "moto[s3]>=5" && python -m unittest discover -s tests -v``
(from the app root, so ``erpnext_archive.storage`` is importable without Frappe).
"""

import importlib.util
import pathlib
import sys
import unittest
from datetime import UTC, datetime, timedelta

import boto3
from moto import mock_aws

_path = pathlib.Path(__file__).resolve().parents[1] / "erpnext_archive" / "storage.py"
_spec = importlib.util.spec_from_file_location("archive_storage", _path)
storage = importlib.util.module_from_spec(_spec)
sys.modules["archive_storage"] = storage
_spec.loader.exec_module(storage)

REGION = "eu-central-1"


class KeyAndRetention(unittest.TestCase):
	def test_key_layout(self):
		self.assertEqual(
			storage.build_key("dev/", "acme", 2026, "rechnung", "INV-26-00001"),
			"dev/acme/2026/rechnung/INV-26-00001.pdf",
		)
		self.assertEqual(
			storage.build_key("", "beta", 2027, "gutschrift", "CN-27-00003"),
			"beta/2027/gutschrift/CN-27-00003.pdf",
		)
		self.assertEqual(
			storage.build_key("", "acme", 2026, "beleg", "PINV-26-00042", ext="xml"),
			"acme/2026/beleg/PINV-26-00042.xml",
		)

	def test_prefix_without_slash_gets_one(self):
		self.assertTrue(storage.build_key("dev", "acme", 2026, "rechnung", "X").startswith("dev/acme/"))

	def test_unsafe_segments_are_cleaned(self):
		self.assertEqual(
			storage.build_key("", "a b", 2026, "rechnung", "../a/b"), "a-b/2026/rechnung/a-b.pdf"
		)
		with self.assertRaises(ValueError):
			storage.safe_segment("../")

	def test_retention_counts_from_year_end_default_8_years(self):
		self.assertEqual(storage.retain_until_for_year(2026), datetime(2034, 12, 31, 23, 59, 59, tzinfo=UTC))
		self.assertEqual(
			storage.retain_until_for_year(2026, 8), datetime(2034, 12, 31, 23, 59, 59, tzinfo=UTC)
		)
		# Leap year document year still ends on 31 December of year + 8
		self.assertEqual(
			storage.retain_until_for_year(2024, 8), datetime(2032, 12, 31, 23, 59, 59, tzinfo=UTC)
		)

	def test_retention_configurable_years_and_validation(self):
		self.assertEqual(
			storage.retain_until_for_year(2026, 10), datetime(2036, 12, 31, 23, 59, 59, tzinfo=UTC)
		)
		self.assertEqual(
			storage.retain_until_for_year(2026, 6), datetime(2032, 12, 31, 23, 59, 59, tzinfo=UTC)
		)
		for bad in (0, -1, -8):
			with self.assertRaises(ValueError):
				storage.retain_until_for_year(2026, bad)

	def test_lock_helpers_and_resolve_lock(self):
		now = datetime(2026, 12, 16, 10, 30, 45, 123456, tzinfo=UTC)
		# Unlocked (preview / plain bucket): always None, even if test_lock_days is set
		self.assertIsNone(
			storage.resolve_lock(locked=False, document_year=2026, retention_years=8, test_lock_days=0)
		)
		self.assertIsNone(
			storage.resolve_lock(locked=False, document_year=2026, retention_years=8, test_lock_days=1)
		)
		self.assertIsNone(storage.expected_lock_mode(locked=False, test_lock_days=0))
		self.assertIsNone(storage.expected_lock_mode(locked=False, test_lock_days=3))

		# Compliance lock: 31 Dec of document_year + retention_years
		comp = storage.resolve_lock(locked=True, document_year=2026, retention_years=8)
		self.assertEqual(comp.mode, "COMPLIANCE")
		self.assertEqual(comp.retain_until, datetime(2034, 12, 31, 23, 59, 59, tzinfo=UTC))
		self.assertEqual(storage.expected_lock_mode(locked=True), "COMPLIANCE")

		# Custom retention years
		comp10 = storage.resolve_lock(locked=True, document_year=2026, retention_years=10)
		self.assertEqual(comp10.mode, "COMPLIANCE")
		self.assertEqual(comp10.retain_until, datetime(2036, 12, 31, 23, 59, 59, tzinfo=UTC))

		# Test lock days -> GOVERNANCE
		gov = storage.resolve_lock(locked=True, document_year=2026, test_lock_days=2, now=now)
		self.assertEqual(gov.mode, "GOVERNANCE")
		self.assertEqual(gov.retain_until, datetime(2026, 12, 18, 10, 30, 45, tzinfo=UTC))
		self.assertEqual(storage.expected_lock_mode(locked=True, test_lock_days=2), "GOVERNANCE")

		with self.assertRaises(ValueError):
			storage.resolve_lock(locked=True, document_year=2026, test_lock_days=-1)
		with self.assertRaises(ValueError):
			storage.expected_lock_mode(locked=True, test_lock_days=-1)
		with self.assertRaises(ValueError):
			storage.governance_lock(0)

	def test_lock_needs_timezone(self):
		with self.assertRaises(ValueError):
			storage.Lock("COMPLIANCE", datetime(2034, 12, 31))
		with self.assertRaises(ValueError):
			storage.Lock("FOREVER", datetime(2034, 12, 31, tzinfo=UTC))


class _S3Case(unittest.TestCase):
	locked = False

	def setUp(self):
		self.mock = mock_aws()
		self.mock.start()
		self.client = boto3.client("s3", region_name=REGION)
		self.create_bucket("archive", locked=self.locked)
		self.store = storage.ArchiveStorage(self.client, "archive")

	def create_bucket(self, name: str, *, locked: bool) -> storage.ArchiveStorage:
		kwargs = {"Bucket": name, "CreateBucketConfiguration": {"LocationConstraint": REGION}}
		if locked:
			kwargs["ObjectLockEnabledForBucket"] = True
		self.client.create_bucket(**kwargs)
		self.client.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
		return storage.ArchiveStorage(self.client, name)

	def tearDown(self):
		self.mock.stop()


class PlainBucket(_S3Case):
	def test_put_stores_checksum_and_is_idempotent(self):
		first = self.store.put("acme/2026/rechnung/A.pdf", b"%PDF-1 a", metadata={"name": "A"})
		self.assertTrue(first.created)
		self.assertEqual(first.sha256, storage.sha256_hex(b"%PDF-1 a"))
		again = self.store.put("acme/2026/rechnung/A.pdf", b"%PDF-1 a")
		self.assertFalse(again.created)
		versions = self.client.list_object_versions(Bucket="archive")["Versions"]
		self.assertEqual(len(versions), 1, "an identical second put must not create a version")
		self.assertIsNone(self.store.check("acme/2026/rechnung/A.pdf", first.sha256))

	def test_non_ascii_metadata_is_encoded(self):
		self.store.put("k.pdf", b"one", metadata={"company": "Müller & Söhne GmbH"})
		meta = self.client.head_object(Bucket="archive", Key="k.pdf")["Metadata"]
		self.assertEqual(meta["company"], "M%C3%BCller & S%C3%B6hne GmbH")

	def test_different_content_is_refused(self):
		self.store.put("k.pdf", b"one")
		with self.assertRaises(storage.ChecksumMismatch):
			self.store.put("k.pdf", b"two")
		self.assertEqual(self.store.get("k.pdf"), b"one")

	def test_check_reports_missing_and_checksum(self):
		self.assertEqual(self.store.check("nope.pdf", "x"), "fehlt")
		obj = self.store.put("k.pdf", b"one")
		self.assertEqual(self.store.check("k.pdf", "0" * 64), "pruefsumme")
		self.assertIsNone(self.store.check("k.pdf", obj.sha256))

	def test_check_reports_missing_lock(self):
		obj = self.store.put("k.pdf", b"one")
		self.assertEqual(self.store.check("k.pdf", obj.sha256, "COMPLIANCE"), "sperre")

	def test_lock_on_plain_bucket_fails(self):
		lock = storage.Lock("GOVERNANCE", datetime.now(UTC) + timedelta(days=1))
		with self.assertRaises(Exception):
			self.store.put("k.pdf", b"one", lock=lock)

	def test_tag(self):
		self.store.put("k.pdf", b"one")
		self.store.tag("k.pdf", {"storniert": "1"})
		tags = self.client.get_object_tagging(Bucket="archive", Key="k.pdf")["TagSet"]
		self.assertEqual(tags, [{"Key": "storniert", "Value": "1"}])


class LockedBucket(_S3Case):
	locked = True

	def test_put_with_governance_lock_is_verified(self):
		until = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
		lock = storage.Lock("GOVERNANCE", until)
		obj = self.store.put("k.pdf", b"one", lock=lock)
		head = self.client.head_object(Bucket="archive", Key="k.pdf")
		self.assertEqual(head["ObjectLockMode"], "GOVERNANCE")
		self.assertEqual(head["ObjectLockRetainUntilDate"], until)
		self.assertIsNone(self.store.check("k.pdf", obj.sha256, "GOVERNANCE"))

	def test_put_with_8_year_compliance_lock_is_verified(self):
		doc_year = datetime.now(UTC).year
		lock = storage.compliance_lock(doc_year, 8)
		obj = self.store.put(f"acme/{doc_year}/beleg/PINV-0001.pdf", b"%PDF-beleg", lock=lock)
		head = self.client.head_object(Bucket="archive", Key=obj.key)
		self.assertEqual(head["ObjectLockMode"], "COMPLIANCE")
		self.assertEqual(
			head["ObjectLockRetainUntilDate"],
			datetime(doc_year + 8, 12, 31, 23, 59, 59, tzinfo=UTC),
		)
		self.assertIsNone(self.store.check(obj.key, obj.sha256, "COMPLIANCE", lock.retain_until))
		# Checking with a longer required retention reports a lock deviation
		too_long = datetime(doc_year + 10, 12, 31, 23, 59, 59, tzinfo=UTC)
		self.assertEqual(self.store.check(obj.key, obj.sha256, "COMPLIANCE", too_long), "sperre")

	def test_idempotent_reput_on_compliance_locked_document_verifies_lock(self):
		doc_year = datetime.now(UTC).year
		lock = storage.compliance_lock(doc_year, 8)
		first = self.store.put(f"acme/{doc_year}/beleg/PINV-0002.pdf", b"%PDF-doc", lock=lock)
		self.assertTrue(first.created)
		second = self.store.put(f"acme/{doc_year}/beleg/PINV-0002.pdf", b"%PDF-doc", lock=lock)
		self.assertFalse(second.created)
		# Requesting a stricter retention on an existing object raises LockMismatch
		stricter = storage.compliance_lock(doc_year, 10)
		with self.assertRaises(storage.LockMismatch):
			self.store.put(f"acme/{doc_year}/beleg/PINV-0002.pdf", b"%PDF-doc", lock=stricter)

	def test_locked_bucket_still_allows_unlocked_upload_when_lock_is_none(self):
		# Document buckets with Object Lock enabled but no default retention accept unlocked puts
		# when lock=None (e.g. lock_documents=0).
		obj = self.store.put("acme/2026/beleg/PINV-0003.pdf", b"%PDF-unlocked", lock=None)
		head = self.client.head_object(Bucket="archive", Key=obj.key)
		self.assertNotIn("ObjectLockMode", head)
		self.assertIsNone(self.store.check(obj.key, obj.sha256, None))
		self.assertEqual(self.store.check(obj.key, obj.sha256, "COMPLIANCE"), "sperre")

	def test_existing_object_without_lock_is_reported(self):
		self.store.put("k.pdf", b"one")
		lock = storage.Lock("GOVERNANCE", datetime.now(UTC) + timedelta(days=1))
		with self.assertRaises(storage.LockMismatch):
			self.store.put("k.pdf", b"one", lock=lock)

	def test_separate_invoice_preview_and_document_compliance_buckets(self):
		doc_year = datetime.now(UTC).year
		preview_invoices = self.create_bucket("invoices-preview", locked=False)
		locked_documents = self.create_bucket("documents-compliance", locked=True)

		inv_lock = storage.resolve_lock(locked=False, document_year=doc_year, retention_years=8)
		doc_lock = storage.resolve_lock(locked=True, document_year=doc_year, retention_years=8)
		self.assertIsNone(inv_lock)
		self.assertEqual(doc_lock.mode, "COMPLIANCE")

		inv_obj = preview_invoices.put(f"acme/{doc_year}/rechnung/INV-1.pdf", b"%PDF-inv", lock=inv_lock)
		doc_obj = locked_documents.put(f"acme/{doc_year}/beleg/PINV-1.pdf", b"%PDF-doc", lock=doc_lock)

		inv_head = self.client.head_object(Bucket="invoices-preview", Key=inv_obj.key)
		doc_head = self.client.head_object(Bucket="documents-compliance", Key=doc_obj.key)
		self.assertNotIn("ObjectLockMode", inv_head)
		self.assertEqual(doc_head["ObjectLockMode"], "COMPLIANCE")
		self.assertEqual(
			doc_head["ObjectLockRetainUntilDate"],
			datetime(doc_year + 8, 12, 31, 23, 59, 59, tzinfo=UTC),
		)


if __name__ == "__main__":
	unittest.main()
