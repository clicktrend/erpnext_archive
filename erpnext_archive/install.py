# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Custom fields that record the archived copy on each invoice."""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

ARCHIVE_STATUSES = ["", "Pending", "Uploaded", "Failed", "Deviation"]


def _field(fieldname, label, fieldtype="Data", **extra):
	return {
		"fieldname": fieldname,
		"label": label,
		"fieldtype": fieldtype,
		"read_only": 1,
		"no_copy": 1,
		"allow_on_submit": 1,
		"print_hide": 1,
		"report_hide": 0,
		**extra,
	}


def custom_fields() -> dict:
	fields = [
		{
			"fieldname": "archive_section",
			"label": "Archive",
			"fieldtype": "Section Break",
			"collapsible": 1,
			"insert_after": "remarks",
			"print_hide": 1,
		},
		_field(
			"archive_status",
			"Archive Status",
			"Select",
			options="\n".join(ARCHIVE_STATUSES),
			in_standard_filter=1,
			insert_after="archive_section",
		),
		_field("archive_file", "Archived File", insert_after="archive_status"),
		_field("archive_sha256", "SHA-256", insert_after="archive_file"),
		_field("archive_rendered_at", "Rendered At", "Datetime", insert_after="archive_sha256"),
		_field(
			"archive_xml_status",
			"XML Archive Status",
			"Select",
			options="\n".join(ARCHIVE_STATUSES),
			insert_after="archive_rendered_at",
		),
		_field("archive_xml_file", "Archived XML File", insert_after="archive_xml_status"),
		_field("archive_xml_sha256", "XML SHA-256", insert_after="archive_xml_file"),
		{"fieldname": "archive_column", "fieldtype": "Column Break", "insert_after": "archive_xml_sha256"},
		_field("archive_key", "Object Key", insert_after="archive_column"),
		_field("archive_version_id", "Object Version", insert_after="archive_key"),
		_field("archive_uploaded_at", "Uploaded At", "Datetime", insert_after="archive_version_id"),
		_field("archive_xml_key", "XML Object Key", insert_after="archive_uploaded_at"),
		_field("archive_xml_version_id", "XML Object Version", insert_after="archive_xml_key"),
		_field("archive_note", "Archive Note", "Small Text", insert_after="archive_xml_version_id"),
	]
	return {"Sales Invoice": fields}


def after_install():
	create_custom_fields(custom_fields(), update=True)


def after_migrate():
	create_custom_fields(custom_fields(), update=True)
