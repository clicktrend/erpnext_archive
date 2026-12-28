# ERPNext Archive

Archive ERPNext Sales Invoices **once, unchanged** in Amazon S3 (or any S3-compatible store) with
Object Lock. The PDF the customer received is the PDF that is kept.

Built for German retention rules (GoBD, § 147 AO, § 14b UStG): an invoice must be kept for 8 years from
the end of its year, unchanged and retrievable. A PDF rendered again later is a different document — a
changed print format, logo or address would show up in it. This app therefore renders each invoice
exactly once and keeps that file.

## How it works

1. **Render once.** When a Sales Invoice is submitted (or someone clicks *Archive now*), the app renders
   the PDF with the standard print format, stores it as a private File on the invoice and records its
   SHA-256 in read-only fields (`archive_*`). Later calls return the same file. If that file is changed or
   deleted, the app refuses instead of rendering a new one.
2. **Upload after the commit.** A background job uploads the stored file with its SHA-256 checksum. In
   *Production* mode it sets an Object Lock (`COMPLIANCE`) until 31 December of the posting year plus the
   retention years, and reads the lock back. An existing object with the same checksum is left alone; one
   with a different checksum is a deviation and is never overwritten. See [Conditional writes](#conditional-writes).
3. **Daily check.** Every invoice that should be archived has an object with the same checksum (and lock).
   Missing objects are uploaded again from the stored file — never re-rendered. A missing file is reported
   for a person to decide. The result can be sent to a heartbeat URL (Healthchecks-compatible).
4. **Cancelling** never deletes: the object gets the tag `storniert=1`; the credit note is a new object.

Object keys: `<key prefix><company prefix>/<year>/<rechnung|gutschrift>/<invoice name>.pdf`, e.g.
`acme/2027/rechnung/ACC-SINV-2027-00001.pdf`.

## Modes

| Mode | What is archived | Lock |
|---|---|---|
| **Preview** | a configurable sample of submitted invoices, plus *Archive now* | none on the Invoice Bucket — use a preview bucket that may be emptied |
| **Production** | every submitted invoice with a posting date from *Archive From* | `COMPLIANCE`, or `GOVERNANCE` for *Test Lock (days)* on a test bucket |

Switch to Production only with a bucket created with Object Lock, and only when your invoice data is final:
compliance-locked objects cannot be deleted by anyone, including the account root, until the date passes.

## Document Bucket (Incoming Documents)

In addition to the Invoice Bucket (`bucket_invoices`), *Archive Settings* supports a separate **Document Bucket**
(`bucket_documents`) for incoming/purchase documents via `erpnext_archive.documents`:

- Enable **Lock Document Bucket** (`lock_documents`) only when the Document Bucket has S3 Object Lock enabled.
  Objects are then locked in `COMPLIANCE` mode until 31 December of `document_year + retention_years` (default
  8 years, overridable via *Document Retention (years)*), or `GOVERNANCE` for *Test Lock (days)* on test buckets.
- Leave **Lock Document Bucket** unchecked for preview/plain buckets without Object Lock.
- Outgoing invoices in **Preview** mode are never locked, regardless of **Lock Document Bucket**.

## Conditional writes

Every upload carries `If-None-Match: *`: the server stores the object only if its key is still free, in one
step with the upload. Repeated and simultaneous uploads of the same content end with one version, and each
caller gets that version. If the key holds different content, the upload is refused.

This needs a server that supports conditional writes on `PutObject`, as AWS S3 does. Others keep working:

- A server that **refuses** the condition (HTTP 400 or 501) gets the upload once more without it.
- A server that **ignores** the condition stores the object as usual; it gives no sign of this.

In both cases the app only looks at the key right before the upload, which is not one step with it. For a locked
bucket, prefer a server that supports conditional writes. No version is ever replaced or deleted either way.

## Extending a lock

`ArchiveStorage.extend_lock(key, lock, sha256=..., version_id=...)` moves the end of an existing lock to a later
date, for example when a document belongs to a later year after all. It applies to exactly one version, reads
the lock back, and **cannot be undone**. It refuses an earlier date, a weaker mode, another checksum and an
object without a lock. This app never calls it on its own.

```python
from erpnext_archive import documents, invoice

settings = invoice.get_settings()
lock = documents.lock_for(settings, 2027)
documents.get_storage(settings).extend_lock(key, lock, sha256=sha256, version_id=version_id)
```

It needs `s3:PutObjectRetention`, `s3:GetObjectRetention` and, with a `version_id`, `s3:GetObjectVersion`. Without
the right to extend, the server refuses and the existing lock stays as it is.

## For apps that send invoices

Do not call `frappe.attach_print` for a Sales Invoice yourself. Ask the hook instead — no import of this app
is needed:

```python
def invoice_attachment(name):
    for provider in frappe.get_hooks("invoice_pdf_provider"):
        pdf = frappe.get_attr(provider)("Sales Invoice", name)  # may raise: then do not send
        if pdf:
            return pdf  # {"fname": ..., "fcontent": ...}
    return frappe.attach_print("Sales Invoice", name, file_name=name)
```

`None` means the archive is not responsible (disabled, Preview without a file). An exception means it is
responsible but has no file: send nothing rather than a different PDF.

For multi-attachment senders (e.g. B2B invoices that may be standalone XRechnung XML + PDF), query
`invoice_attachments_provider` instead — it returns `[xml, pdf]` for XRechnung and `[pdf]` for
plain or hybrid ZUGFeRD invoices.

## Optional `eu_einvoice` integration (ZUGFeRD / XRechnung)

`erpnext_archive` has no hard dependency on `eu_einvoice`; sites without `eu_einvoice` (e.g. B2C)
behave unchanged. When `eu_einvoice` is installed and a Sales Invoice has an `einvoice_profile`:

- **ZUGFeRD / Factur-X** (`BASIC`, `EN 16931`, `EXTENDED`): embeds the e-invoice XML into the
  rendered PDF (converting to PDF/A-3 when Ghostscript is installed) before hashing and uploading.
  Fail-closed: if embedding fails or produces a PDF without embedded XML, archiving fails instead of
  locking a plain PDF.
- **XRechnung** (`XRECHNUNG`): generates the standalone XML once, stores it as a private `File`
  (`archive_xml_*`), uploads it alongside the PDF as `<key>.xml` (`application/xml`) with the same
  Object Lock, verifies it in the daily check, and tags both objects on cancel.

Custom apps can also register `archive_pdf_postprocessor` hooks `(doctype, name, pdf_bytes) -> bytes`
to transform rendered PDFs before hashing.

## Setup

1. `bench get-app https://github.com/clicktrend/erpnext_archive && bench --site <site> install-app erpnext_archive`
2. Credentials in `site_config.json` (never in a DocType):
   ```bash
   bench --site <site> set-config archive_s3_key <access key id>
   bench --site <site> set-config archive_s3_secret <secret>
   # optional
   bench --site <site> set-config archive_s3_endpoint https://<s3-compatible endpoint>
   bench --site <site> set-config archive_heartbeat_url https://hc-ping.com/<uuid>
   ```
3. *Archive Settings*: bucket, region, one prefix per company, mode, enable.

The IAM user needs `s3:PutObject`, `s3:GetObject`, `s3:PutObjectTagging`, `s3:ListBucket` and, for
Production, `s3:PutObjectRetention` and `s3:GetObjectRetention` on the bucket. It needs no delete right.

## Tests

```bash
# storage rules, no site needed (moto)
pip install boto3 "moto[s3]>=5" && python -m unittest discover -s tests -v
# tests/test_write_once.py also runs against a disposable S3 server with Object Lock, see its docstring
# Frappe integration tests
bench --site <site> run-tests --app erpnext_archive
```

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).
