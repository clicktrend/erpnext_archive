# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Optional integration with ``eu_einvoice`` (ZUGFeRD/Factur-X and XRechnung).

``erpnext_archive`` has no hard dependency on ``eu_einvoice`` so sites without e-invoicing
(such as B2C instances) run unchanged. When ``eu_einvoice`` is installed on the site and a
Sales Invoice carries an ``einvoice_profile``:

* **ZUGFeRD / Factur-X** (any profile other than ``XRECHNUNG``): embeds the e-invoice XML
  into the rendered PDF (and converts to PDF/A-3 when Ghostscript is present). Fail-closed:
  if embedding fails or produces a PDF without embedded XML, archiving raises instead of
  locking an invalid plain PDF.
* **XRechnung** (``einvoice_profile == "XRECHNUNG"``): generates the standalone CII XML once
  so it can be stored and uploaded alongside the human-readable PDF.
"""

from __future__ import annotations

import io

import frappe

XRECHNUNG_PROFILE = "XRECHNUNG"


def is_installed() -> bool:
	return "eu_einvoice" in frappe.get_installed_apps()


def get_profile(doctype: str, name: str) -> str:
	if not is_installed():
		return ""
	if not frappe.get_meta(doctype).has_field("einvoice_profile"):
		return ""
	return (frappe.db.get_value(doctype, name, "einvoice_profile") or "").strip()


def is_xrechnung(doctype: str, name: str) -> bool:
	return get_profile(doctype, name) == XRECHNUNG_PROFILE


def needs_zugferd(doctype: str, name: str) -> bool:
	profile = get_profile(doctype, name)
	return bool(profile) and profile != XRECHNUNG_PROFILE


def has_embedded_xml(pdf_bytes: bytes) -> bool:
	"""Return True if *pdf_bytes* contains an embedded Factur-X/ZUGFeRD XML attachment."""
	if not pdf_bytes:
		return False
	try:
		from facturx import get_facturx_xml_from_pdf

		_filename, xml_bytes = get_facturx_xml_from_pdf(pdf_bytes, check_xsd=False)
		return bool(xml_bytes)
	except ImportError:
		pass
	except Exception:
		return False

	try:
		from pypdf import PdfReader

		reader = PdfReader(io.BytesIO(pdf_bytes))
		for fname in reader.attachments:
			if str(fname).lower().endswith(".xml"):
				return True
	except Exception:
		return False
	return False


def embed_pdf_xml(doctype: str, name: str, pdf_bytes: bytes) -> bytes:
	"""Embed ZUGFeRD/Factur-X XML into *pdf_bytes* via ``eu_einvoice`` (fail-closed)."""
	# Forward-compatible with Frappe's after_print hook (eu_einvoice PR #305):
	# if attach_print already embedded the XML, do not embed a second time.
	if has_embedded_xml(pdf_bytes):
		return pdf_bytes

	from eu_einvoice.european_e_invoice.einvoice import (
		_is_ghostscript_installed,
		attach_xml_to_pdf,
	)

	if not _is_ghostscript_installed():
		frappe.logger("erpnext_archive").warning(
			"Ghostscript (gs) is not installed; ZUGFeRD PDF for %s %s will not be converted to PDF/A-3",
			doctype,
			name,
		)

	result = attach_xml_to_pdf(name, pdf_bytes, doctype=doctype)
	if not result or not has_embedded_xml(result):
		raise RuntimeError(f"eu_einvoice did not embed e-invoice XML into PDF for {doctype} {name}")
	return result


def generate_xml(doctype: str, name: str) -> bytes:
	"""Generate standalone e-invoice XML via ``eu_einvoice`` (fail-closed)."""
	from eu_einvoice.european_e_invoice.einvoice import get_einvoice

	xml = get_einvoice(name, doctype=doctype)
	xml_bytes = xml.encode("utf-8") if isinstance(xml, str) else xml
	stripped = (xml_bytes or b"").lstrip(b"\xef\xbb\xbf \t\r\n")
	if not stripped.startswith(b"<"):
		raise RuntimeError(f"eu_einvoice returned invalid XML for {doctype} {name}")
	return xml_bytes


def apply_pdf_postprocessors(doctype: str, name: str, pdf_bytes: bytes) -> bytes:
	"""Run ``archive_pdf_postprocessor`` hooks and optional ``eu_einvoice`` ZUGFeRD embedding."""
	content = pdf_bytes
	for hook_path in frappe.get_hooks("archive_pdf_postprocessor") or []:
		content = frappe.get_attr(hook_path)(doctype, name, content)
	if needs_zugferd(doctype, name):
		content = embed_pdf_xml(doctype, name, content)
	return content
