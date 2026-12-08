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
			storage.build_key("dev/", "yt", 2026, "rechnung", "RE-26-00001"),
			"dev/yt/2026/rechnung/RE-26-00001.pdf",
		)
		self.assertEqual(
			storage.build_key("", "schoenberg", 2027, "gutschrift", "GU-27-00003"),
			"schoenberg/2027/gutschrift/GU-27-00003.pdf",
		)

	def test_prefix_without_slash_gets_one(self):
		self.assertTrue(storage.build_key("dev", "yt", 2026, "rechnung", "X").startswith("dev/yt/"))

	def test_unsafe_segments_are_cleaned(self):
		self.assertEqual(
			storage.build_key("", "y t", 2026, "rechnung", "../a/b"), "y-t/2026/rechnung/a-b.pdf"
		)
		with self.assertRaises(ValueError):
			storage.safe_segment("../")

	def test_retention_counts_from_year_end(self):
		self.assertEqual(
			storage.retain_until_for_year(2026, 8), datetime(2034, 12, 31, 23, 59, 59, tzinfo=UTC)
		)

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
		kwargs = {"Bucket": "archive", "CreateBucketConfiguration": {"LocationConstraint": REGION}}
		if self.locked:
			kwargs["ObjectLockEnabledForBucket"] = True
		self.client.create_bucket(**kwargs)
		self.client.put_bucket_versioning(Bucket="archive", VersioningConfiguration={"Status": "Enabled"})
		self.store = storage.ArchiveStorage(self.client, "archive")

	def tearDown(self):
		self.mock.stop()


class PlainBucket(_S3Case):
	def test_put_stores_checksum_and_is_idempotent(self):
		first = self.store.put("yt/2026/rechnung/A.pdf", b"%PDF-1 a", metadata={"name": "A"})
		self.assertTrue(first.created)
		self.assertEqual(first.sha256, storage.sha256_hex(b"%PDF-1 a"))
		again = self.store.put("yt/2026/rechnung/A.pdf", b"%PDF-1 a")
		self.assertFalse(again.created)
		versions = self.client.list_object_versions(Bucket="archive")["Versions"]
		self.assertEqual(len(versions), 1, "an identical second put must not create a version")
		self.assertIsNone(self.store.check("yt/2026/rechnung/A.pdf", first.sha256))

	def test_non_ascii_metadata_is_encoded(self):
		self.store.put("k.pdf", b"one", metadata={"company": "Yücel & Tirgil GbR"})
		meta = self.client.head_object(Bucket="archive", Key="k.pdf")["Metadata"]
		self.assertEqual(meta["company"], "Y%C3%BCcel & Tirgil GbR")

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

	def test_put_with_lock_is_verified(self):
		until = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
		lock = storage.Lock("GOVERNANCE", until)
		obj = self.store.put("k.pdf", b"one", lock=lock)
		head = self.client.head_object(Bucket="archive", Key="k.pdf")
		self.assertEqual(head["ObjectLockMode"], "GOVERNANCE")
		self.assertEqual(head["ObjectLockRetainUntilDate"], until)
		self.assertIsNone(self.store.check("k.pdf", obj.sha256, "GOVERNANCE"))

	def test_existing_object_without_lock_is_reported(self):
		self.store.put("k.pdf", b"one")
		lock = storage.Lock("GOVERNANCE", datetime.now(UTC) + timedelta(days=1))
		with self.assertRaises(Exception):
			self.store.put("k.pdf", b"one", lock=lock)


if __name__ == "__main__":
	unittest.main()
