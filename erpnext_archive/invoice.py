# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Archive Sales Invoices: render once, keep the file, upload it unchanged.

Flow
----
1. ``on_submit`` (or the button on the invoice) calls :func:`archive`, which renders the PDF
   **once** via :func:`get_archived_pdf`, stores it as a private File on the invoice and records
   its SHA-256. Synchronous on purpose: an app that books the shipment and sends the invoice
   mail in the same request must attach exactly this file.
2. The upload runs as a job after the commit (:func:`upload`). It never re-renders.
3. Apps that send invoices ask :func:`provide_invoice_pdf` (hook ``invoice_pdf_provider``)
   instead of calling ``frappe.attach_print`` themselves.

``get_storage`` is the single place that builds the S3 client; tests replace it.
"""

from __future__ import annotations

import random

import frappe
from frappe import _
from frappe.utils import cint, getdate, now_datetime

from erpnext_archive import einvoice
from erpnext_archive.storage import (
	BUCKET_DOCUMENTS,
	BUCKET_INVOICES,
	BUCKET_KINDS,
	DEFAULT_RETENTION_YEARS,
	ArchiveError,
	ArchiveStorage,
	ChecksumMismatch,
	Lock,
	build_key,
	resolve_lock,
	retain_until_for_year,
	sha256_hex,
)
from erpnext_archive.storage import (
	expected_lock_mode as _expected_lock_mode,
)

SETTINGS = "Archive Settings"
SUPPORTED = ("Sales Invoice",)


class ArchiveConfigError(frappe.ValidationError):
	"""The archive is enabled but cannot work (missing keys, prefix, bucket)."""


class ArchiveUnavailable(frappe.ValidationError):
	"""The archive is responsible for this invoice but has no file for it."""


# --------------------------------------------------------------------------- settings / storage


def get_settings():
	return frappe.get_cached_doc(SETTINGS)


def is_enabled(settings=None) -> bool:
	settings = settings or get_settings()
	return bool(cint(settings.enabled))


def is_production(settings) -> bool:
	return settings.mode == "Production"


def _bucket_name(settings, bucket_kind: str) -> str:
	if bucket_kind == BUCKET_INVOICES:
		if not settings.bucket_invoices:
			raise ArchiveConfigError(_("No invoice bucket configured in Archive Settings"))
		return settings.bucket_invoices
	if bucket_kind == BUCKET_DOCUMENTS:
		if not settings.bucket_documents:
			raise ArchiveConfigError(_("No document bucket configured in Archive Settings"))
		return settings.bucket_documents
	raise ValueError(f"unknown bucket kind {bucket_kind!r}")


def get_storage(settings, bucket_kind: str = BUCKET_INVOICES) -> ArchiveStorage:
	key = frappe.conf.get("archive_s3_key")
	secret = frappe.conf.get("archive_s3_secret")
	if not key or not secret:
		raise ArchiveConfigError(_("archive_s3_key / archive_s3_secret missing in site_config.json"))
	bucket = _bucket_name(settings, bucket_kind)

	import boto3

	client = boto3.client(
		"s3",
		region_name=settings.region or "eu-central-1",
		aws_access_key_id=key,
		aws_secret_access_key=secret,
		endpoint_url=frappe.conf.get("archive_s3_endpoint") or None,
	)
	return ArchiveStorage(client, bucket)


def company_prefix(settings, company: str) -> str:
	for row in settings.companies:
		if row.company == company and row.prefix:
			return row.prefix
	raise ArchiveConfigError(_("No archive prefix for company {0}").format(company))


def is_locked(settings, bucket_kind: str = BUCKET_INVOICES) -> bool:
	if bucket_kind == BUCKET_INVOICES:
		# Preview mode never locks invoices — draft/shadow invoices must not enter a locked bucket.
		return is_production(settings)
	if bucket_kind == BUCKET_DOCUMENTS:
		return bool(cint(settings.get("lock_documents")))
	raise ValueError(f"unknown bucket kind {bucket_kind!r}")


def retention_years_for(settings, bucket_kind: str = BUCKET_INVOICES) -> int:
	if bucket_kind not in BUCKET_KINDS:
		raise ValueError(f"unknown bucket kind {bucket_kind!r}")
	if bucket_kind == BUCKET_DOCUMENTS:
		override = cint(settings.get("document_retention_years"))
		if override > 0:
			return override
	return cint(settings.get("retention_years")) or DEFAULT_RETENTION_YEARS


def lock_for(settings, document_year: int, bucket_kind: str = BUCKET_INVOICES) -> Lock | None:
	return resolve_lock(
		locked=is_locked(settings, bucket_kind),
		document_year=document_year,
		retention_years=retention_years_for(settings, bucket_kind),
		test_lock_days=cint(settings.get("test_lock_days")),
	)


def expected_lock_mode(settings, bucket_kind: str = BUCKET_INVOICES) -> str | None:
	return _expected_lock_mode(
		locked=is_locked(settings, bucket_kind),
		test_lock_days=cint(settings.get("test_lock_days")),
	)


def object_key(settings, doc, ext: str = "pdf") -> str:
	kind = "gutschrift" if cint(doc.get("is_return")) else "rechnung"
	return build_key(
		settings.key_prefix or "",
		company_prefix(settings, doc.company),
		getdate(doc.posting_date).year,
		kind,
		doc.name,
		ext=ext,
	)


# --------------------------------------------------------------------------- render once


def _set(doctype: str, name: str, **values):
	frappe.db.set_value(doctype, name, values, update_modified=False)


def _read_file(file_url: str) -> bytes:
	name = frappe.db.get_value("File", {"file_url": file_url}, "name")
	if not name:
		raise ArchiveUnavailable(_("Archived file {0} no longer exists").format(file_url))
	content = frappe.get_doc("File", name).get_content()
	return content.encode() if isinstance(content, str) else content


def get_archived_pdf(doctype: str, name: str) -> dict:
	"""Return ``{"fname", "fcontent"}`` of the archived PDF, rendering it on the first call only.

	The same shape as ``frappe.attach_print``, so callers can put it into ``attachments``.
	A second call returns the stored file; if that file was changed or deleted, it raises
	instead of rendering a new one.
	"""
	if doctype not in SUPPORTED:
		raise ArchiveUnavailable(_("{0} is not archived").format(doctype))

	# Row lock: two requests sending the same invoice must not render it twice.
	row = frappe.db.get_value(
		doctype,
		name,
		["docstatus", "archive_file", "archive_sha256"],
		as_dict=True,
		for_update=True,
	)
	if not row:
		raise frappe.DoesNotExistError(_("{0} {1} not found").format(doctype, name))
	if row.docstatus == 0:
		raise ArchiveUnavailable(_("{0} is not submitted").format(name))

	fname = f"{name}.pdf"
	if row.archive_file:
		content = _read_file(row.archive_file)
		if sha256_hex(content) != row.archive_sha256:
			raise ArchiveUnavailable(
				_("Archived file of {0} differs from its recorded checksum").format(name)
			)
		return {"fname": fname, "fcontent": content}

	if row.archive_sha256:
		# A checksum without a file: the file was removed. Rendering again would produce a
		# different document than the one that may have been sent; a person decides.
		raise ArchiveUnavailable(_("Archived file of {0} is missing").format(name))

	pdf = frappe.attach_print(doctype, name, file_name=name)
	content = pdf["fcontent"]
	if isinstance(content, str):
		content = content.encode()
	content = einvoice.apply_pdf_postprocessors(doctype, name, content)
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": fname,
			"attached_to_doctype": doctype,
			"attached_to_name": name,
			"is_private": 1,
			"content": content,
		}
	).insert(ignore_permissions=True)
	_set(
		doctype,
		name,
		archive_file=file_doc.file_url,
		archive_sha256=sha256_hex(content),
		archive_rendered_at=now_datetime(),
		archive_status="Pending",
		archive_note=None,
	)
	return {"fname": fname, "fcontent": content}


def get_archived_xml(doctype: str, name: str) -> dict | None:
	"""Return ``{"fname", "fcontent"}`` of the archived XRechnung XML, generated once only.

	Returns ``None`` when the invoice is not a standalone XRechnung. Like
	:func:`get_archived_pdf`, a missing or modified XML file raises :class:`ArchiveUnavailable`
	rather than generating a new document.
	"""
	if doctype not in SUPPORTED:
		raise ArchiveUnavailable(_("{0} is not archived").format(doctype))

	row = frappe.db.get_value(
		doctype,
		name,
		["docstatus", "archive_xml_file", "archive_xml_sha256"],
		as_dict=True,
		for_update=True,
	)
	if not row:
		raise frappe.DoesNotExistError(_("{0} {1} not found").format(doctype, name))
	if row.docstatus == 0:
		raise ArchiveUnavailable(_("{0} is not submitted").format(name))

	fname = f"{name}.xml"
	if row.archive_xml_file:
		content = _read_file(row.archive_xml_file)
		if sha256_hex(content) != row.archive_xml_sha256:
			raise ArchiveUnavailable(
				_("Archived XML file of {0} differs from its recorded checksum").format(name)
			)
		return {"fname": fname, "fcontent": content}

	if row.archive_xml_sha256:
		raise ArchiveUnavailable(_("Archived XML file of {0} is missing").format(name))

	if not einvoice.is_xrechnung(doctype, name):
		return None

	content = einvoice.generate_xml(doctype, name)
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": fname,
			"attached_to_doctype": doctype,
			"attached_to_name": name,
			"is_private": 1,
			"content": content,
		}
	).insert(ignore_permissions=True)
	_set(
		doctype,
		name,
		archive_xml_file=file_doc.file_url,
		archive_xml_sha256=sha256_hex(content),
		archive_xml_status="Pending",
	)
	return {"fname": fname, "fcontent": content}


# --------------------------------------------------------------------------- upload


def enqueue_upload(doctype: str, name: str):
	frappe.enqueue(
		"erpnext_archive.invoice.upload",
		queue="short",
		doctype=doctype,
		name=name,
		enqueue_after_commit=True,
		job_id=f"archive-upload::{doctype}::{name}",
		deduplicate=True,
	)


def upload(doctype: str, name: str, storage: ArchiveStorage | None = None) -> str:
	"""Upload the stored file(s). Returns the resulting archive status. Never re-renders."""
	settings = get_settings()
	if not is_enabled(settings):
		return "disabled"
	doc = frappe.db.get_value(
		doctype,
		name,
		[
			"name",
			"company",
			"posting_date",
			"is_return",
			"archive_file",
			"archive_sha256",
			"archive_xml_file",
			"archive_xml_sha256",
		],
		as_dict=True,
	)
	if not doc or not doc.archive_file:
		_set(doctype, name, archive_status="Deviation", archive_note="no archived file")
		return "Deviation"
	lock = lock_for(settings, getdate(doc.posting_date).year)
	try:
		content = _read_file(doc.archive_file)
		if sha256_hex(content) != doc.archive_sha256:
			raise ArchiveUnavailable(_("stored file differs from its recorded checksum"))
		storage = storage or get_storage(settings)
		key = object_key(settings, doc)
		stored = storage.put(
			key,
			content,
			lock=lock,
			metadata={"doctype": doctype, "name": name, "company": doc.company},
		)
	except (ChecksumMismatch, ArchiveUnavailable) as exc:
		_set(doctype, name, archive_status="Deviation", archive_note=str(exc)[:1000])
		frappe.log_error(title=f"Archive deviation {name}", message=frappe.get_traceback())
		return "Deviation"
	except Exception as exc:
		_set(doctype, name, archive_status="Failed", archive_note=str(exc)[:1000])
		frappe.log_error(title=f"Archive upload {name}", message=frappe.get_traceback())
		return "Failed"

	uploaded_at = now_datetime()
	pdf_updates = {
		"archive_key": stored.key,
		"archive_version_id": stored.version_id,
		"archive_uploaded_at": uploaded_at,
	}

	needs_xml = bool(doc.archive_xml_file or doc.archive_xml_sha256 or einvoice.is_xrechnung(doctype, name))
	if needs_xml:
		if not doc.archive_xml_file:
			_set(
				doctype,
				name,
				**pdf_updates,
				archive_xml_status="Deviation",
				archive_status="Deviation",
				archive_note="no archived xml file",
			)
			return "Deviation"
		try:
			xml_content = _read_file(doc.archive_xml_file)
			if sha256_hex(xml_content) != doc.archive_xml_sha256:
				raise ArchiveUnavailable(_("stored xml file differs from its recorded checksum"))
			xml_key = object_key(settings, doc, ext="xml")
			stored_xml = storage.put(
				xml_key,
				xml_content,
				content_type="application/xml",
				lock=lock,
				metadata={
					"doctype": doctype,
					"name": name,
					"company": doc.company,
					"format": "xrechnung",
				},
			)
		except (ChecksumMismatch, ArchiveUnavailable) as exc:
			_set(
				doctype,
				name,
				**pdf_updates,
				archive_xml_status="Deviation",
				archive_status="Deviation",
				archive_note=f"xml: {exc}"[:1000],
			)
			frappe.log_error(title=f"Archive XML deviation {name}", message=frappe.get_traceback())
			return "Deviation"
		except Exception as exc:
			_set(
				doctype,
				name,
				**pdf_updates,
				archive_xml_status="Failed",
				archive_status="Failed",
				archive_note=f"xml: {exc}"[:1000],
			)
			frappe.log_error(title=f"Archive XML upload {name}", message=frappe.get_traceback())
			return "Failed"
		_set(
			doctype,
			name,
			**pdf_updates,
			archive_status="Uploaded",
			archive_xml_status="Uploaded",
			archive_xml_key=stored_xml.key,
			archive_xml_version_id=stored_xml.version_id,
			archive_note=None,
		)
		return "Uploaded"

	_set(
		doctype,
		name,
		**pdf_updates,
		archive_status="Uploaded",
		archive_note=None,
	)
	return "Uploaded"


# --------------------------------------------------------------------------- entry points


def archive(doctype: str, name: str) -> bool:
	"""Render (once) and queue the upload. Returns False when rendering failed."""
	if einvoice.is_xrechnung(doctype, name):
		try:
			get_archived_xml(doctype, name)
		except Exception as exc:
			_set(
				doctype,
				name,
				archive_status="Failed",
				archive_xml_status="Failed",
				archive_note=f"render xml: {exc}"[:1000],
			)
			frappe.log_error(title=f"Archive XML render {name}", message=frappe.get_traceback())
			return False
	try:
		get_archived_pdf(doctype, name)
	except Exception as exc:
		_set(doctype, name, archive_status="Failed", archive_note=f"render: {exc}"[:1000])
		frappe.log_error(title=f"Archive render {name}", message=frappe.get_traceback())
		return False
	enqueue_upload(doctype, name)
	return True


def _sampled(settings) -> bool:
	percent = cint(settings.sample_percent)
	return percent > 0 and random.uniform(0, 100) < percent


def on_submit(doc, method=None):
	settings = get_settings()
	if not is_enabled(settings):
		return
	if not is_production(settings) and not _sampled(settings):
		return
	# A failed render must not undo the booking; it shows up in the daily check.
	archive(doc.doctype, doc.name)


def on_cancel(doc, method=None):
	if not (doc.get("archive_key") or doc.get("archive_xml_key")) or not is_enabled():
		return
	frappe.enqueue(
		"erpnext_archive.invoice.tag_cancelled",
		queue="short",
		doctype=doc.doctype,
		name=doc.name,
		enqueue_after_commit=True,
	)


def tag_cancelled(doctype: str, name: str, storage: ArchiveStorage | None = None):
	"""Mark the object(s) as cancelled. They stay in the bucket: the credit note is a new one."""
	row = frappe.db.get_value(doctype, name, ["archive_key", "archive_xml_key"], as_dict=True)
	if not row:
		return
	keys = [k for k in (row.archive_key, row.archive_xml_key) if k]
	if not keys:
		return
	try:
		target_storage = storage or get_storage(get_settings())
		for key in keys:
			target_storage.tag(key, {"storniert": "1"})
	except Exception:
		frappe.log_error(title=f"Archive cancel tag {name}", message=frappe.get_traceback())


@frappe.whitelist(methods=["POST"])
def archive_now(doctype: str, name: str) -> str:
	"""Button on the invoice: archive this one now (also in Preview mode)."""
	frappe.only_for(("Accounts Manager", "System Manager"))
	if doctype not in SUPPORTED:
		frappe.throw(_("{0} is not archived").format(doctype))
	if not is_enabled():
		frappe.throw(_("The archive is not enabled"))
	if not archive(doctype, name):
		frappe.throw(_("The invoice could not be archived, see the Error Log"))
	return frappe.db.get_value(doctype, name, "archive_status")


def provide_invoice_pdf(doctype: str, name: str) -> dict | None:
	"""Hook ``invoice_pdf_provider``.

	* ``None``: the archive is not responsible — the caller renders as before.
	* ``{"fname", "fcontent"}``: send exactly this file.
	* raises: the archive is responsible but has no file — the caller must not send the
	  invoice without it.
	"""
	settings = get_settings()
	if not is_enabled(settings) or doctype not in SUPPORTED:
		return None
	if not is_production(settings):
		# Preview: hand out an archived file if one exists, otherwise stay out of the way.
		if not frappe.db.get_value(doctype, name, "archive_file"):
			return None
		return get_archived_pdf(doctype, name)
	pdf = get_archived_pdf(doctype, name)
	if frappe.db.get_value(doctype, name, "archive_status") != "Uploaded":
		enqueue_upload(doctype, name)
	return pdf


def provide_invoice_attachments(doctype: str, name: str) -> list[dict] | None:
	"""Hook ``invoice_attachments_provider``: return all archived attachments for *name*.

	For plain PDF and hybrid ZUGFeRD invoices this returns ``[pdf]``. For standalone
	XRechnung invoices it returns ``[xml, pdf]`` so callers attach both the legal XML
	and the human-readable PDF from the exact archived copies.
	"""
	settings = get_settings()
	if not is_enabled(settings) or doctype not in SUPPORTED:
		return None
	if not is_production(settings):
		row = frappe.db.get_value(doctype, name, ["archive_file", "archive_xml_file"], as_dict=True)
		if not row or (not row.archive_file and not row.archive_xml_file):
			return None
		attachments: list[dict] = []
		if row.archive_xml_file:
			attachments.append(get_archived_xml(doctype, name))
		if row.archive_file:
			attachments.append(get_archived_pdf(doctype, name))
		return attachments

	attachments = []
	xml = get_archived_xml(doctype, name)
	if xml is not None:
		attachments.append(xml)
	attachments.append(get_archived_pdf(doctype, name))
	if frappe.db.get_value(doctype, name, "archive_status") != "Uploaded":
		enqueue_upload(doctype, name)
	return attachments


__all__ = [
	"BUCKET_DOCUMENTS",
	"BUCKET_INVOICES",
	"ArchiveConfigError",
	"ArchiveError",
	"ArchiveUnavailable",
	"archive",
	"archive_now",
	"expected_lock_mode",
	"get_archived_pdf",
	"get_archived_xml",
	"get_storage",
	"is_locked",
	"lock_for",
	"provide_invoice_attachments",
	"provide_invoice_pdf",
	"retention_years_for",
	"upload",
]
