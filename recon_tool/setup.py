import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

# New invoices pick up the party's open advances (unallocated Payment Entries) on save, so an
# advance paid earlier settles the next invoice and sets it to Paid / Partly Paid on submit.
ADVANCE_INVOICE_DOCTYPES = ("Purchase Invoice", "Sales Invoice")


def ensure_auto_allocate_advances():
	for doctype in ADVANCE_INVOICE_DOCTYPES:
		current = frappe.db.get_value(
			"Property Setter",
			{"doc_type": doctype, "field_name": "allocate_advances_automatically", "property": "default"},
			"value",
		)
		if current is None:
			make_property_setter(
				doctype, "allocate_advances_automatically", "default", "1", "Text", validate_fields_for_doctype=False
			)
