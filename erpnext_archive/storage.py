# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""S3 storage for archived documents — deliberately Frappe-free.

Everything here works on plain bytes and a boto3 client, so it runs in unit tests against
moto without a site. The Frappe side (settings, files, documents) lives in ``invoice.py``.

Three rules this module enforces:

* **Never overwrite.** If the key already exists with the same SHA-256, nothing happens. If it
  exists with a different one, :class:`ChecksumMismatch` is raised — an archived invoice is the
  one the customer received, a second rendering is a different document.
* **The checksum travels with the upload.** ``ChecksumSHA256`` makes S3 reject a corrupted
  body; the hex digest is also stored as object metadata so a later check can compare it.
* **A lock is verified, not assumed.** When a lock is requested, the retention is read back
  after the upload (HEAD). S3 already refuses lock headers on a bucket without Object Lock; reading
  the retention back also catches a wrong date or mode.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

LOCK_MODES = ("COMPLIANCE", "GOVERNANCE")
DEFAULT_RETENTION_YEARS = 8
BUCKET_INVOICES = "invoices"
BUCKET_DOCUMENTS = "documents"
BUCKET_KINDS = (BUCKET_INVOICES, BUCKET_DOCUMENTS)


class ArchiveError(Exception):
	"""Base class for archive failures."""


class ChecksumMismatch(ArchiveError):
	"""The key exists with different content."""


class LockMismatch(ArchiveError):
	"""The object is not locked the way it was requested."""


@dataclass(frozen=True)
class Lock:
	mode: str
	retain_until: datetime

	def __post_init__(self):
		if self.mode not in LOCK_MODES:
			raise ValueError(f"unknown lock mode {self.mode!r}")
		if self.retain_until.tzinfo is None:
			raise ValueError("retain_until must be timezone-aware")


@dataclass(frozen=True)
class StoredObject:
	key: str
	version_id: str | None
	sha256: str
	created: bool  # False when the identical object was already there


def sha256_hex(data: bytes) -> str:
	return hashlib.sha256(data).hexdigest()


def _sha256_b64(data: bytes) -> str:
	return base64.b64encode(hashlib.sha256(data).digest()).decode()


_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_segment(value: str) -> str:
	"""One path segment: letters, digits, dot, dash, underscore. Never empty."""
	cleaned = _UNSAFE.sub("-", str(value)).strip("-.")
	if not cleaned:
		raise ValueError(f"empty key segment from {value!r}")
	return cleaned


def build_key(prefix: str, company_prefix: str, year: int, kind: str, number: str, ext: str = "pdf") -> str:
	"""``<prefix><company>/<year>/<kind>/<number>.<ext>``, e.g. ``dev/acme/2026/rechnung/INV-2026-00001.pdf``.

	``prefix`` is either empty or ends with ``/`` (``dev/`` on development sites).
	"""
	if prefix and not prefix.endswith("/"):
		prefix += "/"
	return (
		f"{prefix}{safe_segment(company_prefix)}/{int(year)}/{safe_segment(kind)}/"
		f"{safe_segment(number)}.{safe_segment(ext)}"
	)


def retain_until_for_year(document_year: int, years: int = DEFAULT_RETENTION_YEARS) -> datetime:
	"""31 December of ``document_year + years``, end of day UTC (§ 147 AO counts from year end)."""
	retention_years = int(years)
	if retention_years < 1:
		raise ValueError(f"retention years must be >= 1, got {years!r}")
	return datetime(int(document_year) + retention_years, 12, 31, 23, 59, 59, tzinfo=UTC)


def compliance_lock(document_year: int, years: int = DEFAULT_RETENTION_YEARS) -> Lock:
	"""S3 Object Lock in ``COMPLIANCE`` mode until 31 December of ``document_year + years``."""
	return Lock("COMPLIANCE", retain_until_for_year(document_year, years))


def governance_lock(days: int, *, now: datetime | None = None) -> Lock:
	"""S3 Object Lock in ``GOVERNANCE`` mode for ``days`` days (for test buckets)."""
	lock_days = int(days)
	if lock_days < 1:
		raise ValueError(f"governance lock days must be >= 1, got {days!r}")
	base = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
	return Lock("GOVERNANCE", base + timedelta(days=lock_days))


def resolve_lock(
	*,
	locked: bool,
	document_year: int,
	retention_years: int = DEFAULT_RETENTION_YEARS,
	test_lock_days: int = 0,
	now: datetime | None = None,
) -> Lock | None:
	"""Compute the S3 Object Lock for an upload, or ``None`` when locking is disabled.

	When ``locked`` is False (preview / plain bucket without Object Lock), always returns ``None``.
	When ``locked`` is True and ``test_lock_days > 0``, returns a short ``GOVERNANCE`` lock for test
	buckets; otherwise returns a ``COMPLIANCE`` lock until 31 December of ``document_year + retention_years``.
	"""
	if not locked:
		return None
	days = int(test_lock_days)
	if days < 0:
		raise ValueError(f"test_lock_days cannot be negative, got {test_lock_days!r}")
	if days > 0:
		return governance_lock(days, now=now)
	return compliance_lock(document_year, retention_years)


def expected_lock_mode(*, locked: bool, test_lock_days: int = 0) -> str | None:
	"""Return the expected S3 Object Lock mode (``COMPLIANCE``/``GOVERNANCE``) or ``None``."""
	if not locked:
		return None
	days = int(test_lock_days)
	if days < 0:
		raise ValueError(f"test_lock_days cannot be negative, got {test_lock_days!r}")
	return "GOVERNANCE" if days > 0 else "COMPLIANCE"


def ascii_metadata(values: dict) -> dict:
	"""S3 metadata is ASCII only; percent-encode anything else (``Müller`` → ``M%C3%BCller``)."""
	return {str(k): quote(str(v), safe=" -_.,:;/@&()+=") for k, v in values.items()}


def _is_missing(exc: Exception) -> bool:
	code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
	return code in ("404", "NoSuchKey", "NotFound")


class ArchiveStorage:
	def __init__(self, client, bucket: str):
		self.client = client
		self.bucket = bucket

	def head(self, key: str) -> dict | None:
		try:
			return self.client.head_object(Bucket=self.bucket, Key=key)
		except Exception as exc:
			if _is_missing(exc):
				return None
			raise

	@staticmethod
	def _stored_sha(head: dict) -> str:
		return (head.get("Metadata") or {}).get("sha256", "")

	def put(
		self,
		key: str,
		data: bytes,
		*,
		content_type: str = "application/pdf",
		lock: Lock | None = None,
		metadata: dict | None = None,
	) -> StoredObject:
		digest = sha256_hex(data)
		existing = self.head(key)
		if existing is not None:
			stored = self._stored_sha(existing)
			if stored != digest:
				raise ChecksumMismatch(
					f"{key} exists with sha256 {stored or '(none)'}, refusing to replace it with {digest}"
				)
			if lock is not None:
				self.verify_lock(key, lock)
			return StoredObject(key, existing.get("VersionId"), digest, created=False)

		meta = ascii_metadata({**(metadata or {}), "sha256": digest})
		kwargs = {
			"Bucket": self.bucket,
			"Key": key,
			"Body": data,
			"ContentType": content_type,
			# Object Lock uploads need Content-MD5 or the SDK checksum header; send both.
			"ChecksumAlgorithm": "SHA256",
			"ChecksumSHA256": _sha256_b64(data),
			"ContentMD5": base64.b64encode(hashlib.md5(data).digest()).decode(),
			"Metadata": meta,
		}
		if lock is not None:
			kwargs["ObjectLockMode"] = lock.mode
			kwargs["ObjectLockRetainUntilDate"] = lock.retain_until
		response = self.client.put_object(**kwargs)
		if lock is not None:
			self.verify_lock(key, lock)
		return StoredObject(key, response.get("VersionId"), digest, created=True)

	def verify_lock(self, key: str, lock: Lock) -> None:
		# HEAD carries the retention when the caller may read it (s3:GetObjectRetention).
		head = self.head(key) or {}
		mode = head.get("ObjectLockMode")
		until = head.get("ObjectLockRetainUntilDate")
		if mode != lock.mode:
			raise LockMismatch(f"{key}: lock mode {mode!r}, expected {lock.mode!r}")
		if until is None or until.astimezone(UTC) < lock.retain_until.replace(microsecond=0):
			raise LockMismatch(f"{key}: retained until {until}, expected at least {lock.retain_until}")

	def check(
		self,
		key: str,
		sha256: str,
		lock_mode: str | None = None,
		min_retain_until: datetime | None = None,
	) -> str | None:
		"""Return ``None`` when the object matches, otherwise a short reason."""
		existing = self.head(key)
		if existing is None:
			return "fehlt"
		if self._stored_sha(existing) != sha256:
			return "pruefsumme"
		if lock_mode and existing.get("ObjectLockMode") != lock_mode:
			return "sperre"
		if min_retain_until is not None:
			until = existing.get("ObjectLockRetainUntilDate")
			expected = min_retain_until.astimezone(UTC).replace(microsecond=0)
			if until is None or until.astimezone(UTC) < expected:
				return "sperre"
		return None

	def tag(self, key: str, tags: dict) -> None:
		self.client.put_object_tagging(
			Bucket=self.bucket,
			Key=key,
			Tagging={"TagSet": [{"Key": k, "Value": str(v)} for k, v in tags.items()]},
		)

	def get(self, key: str) -> bytes:
		return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
