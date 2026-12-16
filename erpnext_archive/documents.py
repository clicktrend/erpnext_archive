# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Archive incoming/purchase documents into the Document Bucket.

Uses the same S3 Object Lock rules as outgoing invoices (COMPLIANCE until 31 December of
``document_year + retention_years``, default 8 years, or GOVERNANCE for ``test_lock_days`` on
test buckets), controlled by ``Archive Settings.lock_documents`` so preview/plain buckets
without Object Lock stay cleanly supported.
"""

from __future__ import annotations

from frappe import _

from erpnext_archive import invoice
from erpnext_archive.storage import (
	BUCKET_DOCUMENTS,
	ArchiveStorage,
	Lock,
	StoredObject,
	build_key,
)


def get_storage(settings=None) -> ArchiveStorage:
	settings = settings or invoice.get_settings()
	return invoice.get_storage(settings, bucket_kind=BUCKET_DOCUMENTS)


def lock_for(settings, document_year: int) -> Lock | None:
	return invoice.lock_for(settings, document_year, bucket_kind=BUCKET_DOCUMENTS)


def expected_lock_mode(settings) -> str | None:
	return invoice.expected_lock_mode(settings, bucket_kind=BUCKET_DOCUMENTS)


def object_key(
	settings,
	company: str,
	document_year: int,
	kind: str,
	number: str,
	ext: str = "pdf",
) -> str:
	return build_key(
		settings.key_prefix or "",
		invoice.company_prefix(settings, company),
		document_year,
		kind,
		number,
		ext=ext,
	)


def archive_document(
	data: bytes,
	*,
	company: str,
	document_year: int,
	kind: str,
	number: str,
	ext: str = "pdf",
	content_type: str = "application/pdf",
	metadata: dict | None = None,
	settings=None,
	storage: ArchiveStorage | None = None,
) -> StoredObject:
	"""Upload one document into the Document Bucket, applying Object Lock when enabled."""
	settings = settings or invoice.get_settings()
	if not invoice.is_enabled(settings):
		raise invoice.ArchiveConfigError(_("The archive is not enabled"))
	target_storage = storage or get_storage(settings)
	key = object_key(settings, company, document_year, kind, number, ext=ext)
	meta = {
		"company": company,
		"kind": kind,
		"number": number,
		"document_year": str(int(document_year)),
		**(metadata or {}),
	}
	return target_storage.put(
		key,
		data,
		content_type=content_type,
		lock=lock_for(settings, document_year),
		metadata=meta,
	)


__all__ = [
	"archive_document",
	"expected_lock_mode",
	"get_storage",
	"lock_for",
	"object_key",
]
