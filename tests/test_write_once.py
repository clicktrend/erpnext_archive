# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Conditional writes and longer retention, for invoices and documents. No Frappe site needed.

Runs against moto, or against a disposable S3 server with Object Lock if ``ARCHIVE_TEST_S3_ENDPOINT``,
``ARCHIVE_TEST_S3_KEY`` and ``ARCHIVE_TEST_S3_SECRET`` are set. Never point it at a real archive: the
objects are locked for years.
"""

import os
import random
import threading
import unittest
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from botocore.exceptions import ClientError, ConnectionClosedError
from moto import mock_aws

from tests import test_lock_policy as policy

# Taken from there, because that module installs the Frappe stub before it imports the app.
frappe, documents, invoice, storage = policy.frappe, policy.documents, policy.invoice, policy.storage

REGION = "eu-central-1"
YEAR = datetime.now(UTC).year
PDF = b"%PDF-1.7 synthetic"


def end_of(year):
	return datetime(year, 12, 31, 23, 59, 59, tzinfo=UTC)


class _Case(unittest.TestCase):
	def setUp(self):
		self.endpoint = os.environ.get("ARCHIVE_TEST_S3_ENDPOINT")
		if not self.endpoint:
			mock = mock_aws()
			mock.start()
			self.addCleanup(mock.stop)
		conf = {
			"archive_s3_key": os.environ.get("ARCHIVE_TEST_S3_KEY", "synthetic"),
			"archive_s3_secret": os.environ.get("ARCHIVE_TEST_S3_SECRET", "synthetic"),
			"archive_s3_endpoint": self.endpoint,
		}
		self._enter(patch.dict(frappe.conf, conf))
		self.bucket = f"archive-{uuid.uuid4().hex[:12]}"
		self.settings = policy._Settings(
			mode="Production",
			lock_documents=1,
			bucket_invoices=self.bucket,
			bucket_documents=self.bucket,
		)
		self.store = invoice.get_storage(self.settings)
		self.client = self.store.client
		self.client.create_bucket(
			Bucket=self.bucket,
			CreateBucketConfiguration={"LocationConstraint": REGION},
			ObjectLockEnabledForBucket=True,
		)

	def _enter(self, context):
		value = context.__enter__()
		self.addCleanup(context.__exit__, None, None, None)
		return value

	def versions(self):
		return self.client.list_object_versions(Bucket=self.bucket).get("Versions", [])

	def only_version(self):
		versions = self.versions()
		self.assertEqual(len(versions), 1)
		return versions[0]

	def head(self, key, **kwargs):
		return self.client.head_object(Bucket=self.bucket, Key=key, **kwargs)

	def lose_answers(self, count=1):
		"""The server stores the upload, but the connection breaks before its answer arrives."""
		endpoint = self.client._endpoint
		real = endpoint._do_get_response
		left = [count]

		def lossy(request, operation_model, context):
			answer = real(request, operation_model, context)
			if operation_model.name == "PutObject" and left[0]:
				left[0] -= 1
				return None, ConnectionClosedError(endpoint_url=request.url)
			return answer

		self._enter(patch.object(endpoint, "_do_get_response", lossy))
		return left

	def refuse_condition(self, code, status):
		"""A server that does not know the condition and says so."""

		def refuse(params, **_kwargs):
			if "If-None-Match" in params["headers"]:
				raise ClientError(
					{"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"
				)

		self.client.meta.events.register_last("before-call.s3.PutObject", refuse)

	def upload_invoice(self, number="INV-1", content=PDF, store=None):
		"""The real upload job; only the database and the stored file are replaced."""
		row = SimpleNamespace(
			name=number,
			company="Acme Corp",
			posting_date=datetime(YEAR, 1, 2),
			is_return=0,
			archive_file=f"/private/files/{number}.pdf",
			archive_sha256=storage.sha256_hex(content),
			archive_xml_file=None,
			archive_xml_sha256=None,
		)
		row.get = lambda key, default=None: getattr(row, key, default)
		saved = {}
		with (
			patch.object(invoice, "get_settings", lambda: self.settings),
			patch.object(invoice, "_read_file", lambda url: content),
			patch.object(invoice, "_set", lambda doctype, name, **values: saved.update(values)),
			patch.object(invoice.einvoice, "is_xrechnung", lambda *args: False),
			patch.object(frappe, "db", SimpleNamespace(get_value=lambda *a, **k: row), create=True),
			patch.object(frappe, "log_error", lambda **kwargs: None, create=True),
			patch.object(frappe, "get_traceback", lambda: "", create=True),
		):
			invoice.upload("Sales Invoice", number, storage=store or self.store)
		return saved

	def archive_document(self, number="DOC-1", content=PDF, year=YEAR, store=None):
		return documents.archive_document(
			content,
			company="Acme Corp",
			document_year=year,
			kind="beleg",
			number=number,
			settings=self.settings,
			storage=store or self.store,
		)


class ConditionalWrites(_Case):
	def test_invoice_whose_answer_was_lost(self):
		left = self.lose_answers()
		saved = self.upload_invoice()
		self.assertEqual(left, [0])
		version = self.only_version()
		self.assertEqual((saved["archive_status"], saved["archive_note"]), ("Uploaded", None))
		self.assertEqual(saved["archive_version_id"], version["VersionId"])

	def test_document_whose_answer_was_lost(self):
		left = self.lose_answers()
		stored = self.archive_document()
		self.assertEqual(left, [0])
		version = self.only_version()
		self.assertEqual(stored.version_id, version["VersionId"])
		self.assertEqual(self.head(stored.key)["ObjectLockRetainUntilDate"], end_of(YEAR + 8))

	def test_document_whose_answers_were_all_lost_and_that_is_sent_again(self):
		self.lose_answers(20)
		with self.assertRaises(ConnectionClosedError):
			self.archive_document()
		stored = self.archive_document()
		version = self.only_version()
		self.assertEqual((stored.version_id, stored.created), (version["VersionId"], False))

	def at_once(self, contents):
		"""All look at the free name before the first of them writes."""
		start = threading.Barrier(len(contents))
		# moto runs in this process and does not look and write in one step as a server does.
		server = nullcontext() if self.endpoint else threading.Lock()
		results, errors = [], []

		def worker(content):
			store = invoice.get_storage(self.settings)
			look, real = store.head, store.client._endpoint._do_get_response
			first = [True]

			def head(key, *args):
				found = look(key, *args)
				if first.pop() if first else False:
					start.wait(30)
				return found

			def answer(*args):
				with server:
					return real(*args)

			store.head = head
			with patch.object(store.client._endpoint, "_do_get_response", answer):
				try:
					results.append(self.archive_document(content=content, store=store))
				except Exception as exc:
					errors.append(exc)

		threads = [threading.Thread(target=worker, args=(content,)) for content in contents]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()
		return results, errors

	def test_four_uploads_of_the_same_content_at_once(self):
		results, errors = self.at_once([PDF] * 4)
		self.assertEqual(errors, [])
		version = self.only_version()
		self.assertEqual([r.version_id for r in results], [version["VersionId"]] * 4)
		self.assertEqual(sorted(r.created for r in results), [False, False, False, True])

	def test_four_uploads_of_different_content_at_once(self):
		contents = [PDF + bytes([65 + n]) for n in range(4)]
		results, errors = self.at_once(contents)
		version = self.only_version()
		self.assertEqual([r.version_id for r in results], [version["VersionId"]])
		self.assertEqual([type(e) for e in errors], [storage.ChecksumMismatch] * 3)
		self.assertEqual(storage.sha256_hex(self.store.get(version["Key"])), results[0].sha256)

	def test_conflict_with_another_upload_is_tried_again(self):
		conflicts = [1]

		def conflict(params, **_kwargs):
			if conflicts:
				conflicts.pop()
				answer = {
					"Error": {"Code": "ConditionalRequestConflict"},
					"ResponseMetadata": {"HTTPStatusCode": 409},
				}
				raise ClientError(answer, "PutObject")

		self.client.meta.events.register("before-call.s3.PutObject", conflict)
		self.assertTrue(self.archive_document().created)
		self.assertEqual(conflicts, [])
		self.assertEqual(len(self.versions()), 1)

	def test_server_that_refuses_the_condition_still_archives(self):
		for number, (code, status) in enumerate((("NotImplemented", 501), ("InvalidArgument", 400))):
			with self.subTest(code):
				self.refuse_condition(code, status)
				stored = self.archive_document(f"DOC-{number}")
				self.assertTrue(stored.created)
				self.assertEqual(self.head(stored.key)["ObjectLockMode"], "COMPLIANCE")
				self.assertEqual(self.upload_invoice(f"INV-{number}")["archive_status"], "Uploaded")
				with self.assertRaises(storage.ChecksumMismatch):
					self.archive_document(f"DOC-{number}", PDF + b"other")

	def test_other_refusals_are_not_repeated_without_the_condition(self):
		for code, status in (("AccessDenied", 403), ("RequestTimeout", 400), ("InternalError", 500)):
			with self.subTest(code):
				self.refuse_condition(code, status)
				with self.assertRaisesRegex(ClientError, code):
					self.archive_document()
				self.assertEqual(self.versions(), [])
				self.client = invoice.get_storage(self.settings).client
				self.store.client = self.client

	def test_server_that_ignores_the_condition_still_archives(self):
		self.client.meta.events.register_last(
			"before-call.s3.PutObject",
			lambda params, **_kwargs: params["headers"].pop("If-None-Match", None) and None,
		)
		stored = self.archive_document()
		self.assertTrue(stored.created)
		self.assertFalse(self.archive_document().created)
		with self.assertRaises(storage.ChecksumMismatch):
			self.archive_document(content=PDF + b"other")
		self.assertEqual(len(self.versions()), 1)


class LongerRetention(_Case):
	def extend(self, stored, lock, **kwargs):
		values = {"sha256": stored.sha256, "version_id": stored.version_id, **kwargs}
		return self.store.extend_lock(stored.key, lock, **values)

	def assertUntouched(self, stored, mode, until):
		version = self.only_version()
		self.assertEqual(version["VersionId"], stored.version_id)
		head = self.head(stored.key)
		self.assertEqual(head["Metadata"]["sha256"], stored.sha256)
		self.assertEqual((head.get("ObjectLockMode"), head.get("ObjectLockRetainUntilDate")), (mode, until))

	def assertKept(self, stored):
		with self.assertRaises(ClientError):
			self.client.delete_object(Bucket=self.bucket, Key=stored.key, VersionId=stored.version_id)

	def test_later_date(self):
		stored = self.archive_document(year=YEAR - 1)
		self.extend(stored, storage.compliance_lock(YEAR))
		self.assertUntouched(stored, "COMPLIANCE", end_of(YEAR + 8))
		self.assertKept(stored)
		self.assertEqual(self.store.get(stored.key), PDF)

	def test_same_date_changes_nothing(self):
		stored = self.archive_document()
		with patch.object(self.client, "put_object_retention") as request:
			self.extend(stored, storage.compliance_lock(YEAR))
		request.assert_not_called()

	def test_earlier_date_is_refused(self):
		stored = self.archive_document()
		with self.assertRaises(storage.LockMismatch):
			self.extend(stored, storage.compliance_lock(YEAR - 1))
		self.assertUntouched(stored, "COMPLIANCE", end_of(YEAR + 8))

	def test_weaker_mode_is_refused_even_for_longer(self):
		stored = self.archive_document()
		with self.assertRaises(storage.LockMismatch):
			self.extend(stored, storage.Lock("GOVERNANCE", end_of(YEAR + 9)))
		self.assertUntouched(stored, "COMPLIANCE", end_of(YEAR + 8))

	def test_object_without_lock_gets_none(self):
		self.settings.lock_documents = 0
		stored = self.archive_document()
		with self.assertRaises(storage.LockMismatch):
			self.extend(stored, storage.compliance_lock(YEAR))
		self.assertUntouched(stored, None, None)

	def test_other_checksum_is_refused(self):
		stored = self.archive_document(year=YEAR - 1)
		with self.assertRaises(storage.ChecksumMismatch):
			self.extend(stored, storage.compliance_lock(YEAR), sha256="0" * 64)
		self.assertUntouched(stored, "COMPLIANCE", end_of(YEAR + 7))

	def test_missing_object_is_refused(self):
		stored = storage.StoredObject("acme/none.pdf", None, "0" * 64, False)
		with self.assertRaisesRegex(storage.ArchiveError, "none.pdf"):
			self.extend(stored, storage.compliance_lock(YEAR))

	def test_only_the_named_version_is_extended(self):
		if self.endpoint:
			self.skipTest("versitygw does not report the lock of an older version, so it is refused there")
		stored = self.archive_document(year=YEAR - 1)
		newer = self.client.put_object(
			Bucket=self.bucket,
			Key=stored.key,
			Body=b"other",
			ObjectLockMode="COMPLIANCE",
			ObjectLockRetainUntilDate=end_of(YEAR + 9),
		)
		self.extend(stored, storage.compliance_lock(YEAR))
		until = [
			self.head(stored.key, VersionId=version)["ObjectLockRetainUntilDate"]
			for version in (stored.version_id, newer["VersionId"])
		]
		self.assertEqual(until, [end_of(YEAR + 8), end_of(YEAR + 9)])

	def test_missing_right_is_reported(self):
		stored = self.archive_document(year=YEAR - 1)
		denied = ClientError({"Error": {"Code": "AccessDenied"}}, "PutObjectRetention")
		with (
			patch.object(self.client, "put_object_retention", side_effect=denied),
			self.assertRaisesRegex(ClientError, "AccessDenied"),
		):
			self.extend(stored, storage.compliance_lock(YEAR))
		self.assertUntouched(stored, "COMPLIANCE", end_of(YEAR + 7))

	def test_answer_that_changed_nothing_is_not_taken_for_a_yes(self):
		stored = self.archive_document(year=YEAR - 1)
		with (
			patch.object(self.client, "put_object_retention"),
			self.assertRaises(storage.LockMismatch),
		):
			self.extend(stored, storage.compliance_lock(YEAR))

	def test_random_requests_never_shorten_or_weaken(self):
		rng = random.Random(20261228)
		now = datetime.now(UTC).replace(microsecond=0)
		for number in range(12):
			mode, until = rng.choice(storage.LOCK_MODES), now + timedelta(days=rng.randint(1, 4000))
			stored = self.store.put(f"acme/{number}.pdf", PDF, lock=storage.Lock(mode, until))
			for _step in range(6):
				# Never from GOVERNANCE to COMPLIANCE: servers may ask for a further right for that.
				wanted = rng.choice(("GOVERNANCE", mode)), now + timedelta(days=rng.randint(1, 4000))
				allowed = wanted[1] >= until and not (wanted[0] == "GOVERNANCE" and mode == "COMPLIANCE")
				with self.subTest(number=number, before=(mode, until), wanted=wanted):
					try:
						self.extend(stored, storage.Lock(*wanted))
						done = True
					except storage.LockMismatch:
						done = False
					self.assertEqual(done, allowed)
					if done:
						mode, until = wanted
					head = self.head(stored.key)
					self.assertEqual(
						(head["ObjectLockMode"], head["ObjectLockRetainUntilDate"]), (mode, until)
					)


if __name__ == "__main__":
	unittest.main()
