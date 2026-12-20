# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Daily check: every invoice that should be archived has its object.

* Not uploaded yet (or failed): upload the stored file now.
* Uploaded within ``reconcile_days``: compare checksum and lock with the bucket; a missing
  object is uploaded again from the stored file.
* No stored file: a deviation for a person to decide — never re-rendered here.

The result goes to ``Archive Settings`` and, if ``archive_heartbeat_url`` is set in
site_config, to that URL (``<url>`` on success, ``<url>/fail`` otherwise, body = summary).
An enabled archive that cannot run (missing keys, prefix) reports a failure, never silence.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

import frappe
from frappe.utils import cint, now_datetime

from erpnext_archive import einvoice, invoice

DOCTYPE = "Sales Invoice"
MAX_LISTED = 20


def _candidates(settings) -> list:
	fields = [
		"name",
		"archive_status",
		"archive_file",
		"archive_sha256",
		"archive_key",
		"archive_uploaded_at",
		"archive_xml_status",
		"archive_xml_file",
		"archive_xml_sha256",
		"archive_xml_key",
	]
	if einvoice.is_installed() and frappe.get_meta(DOCTYPE).has_field("einvoice_profile"):
		fields.append("einvoice_profile")
	if invoice.is_production(settings):
		filters = {"docstatus": ["in", [1, 2]], "posting_date": [">=", settings.start_date]}
	else:
		filters = {"docstatus": ["in", [1, 2]], "archive_sha256": ["is", "set"]}
	return frappe.get_all(DOCTYPE, filters=filters, fields=fields, order_by="posting_date asc")


def _expects_xml(settings, row) -> bool:
	if row.get("archive_xml_sha256"):
		return True
	return invoice.is_production(settings) and row.get("einvoice_profile") == einvoice.XRECHNUNG_PROFILE


def check(settings, storage) -> tuple[Counter, list[str]]:
	counts: Counter = Counter()
	problems: list[str] = []
	recheck_after = now_datetime() - timedelta(days=cint(settings.reconcile_days) or 35)
	lock_mode = invoice.expected_lock_mode(settings)

	for row in _candidates(settings):
		if not row.archive_sha256:
			# Production only: the PDF was never rendered (render failed at submit).
			invoice._set(DOCTYPE, row.name, archive_status="Deviation", archive_note="no archived file")
			counts["kein PDF"] += 1
			problems.append(f"{row.name}: kein PDF")
			continue

		expects_xml = _expects_xml(settings, row)
		if expects_xml and not row.archive_xml_sha256:
			invoice._set(
				DOCTYPE,
				row.name,
				archive_status="Deviation",
				archive_xml_status="Deviation",
				archive_note="no archived xml file",
			)
			counts["kein XML"] += 1
			problems.append(f"{row.name}: kein XML")
			continue

		needs_upload = (
			row.archive_status != "Uploaded"
			or not row.archive_key
			or (expects_xml and (row.archive_xml_status != "Uploaded" or not row.archive_xml_key))
		)
		if needs_upload:
			status = invoice.upload(DOCTYPE, row.name, storage=storage)
			counts["nachgeladen" if status == "Uploaded" else status] += 1
			if status != "Uploaded":
				problems.append(f"{row.name}: {status}")
			continue

		if row.archive_uploaded_at and row.archive_uploaded_at < recheck_after:
			counts["ok (alt)"] += 1
			continue

		reason = storage.check(row.archive_key, row.archive_sha256, lock_mode)
		xml_reason = (
			storage.check(row.archive_xml_key, row.archive_xml_sha256, lock_mode) if expects_xml else None
		)

		if reason is None and xml_reason is None:
			counts["ok"] += 1
		elif reason in (None, "fehlt") and xml_reason in (None, "fehlt"):
			status = invoice.upload(DOCTYPE, row.name, storage=storage)
			counts["fehlte, nachgeladen" if status == "Uploaded" else status] += 1
			if status != "Uploaded":
				problems.append(f"{row.name}: fehlte, {status}")
		else:
			issue = reason if reason not in (None, "fehlt") else f"xml: {xml_reason}"
			updates = {"archive_status": "Deviation", "archive_note": f"bucket: {issue}"}
			if xml_reason not in (None, "fehlt"):
				updates["archive_xml_status"] = "Deviation"
			invoice._set(DOCTYPE, row.name, **updates)
			counts[issue] += 1
			problems.append(f"{row.name}: {issue}")
	return counts, problems


def summarize(counts: Counter, problems: list[str]) -> str:
	parts = [f"{k}: {v}" for k, v in sorted(counts.items())] or ["nichts zu prüfen"]
	text = ", ".join(parts)
	if problems:
		text += "\n" + "\n".join(problems[:MAX_LISTED])
		if len(problems) > MAX_LISTED:
			text += f"\n… und {len(problems) - MAX_LISTED} weitere"
	return text


def ping(ok: bool, body: str):
	url = frappe.conf.get("archive_heartbeat_url")
	if not url:
		return
	import requests

	try:
		requests.post(url.rstrip("/") + ("" if ok else "/fail"), data=body.encode()[:10000], timeout=10)
	except Exception:
		frappe.log_error(title="Archive heartbeat", message=frappe.get_traceback())


def run():
	settings = invoice.get_settings()
	if not invoice.is_enabled(settings):
		return None
	try:
		storage = invoice.get_storage(settings)
		counts, problems = check(settings, storage)
		ok = not problems
		result = summarize(counts, problems)
	except Exception as exc:
		frappe.log_error(title="Archive reconcile", message=frappe.get_traceback())
		ok, result = False, f"Abgleich nicht gelaufen: {exc}"
	frappe.db.set_single_value(
		invoice.SETTINGS,
		{"last_reconcile": now_datetime(), "last_reconcile_result": result[:5000]},
	)
	frappe.db.commit()
	ping(ok, result)
	return {"ok": ok, "result": result}
