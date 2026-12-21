import json
import re

import frappe
import requests
from frappe import _
from frappe.utils import add_days, cint, flt, getdate


PAYMENT_DOCTYPES = (
	"Payment Entry",
	"Journal Entry",
	"Sales Invoice",
	"Purchase Invoice",
	"Expense Claim",
	"Loan",
)
PARTY_DOCTYPES = ("Customer", "Supplier", "Employee")
JOURNAL_PARTY_DOCTYPES = PARTY_DOCTYPES + ("Shareholder",)
AUTO_MATCH_LIMIT = 200
INTERNAL_TRANSFER_KEYWORDS = (
	"SELF",
	"TRANSFER",
	"IMPS TO OWN",
	"FUND TRANSFER",
	"SWEEP",
	"BANK TRANSFER",
	"TRANSFER BETWEEN ACCOUNTS",
)
CONTRA_KEYWORDS = ("CASH DEPOSIT", "CASH WITHDRAWAL", "ATM", "CASH")


def _as_json(value, default=None):
	if value in (None, ""):
		return default
	if isinstance(value, str):
		return json.loads(value)
	return value


def _check_perm(doctype, ptype="read"):
	if not frappe.has_permission(doctype, ptype=ptype):
		frappe.throw(_("Not permitted to {0} {1}").format(ptype, doctype), frappe.PermissionError)


def _bank_account_context(bank_account):
	_check_perm("Bank Account", "read")
	row = frappe.db.get_value(
		"Bank Account",
		bank_account,
		["name", "account", "company", "account_name"],
		as_dict=True,
	)
	if not row:
		frappe.throw(_("Bank Account {0} not found").format(bank_account))
	if not row.account:
		frappe.throw(_("Bank Account {0} is not linked to a GL Account").format(bank_account))
	return row


def _transaction_amount(transaction):
	return abs(flt(transaction.get("deposit")) - flt(transaction.get("withdrawal")))


def _transaction_direction(transaction):
	return "Receive" if flt(transaction.get("deposit")) > 0 else "Pay"


def _gl_balance(account, to_date=None, before_date=None):
	_check_perm("GL Entry", "read")
	values = {"account": account}
	where = ["account = %(account)s", "is_cancelled = 0"]
	if before_date:
		values["before_date"] = before_date
		where.append("posting_date < %(before_date)s")
	elif to_date:
		values["to_date"] = to_date
		where.append("posting_date <= %(to_date)s")
	row = frappe.db.sql(
		f"""
		SELECT COALESCE(SUM(debit - credit), 0) AS balance
		FROM `tabGL Entry`
		WHERE {' AND '.join(where)}
		""",
		values,
		as_dict=True,
	)[0]
	return flt(row.balance)


def _normalize(text):
	return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _tokens(text):
	return {token for token in _normalize(text).split() if len(token) >= 3}


def _extract_refs(text):
	patterns = (
		r"\b(?:UTR|NEFT|IMPS|RTGS|UPI|CHQ|CHEQUE|REF|RRN)[:\-/\s]*([A-Z0-9]{6,})\b",
		r"\b(?:INV|BILL|SI|PI)[:\-/\s]*([A-Z0-9\-/]{4,})\b",
		r"\b([A-Z]{2,}\d{4,}[A-Z0-9\-/]*)\b",
		r"\b(\d{8,})\b",
	)
	refs = set()
	for pattern in patterns:
		for match in re.findall(pattern, text or "", flags=re.I):
			refs.add(match.upper().strip())
	return refs


def _date_gap(a, b):
	if not a or not b:
		return 999
	return abs((getdate(a) - getdate(b)).days)


def _score_candidate(transaction, candidate):
	txn_amount = _transaction_amount(transaction)
	candidate_amount = abs(flt(candidate.get("amount")))
	amount_diff = abs(txn_amount - candidate_amount)
	date_gap = _date_gap(transaction.get("date"), candidate.get("posting_date"))
	txn_text = " ".join(
		filter(
			None,
			[
				transaction.get("description"),
				transaction.get("reference_number"),
				transaction.get("transaction_id"),
				transaction.get("bank_party_name"),
			],
		)
	)
	candidate_text = " ".join(
		filter(
			None,
			[
				candidate.get("name"),
				candidate.get("party"),
				candidate.get("party_name"),
				candidate.get("reference"),
				candidate.get("remarks"),
			],
		)
	)
	txn_refs = _extract_refs(txn_text)
	candidate_refs = _extract_refs(candidate_text)
	overlap = _tokens(txn_text).intersection(_tokens(candidate_text))

	score = 0
	reasons = []
	if amount_diff == 0:
		score += 40
		reasons.append(_("exact amount"))
	elif txn_amount and amount_diff <= max(5, txn_amount * 0.02):
		score += 24
		reasons.append(_("similar amount"))
	elif txn_amount and amount_diff <= max(25, txn_amount * 0.08):
		score += 12
		reasons.append(_("near amount"))

	if date_gap == 0:
		score += 22
		reasons.append(_("same date"))
	elif date_gap <= 3:
		score += 16
		reasons.append(_("within 3 days"))
	elif date_gap <= 10:
		score += 7
		reasons.append(_("near date"))

	if txn_refs and candidate_refs and txn_refs.intersection(candidate_refs):
		score += 24
		reasons.append(_("reference match"))

	if overlap:
		score += min(14, len(overlap) * 4)
		reasons.append(_("party/narration match"))

	if candidate.get("party") and _normalize(candidate.get("party")) in _normalize(txn_text):
		score += 12
		reasons.append(_("party detected"))

	if candidate.get("doctype") in ("Sales Invoice", "Purchase Invoice") and candidate.get("name"):
		if candidate.get("name").upper() in txn_text.upper():
			score += 20
			reasons.append(_("invoice number detected"))

	return min(100, cint(score)), ", ".join(dict.fromkeys(reasons)) or _("possible match"), flt(amount_diff)


def _candidate_key(row):
	return f"{row.get('doctype')}::{row.get('name')}"


def _append_candidate(results, seen, row):
	key = _candidate_key(row)
	if key not in seen:
		seen.add(key)
		results.append(row)


def _conditions_for_search(alias, fields, search):
	if not search:
		return "", {}
	parts = []
	params = {}
	for idx, field in enumerate(fields):
		key = f"search_{alias}_{idx}"
		parts.append(f"{field} LIKE %({key})s")
		params[key] = f"%{search}%"
	return f" AND ({' OR '.join(parts)})", params


def _get_transaction_doc(name):
	_check_perm("Bank Transaction", "read")
	doc = frappe.get_doc("Bank Transaction", name)
	if doc.docstatus != 1:
		frappe.throw(_("Only submitted Bank Transactions can be reconciled"))
	return doc


def _validate_company_account(account, company, label=None):
	_check_perm("Account", "read")
	row = frappe.db.get_value(
		"Account",
		account,
		["name", "company", "is_group", "account_type", "root_type"],
		as_dict=True,
	)
	if not row:
		frappe.throw(_("{0} {1} not found").format(label or _("Account"), account))
	if row.company != company:
		frappe.throw(_("{0} must belong to company {1}").format(label or _("Account"), company))
	if cint(row.is_group):
		frappe.throw(_("{0} must be a ledger account").format(label or _("Account")))
	return row


def _set_company_gstin_if_available(doc):
	if not doc.meta.has_field("company_gstin") or doc.company_gstin:
		return

	try:
		from india_compliance.gst_india.utils import get_gstin_list
	except ImportError:
		return

	default_gstin = frappe.db.get_value("Company", doc.company, "gstin")
	if default_gstin:
		doc.company_gstin = default_gstin
		return

	gstins = get_gstin_list(doc.company)
	if len(gstins) == 1:
		doc.company_gstin = gstins[0]


def _insert_and_submit_journal_entry(doc):
	_set_company_gstin_if_available(doc)
	doc.insert()
	doc.submit()


def _bank_transaction_duplicate_guard(bank_transaction, doctype, voucher_name=None):
	if not bank_transaction or not voucher_name:
		return
	exists = frappe.db.exists(
		"Bank Transaction Payments",
		{
			"parent": bank_transaction,
			"payment_document": doctype,
			"payment_entry": voucher_name,
		},
	)
	if exists:
		frappe.throw(_("{0} is already linked to this Bank Transaction").format(voucher_name))


def _text_for_detection(transaction):
	return " ".join(
		filter(
			None,
			[
				transaction.get("description"),
				transaction.get("reference_number"),
				transaction.get("transaction_id"),
				transaction.get("transaction_type"),
				transaction.get("bank_party_name"),
			],
		)
	).upper()


def _detect_actions(transaction):
	text = _text_for_detection(transaction)
	actions = []
	internal_hits = [word for word in INTERNAL_TRANSFER_KEYWORDS if word in text]
	contra_hits = [word for word in CONTRA_KEYWORDS if word in text]

	if internal_hits:
		score = 92 if any(word in text for word in ("SELF", "OWN", "BETWEEN ACCOUNTS")) else 82
		actions.append(
			{
				"action": "Internal Transfer",
				"score": score,
				"label": _("Suggested: Internal Transfer"),
				"reason": _("Narration contains {0}").format(", ".join(internal_hits[:3])),
			}
		)

	if contra_hits:
		score = 90 if any(word in text for word in ("CASH DEPOSIT", "CASH WITHDRAWAL", "ATM")) else 76
		actions.append(
			{
				"action": "Contra Entry",
				"score": score,
				"label": _("Suggested: Contra Entry"),
				"reason": _("Narration contains {0}").format(", ".join(contra_hits[:3])),
			}
		)

	if not actions:
		direction = _transaction_direction(transaction)
		actions.append(
			{
				"action": "Customer Receipt" if direction == "Receive" else "Supplier Payment",
				"score": 45,
				"label": _("Suggested: {0}").format(_("Customer Receipt") if direction == "Receive" else _("Supplier Payment")),
				"reason": _("Based on money direction"),
			}
		)

	actions.sort(key=lambda row: row["score"], reverse=True)
	return actions


# A bank line whose Payment Entry still has money not set against any invoice: the party's advance.
ADVANCE_PENDING_SQL = """
	SELECT 1
	FROM `tabBank Transaction Payments` btp
	INNER JOIN `tabPayment Entry` pe ON pe.name = btp.payment_entry
	WHERE btp.parent = bt.name
		AND btp.payment_document = 'Payment Entry'
		AND pe.docstatus = 1
		AND pe.unallocated_amount > 0
		AND pe.party_type IN ('Customer', 'Supplier')
"""


def _attach_pending_advances(transactions):
	"""Set advance_pending (and the party it belongs to) on each bank line reconciled with a
	Payment Entry that still has an unallocated amount."""
	for row in transactions:
		row.advance_pending = 0
		row.advance_payments = []
	names = [row.name for row in transactions]
	if not names:
		return
	advances = frappe.db.sql(
		"""
		SELECT btp.parent, pe.name, pe.party_type, pe.party, pe.party_name, pe.unallocated_amount
		FROM `tabBank Transaction Payments` btp
		INNER JOIN `tabPayment Entry` pe ON pe.name = btp.payment_entry
		WHERE btp.parent IN %(names)s
			AND btp.payment_document = 'Payment Entry'
			AND pe.docstatus = 1
			AND pe.unallocated_amount > 0
			AND pe.party_type IN ('Customer', 'Supplier')
		""",
		{"names": names},
		as_dict=True,
	)
	by_line = {}
	for adv in advances:
		by_line.setdefault(adv.parent, []).append(adv)
	for row in transactions:
		for adv in by_line.get(row.name, []):
			row.advance_pending = flt(row.advance_pending + flt(adv.unallocated_amount), 2)
			row.advance_payments.append(
				{
					"name": adv.name,
					"party_type": adv.party_type,
					"party": adv.party,
					"party_name": adv.party_name,
					"unallocated_amount": flt(adv.unallocated_amount),
				}
			)


@frappe.whitelist()
def get_transaction_state(bank_transaction):
	"""Fresh reconciliation state of one bank line, including any advance still pending on it."""
	transaction = _get_transaction_doc(bank_transaction)
	row = frappe._dict(
		name=transaction.name,
		allocated_amount=flt(transaction.allocated_amount),
		unallocated_amount=flt(transaction.unallocated_amount),
		is_matched=flt(transaction.unallocated_amount) <= 0,
	)
	_attach_pending_advances([row])
	return row


@frappe.whitelist()
def get_bank_transactions(
	bank_account,
	from_date,
	to_date,
	status="unmatched",
	date_sort="desc",
	search="",
	start=0,
	page_length=50,
):
	_check_perm("Bank Transaction", "read")
	_bank_account_context(bank_account)
	start = cint(start)
	page_length = min(cint(page_length) or 50, 200)
	values = {
		"bank_account": bank_account,
		"from_date": from_date,
		"to_date": to_date,
		"start": start,
		"page_length": page_length,
	}
	where = [
		"bt.docstatus = 1",
		"bt.bank_account = %(bank_account)s",
		"bt.date BETWEEN %(from_date)s AND %(to_date)s",
	]
	if status in ("unmatched", "matched"):
		where.append("bt.unallocated_amount > 0" if status == "unmatched" else "bt.unallocated_amount <= 0")
	elif status == "advance":
		where.append(f"EXISTS ({ADVANCE_PENDING_SQL})")
	if search:
		values["search"] = f"%{search}%"
		where.append(
			"""(
				bt.name LIKE %(search)s
				OR bt.description LIKE %(search)s
				OR bt.reference_number LIKE %(search)s
				OR bt.transaction_id LIKE %(search)s
				OR bt.bank_party_name LIKE %(search)s
				OR CAST(bt.deposit AS CHAR) LIKE %(search)s
				OR CAST(bt.withdrawal AS CHAR) LIKE %(search)s
			)"""
		)

	where_sql = " AND ".join(where)
	sort_direction = "ASC" if date_sort == "asc" else "DESC"
	total = frappe.db.sql(f"SELECT COUNT(*) FROM `tabBank Transaction` bt WHERE {where_sql}", values)[0][0]
	transactions = frappe.db.sql(
		f"""
		SELECT
			bt.name,
			bt.date,
			bt.description,
			bt.deposit,
			bt.withdrawal,
			bt.reference_number,
			bt.transaction_id,
			bt.transaction_type,
			bt.bank_party_name,
			bt.bank_account,
			ba.account AS bank_gl_account,
			bt.allocated_amount,
			bt.unallocated_amount,
			bt.status
		FROM `tabBank Transaction` bt
		INNER JOIN `tabBank Account` ba ON ba.name = bt.bank_account
		WHERE {where_sql}
		ORDER BY bt.date {sort_direction}, bt.creation {sort_direction}
		LIMIT %(page_length)s OFFSET %(start)s
		""",
		values,
		as_dict=True,
	)
	for row in transactions:
		row.amount = _transaction_amount(row)
		row.direction = _transaction_direction(row)
		row.is_matched = flt(row.unallocated_amount) <= 0
		row.detected_actions = _detect_actions(row)
	_attach_pending_advances(transactions)

	summary = frappe.db.sql(
		"""
		SELECT
			COALESCE(SUM(deposit - withdrawal), 0) AS bank_balance,
			COALESCE(SUM(allocated_amount), 0) AS allocated_total,
			COALESCE(SUM(unallocated_amount), 0) AS unallocated_total,
			SUM(CASE WHEN unallocated_amount > 0 THEN 1 ELSE 0 END) AS unmatched_count
		FROM `tabBank Transaction`
		WHERE docstatus = 1
			AND bank_account = %(bank_account)s
			AND date BETWEEN %(from_date)s AND %(to_date)s
		""",
		values,
		as_dict=True,
	)[0]

	advance_summary = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS line_count, COALESCE(SUM(adv.amount), 0) AS amount
		FROM (
			SELECT bt.name, SUM(pe.unallocated_amount) AS amount
			FROM `tabBank Transaction` bt
			INNER JOIN `tabBank Transaction Payments` btp
				ON btp.parent = bt.name AND btp.payment_document = 'Payment Entry'
			INNER JOIN `tabPayment Entry` pe ON pe.name = btp.payment_entry
			WHERE bt.docstatus = 1
				AND bt.bank_account = %(bank_account)s
				AND bt.date BETWEEN %(from_date)s AND %(to_date)s
				AND pe.docstatus = 1
				AND pe.unallocated_amount > 0
				AND pe.party_type IN ('Customer', 'Supplier')
			GROUP BY bt.name
		) adv
		""",
		values,
		as_dict=True,
	)[0]

	return {
		"transactions": transactions,
		"total": total,
		"advance_pending_lines": cint(advance_summary.line_count),
		"advance_pending_total": flt(advance_summary.amount),
		"bank_balance": flt(summary.bank_balance),
		"allocated_total": flt(summary.allocated_total),
		"unallocated_total": flt(summary.unallocated_total),
		"unmatched_count": cint(summary.unmatched_count),
	}


@frappe.whitelist()
def get_balance_summary(bank_account, from_date, to_date, statement_closing_balance=None):
	ctx = _bank_account_context(bank_account)
	opening_balance = _gl_balance(ctx.account, before_date=from_date)
	erp_closing_balance = _gl_balance(ctx.account, to_date=to_date)
	statement_closing_balance = flt(statement_closing_balance) if statement_closing_balance not in (None, "") else None
	difference = statement_closing_balance - erp_closing_balance if statement_closing_balance is not None else None
	return {
		"bank_account": ctx.name,
		"gl_account": ctx.account,
		"account_opening_balance": opening_balance,
		"erp_closing_balance": erp_closing_balance,
		"statement_closing_balance": statement_closing_balance,
		"difference": difference,
	}


def _bank_transaction_exists(bank_account, transaction_id=None, reference_number=None, date=None, deposit=0, withdrawal=0):
	filters = {"bank_account": bank_account}
	if transaction_id:
		filters["transaction_id"] = transaction_id
		existing = frappe.db.exists("Bank Transaction", filters)
		if existing:
			return existing
	if reference_number:
		filters.pop("transaction_id", None)
		filters.update(
			{
				"reference_number": reference_number,
				"date": date,
				"deposit": flt(deposit),
				"withdrawal": flt(withdrawal),
			}
		)
		return frappe.db.exists("Bank Transaction", filters)
	return None


def _create_bank_transaction(bank_account, row):
	_check_perm("Bank Transaction", "create")
	date = row.get("date") or row.get("transaction_date") or row.get("value_date")
	deposit = flt(row.get("deposit") or row.get("credit") or 0)
	withdrawal = flt(row.get("withdrawal") or row.get("debit") or 0)
	transaction_id = row.get("transaction_id") or row.get("id") or row.get("utr")
	reference_number = row.get("reference_number") or row.get("reference") or row.get("utr")
	if not date:
		frappe.throw(_("SBI transaction row is missing transaction date"))
	if deposit <= 0 and withdrawal <= 0:
		frappe.throw(_("SBI transaction row must have deposit or withdrawal amount"))
	existing = _bank_transaction_exists(bank_account, transaction_id, reference_number, date, deposit, withdrawal)
	if existing:
		return {"name": existing, "created": False}

	doc = frappe.new_doc("Bank Transaction")
	doc.bank_account = bank_account
	doc.date = date
	doc.deposit = deposit
	doc.withdrawal = withdrawal
	doc.description = row.get("description") or row.get("narration") or row.get("remarks")
	doc.reference_number = reference_number
	doc.transaction_id = transaction_id
	doc.transaction_type = row.get("transaction_type") or row.get("type")
	doc.bank_party_name = row.get("bank_party_name") or row.get("party_name")
	doc.insert()
	doc.submit()
	return {"name": doc.name, "created": True}


def _read_path(data, path, default=None):
	if not path:
		return data
	value = data
	for part in str(path).split("."):
		if isinstance(value, dict):
			value = value.get(part)
		elif isinstance(value, list) and part.isdigit():
			value = value[cint(part)] if cint(part) < len(value) else None
		else:
			return default
		if value is None:
			return default
	return value


def _map_sbi_transaction(row, field_map):
	if not field_map:
		return row
	return {target: _read_path(row, source) for target, source in field_map.items()}


def _fetch_sbi_transactions(bank_account, from_date, to_date):
	"""Fetch live SBI transactions using site_config.json mapping.

	Expected site_config key: sbi_bank_api with endpoint, optional method,
	headers, token, account_number_by_bank_account, transactions_path,
	closing_balance_path and field_map.
	"""
	# SBI sync integration disabled.
	frappe.throw(_("SBI bank sync has been disabled."))
	return {"transactions": [], "closing_balance": None}


@frappe.whitelist()
def sync_sbi_bank_transactions(bank_account, from_date, to_date):
	# SBI sync endpoint disabled
	frappe.throw(_("SBI bank sync endpoint has been disabled."))


@frappe.whitelist()
def detect_transaction_type(bank_transaction=None, transaction=None):
	if bank_transaction:
		doc = _get_transaction_doc(bank_transaction)
		transaction = doc.as_dict()
	else:
		transaction = _as_json(transaction, {}) or {}
	if not transaction:
		frappe.throw(_("Provide a Bank Transaction or transaction payload"))
	actions = _detect_actions(transaction)
	return {
		"bank_transaction": transaction.get("name"),
		"actions": actions,
		"primary_action": actions[0] if actions else None,
	}


@frappe.whitelist()
def fetch_parties(doctype=None, txt="", searchfield="name", start=0, page_len=20, filters=None):
	filters = _as_json(filters, {}) or {}
	party_type = filters.get("party_type") or doctype
	if party_type not in JOURNAL_PARTY_DOCTYPES or not frappe.db.exists("DocType", party_type):
		return []
	_check_perm(party_type, "read")
	meta = frappe.get_meta(party_type)
	search_fields = ["name"]
	for field in ("customer_name", "supplier_name", "employee_name"):
		if meta.has_field(field):
			search_fields.append(field)
	enabled_condition = ""
	if meta.has_field("disabled"):
		enabled_condition = "AND IFNULL(disabled, 0) = 0"
	elif party_type == "Employee" and meta.has_field("status"):
		enabled_condition = "AND status = 'Active'"
	label_field = next((field for field in ("customer_name", "supplier_name", "employee_name") if meta.has_field(field)), "name")
	values = {"txt": f"%{txt}%", "start": cint(start), "page_len": cint(page_len) or 20}
	conditions = " OR ".join(f"`{field}` LIKE %(txt)s" for field in search_fields)
	return frappe.db.sql(
		f"""
		SELECT name, `{label_field}`
		FROM `tab{party_type}`
		WHERE ({conditions})
			{enabled_condition}
		ORDER BY modified DESC
		LIMIT %(page_len)s OFFSET %(start)s
		""",
		values,
	)


@frappe.whitelist()
def fetch_open_invoices(party_type=None, party=None, company=None, search="", start=0, page_length=20):
	page_length = min(cint(page_length) or 20, 100)
	results = []
	if party_type in (None, "", "Customer"):
		results.extend(
			_get_invoice_candidates(
				"Sales Invoice",
				party_field="customer",
				party=party if party_type == "Customer" else None,
				company=company,
				search=search,
				start=start,
				page_length=page_length,
			)
		)
	if party_type in (None, "", "Supplier"):
		results.extend(
			_get_invoice_candidates(
				"Purchase Invoice",
				party_field="supplier",
				party=party if party_type == "Supplier" else None,
				company=company,
				search=search,
				start=start,
				page_length=page_length,
			)
		)
	return {"invoices": results[:page_length]}


def _get_invoice_candidates(doctype, party_field, party=None, company=None, search="", start=0, page_length=20):
	_check_perm(doctype, "read")
	values = {"start": cint(start), "page_length": cint(page_length)}
	where = ["docstatus = 1", "outstanding_amount > 0"]
	if party:
		values["party"] = party
		where.append(f"{party_field} = %(party)s")
	if company:
		values["company"] = company
		where.append("company = %(company)s")
	if search:
		values["search"] = f"%{search}%"
		where.append(f"(name LIKE %(search)s OR {party_field} LIKE %(search)s OR remarks LIKE %(search)s)")
	party_label = "customer_name" if doctype == "Sales Invoice" else "supplier_name"
	return frappe.db.sql(
		f"""
		SELECT
			'{doctype}' AS doctype,
			name,
			posting_date,
			{party_field} AS party,
			{party_label} AS party_name,
			outstanding_amount AS amount,
			grand_total,
			remarks,
			NULL AS reference
		FROM `tab{doctype}`
		WHERE {' AND '.join(where)}
		ORDER BY posting_date DESC, outstanding_amount DESC
		LIMIT %(page_length)s OFFSET %(start)s
		""",
		values,
		as_dict=True,
	)


# ---------------------------------------------------------------------------
# Party detection from narration + FIFO invoice settlement
# ---------------------------------------------------------------------------

# Bank boilerplate that never identifies a party.
NARRATION_NOISE_TOKENS = {
	"by", "to", "from", "for", "transfer", "trf", "tfr", "neft", "imps", "rtgs", "upi", "inb", "ib",
	"utr", "no", "ref", "rrn", "chq", "cheque", "clg", "clearing", "ach", "nach", "ecs", "mb", "mob",
	"net", "banking", "payment", "pymt", "pmt", "paid", "received", "credit", "debit", "cr", "dr",
	"withdrawal", "deposit", "txn", "trn", "fund", "funds", "own", "self", "xx", "na",
}
# Legal-form words and honorifics that carry no identity on their own.
PARTY_STOPWORDS = {
	"m", "s", "ms", "mr", "mrs", "smt", "the", "and", "n", "of", "pvt", "private", "ltd", "limited", "llp",
	"co", "company", "corp", "corporation", "inc", "india", "opc", "sri", "shri", "shre", "sre",
}
# Common business words: they count, but far less than a distinctive name token,
# and they can never identify a party on their own.
PARTY_GENERIC_TOKENS = {
	"traders", "trader", "trading", "enterprises", "enterprise", "industries", "industry", "steel",
	"steels", "engineers", "engineering", "works", "agency", "agencies", "sons", "brothers", "bros",
	"solutions", "services", "service", "international", "global", "group", "store", "stores",
	"mart", "center", "centre", "associates", "infra", "infrastructure", "tech", "technologies",
	"systems", "products", "suppliers", "supplier", "distributors", "exports", "imports", "impex",
	"udyog", "ispat", "metals", "metal", "casting", "castings", "paints", "hardware", "electricals",
	"tubes", "tube", "pipes", "scaffolding", "fabricators", "fabrication", "constructions", "construction",
	"builders", "developers", "realty", "ventures", "motors", "auto", "automobiles", "textiles", "foods",
	"chemicals", "plastics", "polymers", "logistics", "transport", "carriers", "packaging", "papers",
	"electronics", "machines", "machinery", "tools", "equipments", "equipment", "power", "energy",
}
PARTY_MATCH_MIN_SCORE = 55
PARTY_AUTO_SELECT_SCORE = 80
INVOICE_SETTINGS = {
	"Customer": {"doctype": "Sales Invoice", "party_field": "customer", "label_field": "customer_name", "account_field": "debit_to", "direction": "Receive"},
	"Supplier": {"doctype": "Purchase Invoice", "party_field": "supplier", "label_field": "supplier_name", "account_field": "credit_to", "direction": "Pay"},
}
# Indian-name spelling variants seen in bank narrations (MAHALAXMI/Mahalakshmi, SHAKTHI/Shakti).
_SPELLING_VARIANTS = (("x", "ksh"), ("th", "t"), ("dh", "d"), ("bh", "b"), ("ph", "f"), ("w", "v"), ("aa", "a"), ("ee", "i"), ("oo", "u"))


def _canonical_token(token):
	for old, new in _SPELLING_VARIANTS:
		token = token.replace(old, new)
	return token


# Word lists are compared against normalised tokens, so normalise them the same way.
PARTY_STOPWORDS = frozenset(_canonical_token(t) for t in PARTY_STOPWORDS)
PARTY_GENERIC_TOKENS = frozenset(_canonical_token(t) for t in PARTY_GENERIC_TOKENS)
_NARRATION_NOISE = frozenset(_canonical_token(t) for t in NARRATION_NOISE_TOKENS)


def _name_tokens(text):
	text = (text or "").lower().replace("&", " and ")
	return [_canonical_token(token) for token in re.sub(r"[^a-z0-9]+", " ", text).split() if token]


def _is_reference_token(token):
	"""UTRs, IFSC codes and masked account numbers, but not names like 'A1' or '3M'."""
	digits = sum(ch.isdigit() for ch in token)
	return digits >= 4 or (digits and len(token) >= 8)


def _party_tokens(text):
	return [t for t in _name_tokens(text) if t not in PARTY_STOPWORDS]


def _narration_tokens(transaction):
	text = " ".join(filter(None, [transaction.get("description"), transaction.get("bank_party_name")]))
	return [
		token
		for token in _name_tokens(text)
		if token not in _NARRATION_NOISE and token not in PARTY_STOPWORDS and not _is_reference_token(token)
	]


def _party_name_score(name_text, narration_tokens):
	"""Score how strongly a party name appears in a (often truncated) bank narration.

	Matching is always on whole narration words; only the last narration word may be a
	truncated prefix of the party name (banks cut the name off at the end).
	"""
	tokens = _party_tokens(name_text)
	if not tokens or not narration_tokens:
		return 0, ""

	compact = "".join(tokens)
	last = len(narration_tokens) - 1
	# 1. The name as a run of whole narration words ("MAHALAXMI TRADERS", "HARSHAHIR"),
	#    or a run cut off at the end of the narration ("BOTHRA ENTERPRIS").
	for i in range(len(narration_tokens)):
		run = ""
		for j in range(i, len(narration_tokens)):
			run += narration_tokens[j]
			if run == compact and len(compact) >= 3:
				return 100, _("full name in narration")
			if not compact.startswith(run):
				break
			if j == last and len(run) >= max(6, len(compact) * 0.6):
				return 90, _("name in narration (cut off)")

	# 2. Word-by-word coverage, generic business words weigh less.
	narration_set = set(narration_tokens)
	tail = narration_tokens[last]
	min_fragment = 5 if len(tokens) == 1 else 4
	distinctive = [t for t in tokens if t not in PARTY_GENERIC_TOKENS]
	total = matched = 0.0
	hits = set()
	for token in tokens:
		weight = len(token) * (0.35 if token in PARTY_GENERIC_TOKENS else 1.0)
		total += weight
		if token in narration_set:
			matched += weight
			hits.add(token)
		elif len(tail) >= min_fragment and token.startswith(tail):
			matched += weight * 0.8  # truncated last word ("MAHALAKSH")
			hits.add(token)

	# One shared word must not be enough: a multi-word name needs its first distinctive
	# word or two distinctive words; an all-generic name ("Steel Traders") needs every word.
	distinctive_hits = [t for t in distinctive if t in hits]
	if distinctive:
		if len(distinctive) == 1 and not distinctive_hits:
			return 0, ""
		if len(distinctive) >= 2 and distinctive[0] not in hits and len(distinctive_hits) < 2:
			return 0, ""
	elif len(hits) < len(tokens):
		return 0, ""

	coverage = matched / total if total else 0
	score = cint(coverage * 92)
	if coverage >= 0.999:
		reason = _("name in narration")
	elif coverage >= 0.6:
		reason = _("most of name in narration")
	else:
		reason = _("part of name in narration")
	return score, reason


def _best_name_score(party, party_name, narration_tokens):
	best = (0, "")
	for text in {party_name, party}:
		if text:
			best = max(best, _party_name_score(text, narration_tokens), key=lambda r: r[0])
	return best


def _detect_parties(transaction, company, party_type):
	"""Rank parties (with open invoices) whose name appears in the narration."""
	settings = INVOICE_SETTINGS[party_type]
	_check_perm(settings["doctype"], "read")
	narration_tokens = _narration_tokens(transaction)

	rows = frappe.db.sql(
		f"""
		SELECT
			inv.{settings['party_field']} AS party,
			MAX(inv.{settings['label_field']}) AS party_name,
			COUNT(*) AS open_count,
			SUM(inv.outstanding_amount) AS open_amount
		FROM `tab{settings['doctype']}` inv
		WHERE inv.docstatus = 1
			AND inv.company = %(company)s
			AND inv.outstanding_amount > 0
			AND IFNULL(inv.is_return, 0) = 0
		GROUP BY inv.{settings['party_field']}
		""",
		{"company": company},
		as_dict=True,
	)

	# ERPNext may have set a party on the bank line (its fuzzy auto-match can be wrong),
	# so it is scored against the narration like everyone else and only gets a small bonus.
	linked_party = transaction.get("party") if transaction.get("party_type") == party_type else None
	if linked_party and not any(row.party == linked_party for row in rows):
		rows.append(
			frappe._dict(
				party=linked_party,
				party_name=frappe.db.get_value(party_type, linked_party, settings["label_field"]) or linked_party,
				open_count=0,
				open_amount=0,
			)
		)

	matches = []
	for row in rows:
		score, reason = _best_name_score(row.party, row.party_name, narration_tokens)
		is_linked = bool(linked_party and row.party == linked_party)
		if is_linked:
			if score:
				score, reason = min(100, score + 10), _("{0}, set on bank transaction").format(reason)
			else:
				score, reason = 50, _("set on bank transaction, name not in narration")
		elif score < PARTY_MATCH_MIN_SCORE:
			continue
		matches.append(
			{
				"party_type": party_type,
				"party": row.party,
				"party_name": (row.party_name or row.party or "").strip(),
				"score": score,
				"reason": reason,
				"is_linked": is_linked,
				"open_count": cint(row.open_count),
				"open_amount": flt(row.open_amount),
			}
		)

	matches.sort(key=lambda m: (m["score"], m["is_linked"], len(m["party_name"])), reverse=True)
	return matches


def _pick_party(matches):
	"""Auto-select only a confident, unambiguous match; otherwise let the user choose."""
	if not matches or matches[0]["score"] < PARTY_AUTO_SELECT_SCORE:
		return None
	top = matches[0]
	top_tokens = set(_party_tokens(top["party_name"])) | set(_party_tokens(top["party"]))
	for other in matches[1:]:
		if other["score"] < top["score"] - 5:
			break
		# "Harsh Ahir" beats "Harsh" on "HARSH AHIR"; two unrelated names at the same score do not.
		if not set(_party_tokens(other["party_name"])) <= top_tokens:
			return None
	return top["party"]


def _open_invoices_fifo(party_type, party, company, currency=None):
	settings = INVOICE_SETTINGS[party_type]
	_check_perm(settings["doctype"], "read")
	values = {"party": party, "company": company}
	currency_sql = ""
	if currency:
		values["currency"] = currency
		currency_sql = "AND inv.party_account_currency = %(currency)s"
	return frappe.db.sql(
		f"""
		SELECT
			'{settings['doctype']}' AS doctype,
			inv.name,
			inv.posting_date,
			inv.due_date,
			inv.grand_total,
			inv.rounded_total,
			inv.outstanding_amount,
			inv.status,
			inv.{settings['account_field']} AS party_account,
			inv.party_account_currency AS currency,
			inv.remarks
		FROM `tab{settings['doctype']}` inv
		WHERE inv.docstatus = 1
			AND inv.company = %(company)s
			AND inv.{settings['party_field']} = %(party)s
			AND inv.outstanding_amount > 0
			AND IFNULL(inv.is_return, 0) = 0
			{currency_sql}
		ORDER BY inv.posting_date ASC, inv.due_date ASC, inv.creation ASC
		""",
		values,
		as_dict=True,
	)


def _allocate_fifo(invoices, amount):
	remaining = flt(amount, 2)
	for row in invoices:
		allocation = flt(min(flt(row.outstanding_amount), max(remaining, 0)), 2)
		row.fifo_allocation = allocation
		remaining = flt(remaining - allocation, 2)
		if allocation <= 0:
			row.status_after = row.status
		elif flt(row.outstanding_amount - allocation, 2) <= 0:
			row.status_after = "Paid"
		elif row.due_date and getdate(row.due_date) < getdate():
			row.status_after = "Overdue"  # ERPNext's status for a part-paid, past-due invoice
		else:
			row.status_after = "Partly Paid"
	return max(remaining, 0)


@frappe.whitelist()
def get_invoice_matches(bank_transaction, party_type=None, party=None):
	"""Detect the customer/supplier named in the narration and list their open
	invoices oldest-first with a FIFO allocation of the bank amount."""
	transaction = _get_transaction_doc(bank_transaction)
	ctx = _bank_account_context(transaction.bank_account)
	direction = _transaction_direction(transaction)
	default_party_type = "Customer" if direction == "Receive" else "Supplier"
	party_type = party_type if party_type in INVOICE_SETTINGS else default_party_type
	amount = flt(transaction.unallocated_amount)

	detected = _detect_parties(transaction.as_dict(), ctx.company, party_type)
	auto_selected = False
	if not party:
		party = _pick_party(detected)
		auto_selected = bool(party)

	invoices = []
	excluded_currency = 0
	remaining = amount
	if party:
		_check_perm(party_type, "read")
		if not frappe.db.exists(party_type, party):
			frappe.throw(_("{0} {1} not found").format(_(party_type), party))
		bank_currency = frappe.get_cached_value("Account", ctx.account, "account_currency")
		all_invoices = _open_invoices_fifo(party_type, party, ctx.company)
		invoices = [row for row in all_invoices if not bank_currency or row.currency == bank_currency]
		excluded_currency = len(all_invoices) - len(invoices)
		remaining = _allocate_fifo(invoices, amount)
		for row in invoices:
			row.posting_date = str(row.posting_date or "")
			row.due_date = str(row.due_date or "")

	settings = INVOICE_SETTINGS[party_type]
	advances = []
	existing = None
	if party and settings["direction"] == direction:
		advances = _party_advance_payments(ctx, party_type, party, direction)
		existing = _unlinked_payment_for_transaction(transaction, advances)
		if existing:
			# Invoices are paid from the entry already booked, so only its unallocated part can be used.
			for row in invoices:
				row.fifo_allocation = 0
			remaining = _allocate_fifo(invoices, flt(existing.unallocated_amount))
			remaining = flt(amount - flt(existing.unallocated_amount) + remaining, 2)
	return {
		"bank_transaction": transaction.name,
		"direction": direction,
		"amount": amount,
		"existing_payment": existing,
		"party_advances": [row for row in advances if not existing or row.name != existing.name],
		"party_type": party_type,
		"party": party,
		"party_name": (frappe.db.get_value(party_type, party, settings["label_field"]) or party) if party else None,
		"default_party_type": default_party_type,
		"invoice_doctype": settings["doctype"],
		"detected_parties": detected[:6],
		"auto_selected": auto_selected,
		"invoices": invoices,
		"fifo_allocated": flt(amount - remaining, 2),
		"fifo_remaining": flt(remaining, 2),
		"excluded_currency_count": excluded_currency,
		"is_reverse_direction": settings["direction"] != direction,
	}


def _invoice_reference_rows(doctype, name, allocated):
	"""Payment Entry reference rows for one invoice.

	When the invoice's Payment Terms Template allocates by payment term, ERPNext requires one
	row per term, so the amount is spread over the terms oldest-first (FIFO within the invoice).
	"""
	reference = {"reference_doctype": doctype, "reference_name": name}
	template = frappe.db.get_value(doctype, name, "payment_terms_template")
	if not template or not cint(
		frappe.db.get_value("Payment Terms Template", template, "allocate_payment_based_on_payment_terms")
	):
		return [dict(reference, allocated_amount=allocated)]

	terms = frappe.get_all(
		"Payment Schedule",
		filters={"parenttype": doctype, "parent": name, "outstanding": (">", 0)},
		fields=["payment_term", "outstanding"],
		order_by="due_date asc, idx asc",
	)
	result = []
	remaining = flt(allocated, 2)
	for term in terms:
		if remaining <= 0:
			break
		amount = flt(min(flt(term.outstanding), remaining), 2)
		result.append(dict(reference, payment_term=term.payment_term, allocated_amount=amount))
		remaining = flt(remaining - amount, 2)
	if remaining > 0:
		frappe.throw(_("Payment terms of {0} have less outstanding than the amount allocated to it").format(name))
	return result


def _parse_allocations(allocations):
	"""[(invoice name, allocated amount)] from the client, skipping blank rows."""
	rows = []
	seen = set()
	for row in _as_json(allocations, []) or []:
		name = row.get("name") or row.get("reference_name")
		allocated = flt(row.get("allocated_amount"), 2)
		if not name or allocated <= 0:
			continue
		if name in seen:
			frappe.throw(_("Invoice {0} is selected twice").format(name))
		seen.add(name)
		rows.append((name, allocated))
	return rows


def _validate_invoice_rows(settings, ctx, party, rows):
	"""Check each invoice can be settled from this bank account; return their common party account."""
	bank_currency = frappe.get_cached_value("Account", ctx.account, "account_currency")
	party_account = None
	for name, allocated in rows:
		inv = frappe.db.get_value(
			settings["doctype"],
			name,
			[
				"name", "docstatus", "company", settings["party_field"], "outstanding_amount",
				settings["account_field"], "party_account_currency", "is_return",
			],
			as_dict=True,
		)
		if not inv or inv.docstatus != 1:
			frappe.throw(_("{0} {1} is not a submitted invoice").format(_(settings["doctype"]), name))
		if inv.company != ctx.company:
			frappe.throw(_("{0} belongs to a different company").format(name))
		if inv.get(settings["party_field"]) != party:
			frappe.throw(_("{0} does not belong to {1}").format(name, party))
		if cint(inv.is_return):
			frappe.throw(_("{0} is a return invoice and cannot be settled here").format(name))
		if bank_currency and inv.party_account_currency != bank_currency:
			frappe.throw(_("{0} is in {1}; the bank account is in {2}").format(name, inv.party_account_currency, bank_currency))
		if allocated > flt(inv.outstanding_amount, 2):
			frappe.throw(
				_("Allocated amount for {0} is more than its outstanding {1}").format(
					name, frappe.format(inv.outstanding_amount, {"fieldtype": "Currency"})
				)
			)
		account = inv.get(settings["account_field"])
		if settings["doctype"] == "Sales Invoice":
			from erpnext.accounts.doctype.invoice_discounting.invoice_discounting import (
				get_party_account_based_on_invoice_discounting,
			)

			account = get_party_account_based_on_invoice_discounting(name) or account
		if party_account and account != party_account:
			frappe.throw(
				_("Selected invoices use different party accounts ({0}, {1}); settle them separately").format(
					party_account, account
				)
			)
		party_account = account
	return party_account


def _party_advance_payments(ctx, party_type, party, direction):
	"""Submitted Payment Entries of the party through this bank account that still carry an
	unallocated (advance) amount, oldest first, with the bank line each is reconciled with."""
	if not party or not frappe.has_permission("Payment Entry", "read"):
		return []
	rows = frappe.db.sql(
		"""
		SELECT
			pe.name,
			pe.posting_date,
			pe.payment_type,
			IF(pe.payment_type = 'Pay', pe.paid_amount, pe.received_amount) AS bank_amount,
			pe.unallocated_amount,
			pe.reference_no,
			pe.clearance_date,
			IF(pe.payment_type = 'Pay', pe.paid_to, pe.paid_from) AS party_account,
			(
				SELECT btp.parent
				FROM `tabBank Transaction Payments` btp
				INNER JOIN `tabBank Transaction` bt ON bt.name = btp.parent AND bt.docstatus = 1
				WHERE btp.payment_document = 'Payment Entry' AND btp.payment_entry = pe.name
				LIMIT 1
			) AS bank_transaction
		FROM `tabPayment Entry` pe
		WHERE pe.docstatus = 1
			AND pe.company = %(company)s
			AND pe.party_type = %(party_type)s
			AND pe.party = %(party)s
			AND pe.payment_type = %(direction)s
			AND IF(pe.payment_type = 'Pay', pe.paid_from, pe.paid_to) = %(gl_account)s
			AND pe.unallocated_amount > 0
		ORDER BY pe.posting_date ASC, pe.creation ASC
		""",
		{
			"company": ctx.company,
			"party_type": party_type,
			"party": party,
			"direction": direction,
			"gl_account": ctx.account,
		},
		as_dict=True,
	)
	for row in rows:
		row.posting_date = str(row.posting_date or "")
		row.clearance_date = str(row.clearance_date or "") or None
	return rows


def _unlinked_payment_for_transaction(transaction, advances):
	"""The party's Payment Entry that was booked for this bank line but never reconciled with it:
	same bank amount, not cleared, not on any bank line. Closest posting date wins."""
	bank_amount = flt(_transaction_amount(transaction), 2)
	candidates = [
		row
		for row in advances
		if not row.bank_transaction and not row.clearance_date and flt(row.bank_amount, 2) == bank_amount
	]
	if not candidates:
		return None
	candidates.sort(key=lambda row: _date_gap(row.posting_date, transaction.date))
	return candidates[0]


def _allocate_payment_entry_to_invoices(payment_entry, party_type, party, party_account, invoice_doctype, rows):
	"""Settle invoices from an existing Payment Entry's unallocated amount, the same way
	ERPNext's Payment Reconciliation tool does (the entry gets reference rows, invoices get Paid / Partly Paid)."""
	from erpnext.accounts.utils import reconcile_against_document

	if not rows:
		return payment_entry
	pe = frappe.get_doc("Payment Entry", payment_entry)
	company_currency = frappe.get_cached_value("Company", pe.company, "default_currency")
	pe_party_account = pe.paid_to if pe.payment_type == "Pay" else pe.paid_from
	if pe_party_account != party_account and not cint(pe.get("book_advance_payments_in_separate_party_account")):
		frappe.throw(
			_("{0} is booked to {1} but the invoices use {2}; use ERPNext Payment Reconciliation for this one").format(
				pe.name, pe_party_account, party_account
			)
		)
	if frappe.get_cached_value("Account", party_account, "account_currency") not in (None, company_currency):
		frappe.throw(
			_("{0} is in a foreign currency; use ERPNext Payment Reconciliation so exchange gain/loss is booked").format(
				pe.name
			)
		)

	total = flt(sum(allocated for _name, allocated in rows), 2)
	if total > flt(pe.unallocated_amount, 2):
		frappe.throw(
			_("{0} has only {1} unallocated; {2} was allocated").format(
				pe.name,
				frappe.format(pe.unallocated_amount, {"fieldtype": "Currency"}),
				frappe.format(total, {"fieldtype": "Currency"}),
			)
		)

	dr_or_cr = "credit_in_account_currency" if party_type == "Customer" else "debit_in_account_currency"
	entries = []
	for name, allocated in rows:
		invoice = frappe.db.get_value(
			invoice_doctype, name, ["grand_total", "rounded_total", "outstanding_amount"], as_dict=True
		)
		entries.append(
			frappe._dict(
				voucher_type="Payment Entry",
				voucher_no=pe.name,
				voucher_detail_no=None,
				against_voucher_type=invoice_doctype,
				against_voucher=name,
				account=party_account,
				exchange_rate=1,
				party_type=party_type,
				party=party,
				is_advance=None,
				dr_or_cr=dr_or_cr,
				unreconciled_amount=flt(pe.unallocated_amount),
				unadjusted_amount=flt(pe.unallocated_amount),
				allocated_amount=allocated,
				difference_amount=0,
				difference_account=None,
				cost_center=pe.cost_center,
				grand_total=invoice.rounded_total or invoice.grand_total,
				outstanding_amount=invoice.outstanding_amount,
			)
		)
	if entries:
		reconcile_against_document(entries)
	return pe.name


@frappe.whitelist()
def reconcile_with_invoices(bank_transaction, party_type, party, allocations, mode_of_payment=None, payment_entry=None):
	"""Settle the selected invoices (which sets them to Paid / Partly Paid) and reconcile the
	bank transaction. When the party already has an unreconciled Payment Entry for this bank
	amount, that entry is allocated and reconciled instead of booking a duplicate payment;
	otherwise one new Payment Entry is created. What is left over stays as the party's advance."""
	_check_perm("Bank Transaction", "write")
	if party_type not in INVOICE_SETTINGS:
		frappe.throw(_("Party Type must be Customer or Supplier"))
	settings = INVOICE_SETTINGS[party_type]
	_check_perm(settings["doctype"], "read")
	if not party or not frappe.db.exists(party_type, party):
		frappe.throw(_("Select a valid {0}").format(_(party_type)))

	transaction = _get_transaction_doc(bank_transaction)
	ctx = _bank_account_context(transaction.bank_account)
	direction = _transaction_direction(transaction)
	if direction != settings["direction"]:
		frappe.throw(
			_("This bank line is money {0}; {1} cannot be settled from it").format(
				_("in") if direction == "Receive" else _("out"), _(settings["doctype"])
			)
		)
	bank_amount = flt(transaction.unallocated_amount, 2)
	if bank_amount <= 0:
		frappe.throw(_("Bank Transaction {0} is already fully reconciled").format(transaction.name))

	rows = _parse_allocations(allocations)

	advances = _party_advance_payments(ctx, party_type, party, direction)
	existing = _unlinked_payment_for_transaction(transaction, advances)
	if payment_entry:
		existing = next((row for row in advances if row.name == payment_entry), None)
		if not existing or existing.bank_transaction or existing.clearance_date:
			frappe.throw(
				_("{0} is not an unreconciled payment of {1} through this bank account").format(payment_entry, party)
			)
	if existing:
		_check_perm("Payment Entry", "write")
	else:
		_check_perm("Payment Entry", "create")
		if not rows:
			frappe.throw(_("Allocate an amount to at least one invoice"))

	total_allocated = flt(sum(a for _n, a in rows), 2)
	if total_allocated > bank_amount:
		frappe.throw(
			_("Allocated total {0} is more than the unreconciled bank amount {1}").format(
				frappe.format(total_allocated, {"fieldtype": "Currency"}),
				frappe.format(bank_amount, {"fieldtype": "Currency"}),
			)
		)

	party_account = _validate_invoice_rows(settings, ctx, party, rows)

	if existing:
		pe_name = _allocate_payment_entry_to_invoices(
			existing.name, party_type, party, party_account, settings["doctype"], rows
		)
		return _finish_invoice_reconciliation(transaction, settings, rows, pe_name, total_allocated, bank_amount, True)

	pe = frappe.new_doc("Payment Entry")
	pe.company = ctx.company
	pe.posting_date = transaction.date
	pe.payment_type = direction
	pe.party_type = party_type
	pe.party = party
	pe.bank_account = ctx.name
	pe.mode_of_payment = mode_of_payment or None
	pe.reference_no = (transaction.reference_number or transaction.transaction_id or transaction.name)[:140]
	pe.reference_date = transaction.date
	pe.paid_amount = bank_amount
	pe.received_amount = bank_amount
	if direction == "Receive":
		pe.paid_from = party_account
		pe.paid_to = ctx.account
	else:
		pe.paid_from = ctx.account
		pe.paid_to = party_account
	for name, allocated in rows:
		for reference in _invoice_reference_rows(settings["doctype"], name, allocated):
			pe.append("references", reference)
	pe.insert()
	pe.submit()
	return _finish_invoice_reconciliation(transaction, settings, rows, pe.name, total_allocated, bank_amount, False)


def _finish_invoice_reconciliation(transaction, settings, rows, payment_entry, total_allocated, bank_amount, used_existing):
	reconciliation = reconcile_transaction(transaction.name, [{"doctype": "Payment Entry", "name": payment_entry}])
	updated = frappe.get_all(
		settings["doctype"],
		filters={"name": ("in", [name for name, _a in rows])},
		fields=["name", "status", "outstanding_amount", "grand_total"],
	) if rows else []
	return {
		"status": "ok",
		"payment_entry": payment_entry,
		"used_existing_payment": used_existing,
		"allocated_to_invoices": total_allocated,
		"unallocated_advance": flt(frappe.db.get_value("Payment Entry", payment_entry, "unallocated_amount"), 2),
		"invoices": updated,
		"reconciliation": reconciliation,
	}


def _pending_advance_payment(transaction, payment_entry=None):
	"""The Payment Entry reconciled with this bank line that still has an unallocated amount."""
	linked = [row.payment_entry for row in transaction.get("payment_entries") if row.payment_document == "Payment Entry"]
	if payment_entry:
		if payment_entry not in linked:
			frappe.throw(_("{0} is not reconciled with bank line {1}").format(payment_entry, transaction.name))
		linked = [payment_entry]
	for name in linked:
		pe = frappe.db.get_value(
			"Payment Entry",
			name,
			["name", "docstatus", "payment_type", "party_type", "party", "party_name", "unallocated_amount", "posting_date"],
			as_dict=True,
		)
		if pe and pe.docstatus == 1 and pe.party_type in INVOICE_SETTINGS and flt(pe.unallocated_amount) > 0:
			return pe
	if payment_entry:
		frappe.throw(_("{0} has no unallocated amount left").format(payment_entry))
	return None


@frappe.whitelist()
def get_advance_matches(bank_transaction):
	"""For a reconciled bank line whose Payment Entry still holds an advance: the party's open
	invoices oldest-first, with that advance spread over them FIFO."""
	transaction = _get_transaction_doc(bank_transaction)
	ctx = _bank_account_context(transaction.bank_account)
	pe = _pending_advance_payment(transaction)
	if not pe:
		return {"bank_transaction": transaction.name, "payment_entry": None}
	_check_perm(pe.party_type, "read")
	settings = INVOICE_SETTINGS[pe.party_type]
	amount = flt(pe.unallocated_amount, 2)
	bank_currency = frappe.get_cached_value("Account", ctx.account, "account_currency")
	all_invoices = _open_invoices_fifo(pe.party_type, pe.party, ctx.company)
	invoices = [row for row in all_invoices if not bank_currency or row.currency == bank_currency]
	remaining = _allocate_fifo(invoices, amount)
	for row in invoices:
		row.posting_date = str(row.posting_date or "")
		row.due_date = str(row.due_date or "")
	return {
		"mode": "advance",
		"bank_transaction": transaction.name,
		"payment_entry": pe.name,
		"direction": pe.payment_type,
		"amount": amount,
		"party_type": pe.party_type,
		"party": pe.party,
		"party_name": pe.party_name or pe.party,
		"invoice_doctype": settings["doctype"],
		"invoices": invoices,
		"fifo_allocated": flt(amount - remaining, 2),
		"fifo_remaining": flt(remaining, 2),
		"excluded_currency_count": len(all_invoices) - len(invoices),
		"detected_parties": [],
		"is_reverse_direction": False,
	}


@frappe.whitelist()
def allocate_advance(bank_transaction, allocations, payment_entry=None):
	"""Settle invoices from the advance still unallocated on the Payment Entry this bank line is
	reconciled with. The bank line itself is unchanged; only the invoices' status moves."""
	_check_perm("Payment Entry", "write")
	transaction = _get_transaction_doc(bank_transaction)
	ctx = _bank_account_context(transaction.bank_account)
	pe = _pending_advance_payment(transaction, payment_entry)
	if not pe:
		frappe.throw(_("Bank line {0} has no advance left to allocate").format(transaction.name))
	settings = INVOICE_SETTINGS[pe.party_type]
	_check_perm(settings["doctype"], "read")
	rows = _parse_allocations(allocations)
	if not rows:
		frappe.throw(_("Allocate an amount to at least one invoice"))
	party_account = _validate_invoice_rows(settings, ctx, pe.party, rows)
	_allocate_payment_entry_to_invoices(pe.name, pe.party_type, pe.party, party_account, settings["doctype"], rows)
	updated = frappe.get_all(
		settings["doctype"],
		filters={"name": ("in", [name for name, _a in rows])},
		fields=["name", "status", "outstanding_amount", "grand_total"],
	)
	return {
		"status": "ok",
		"payment_entry": pe.name,
		"allocated_to_invoices": flt(sum(a for _n, a in rows), 2),
		"unallocated_advance": flt(frappe.db.get_value("Payment Entry", pe.name, "unallocated_amount"), 2),
		"invoices": updated,
	}


INVOICE_PARTY_FIELDS = {"Sales Invoice": ("customer", "customer_name"), "Purchase Invoice": ("supplier", "supplier_name")}


def _invoice_snapshot(doctype, name):
	fields = INVOICE_PARTY_FIELDS[doctype]
	row = frappe.db.get_value(
		doctype,
		name,
		["name", "posting_date", "due_date", "grand_total", "rounded_total", "outstanding_amount", "status", fields[0], fields[1]],
		as_dict=True,
	)
	if not row:
		return None
	row.party = row.pop(fields[0])
	row.party_name = row.pop(fields[1])
	return row


def _reconciled_entry_details(doctype, name, allocated_amount):
	entry = frappe._dict(doctype=doctype, name=name, allocated_amount=flt(allocated_amount), permitted=True)
	if not frappe.db.exists(doctype, name):
		entry.missing = True
		return entry
	if not frappe.has_permission(doctype, "read", doc=name):
		entry.permitted = False
		return entry

	if doctype == "Payment Entry":
		pe = frappe.get_doc(doctype, name)
		entry.update(
			posting_date=pe.posting_date,
			docstatus=pe.docstatus,
			status=pe.status,
			payment_type=pe.payment_type,
			party_type=pe.party_type,
			party=pe.party,
			party_name=pe.party_name,
			mode_of_payment=pe.mode_of_payment,
			reference_no=pe.reference_no,
			reference_date=pe.reference_date,
			paid_from=pe.paid_from,
			paid_to=pe.paid_to,
			amount=pe.paid_amount if pe.payment_type != "Receive" else pe.received_amount,
			unallocated_amount=pe.unallocated_amount,
			clearance_date=pe.clearance_date,
			remarks=pe.remarks,
			references=[],
		)
		for ref in pe.references:
			row = frappe._dict(
				reference_doctype=ref.reference_doctype,
				reference_name=ref.reference_name,
				allocated_amount=ref.allocated_amount,
				payment_term=ref.payment_term,
			)
			if ref.reference_doctype in INVOICE_PARTY_FIELDS and frappe.has_permission(ref.reference_doctype, "read"):
				invoice = _invoice_snapshot(ref.reference_doctype, ref.reference_name)
				if invoice:
					row.update(
						posting_date=invoice.posting_date,
						grand_total=invoice.rounded_total or invoice.grand_total,
						outstanding_amount=invoice.outstanding_amount,
						status=invoice.status,
					)
			entry.references.append(row)

	elif doctype == "Journal Entry":
		je = frappe.get_doc(doctype, name)
		entry.update(
			posting_date=je.posting_date,
			docstatus=je.docstatus,
			voucher_type=je.voucher_type,
			reference_no=je.cheque_no,
			reference_date=je.cheque_date,
			amount=je.total_debit,
			clearance_date=je.clearance_date,
			remarks=je.user_remark or je.remark,
			accounts=[
				frappe._dict(
					account=row.account,
					party_type=row.party_type,
					party=row.party,
					debit=row.debit_in_account_currency,
					credit=row.credit_in_account_currency,
					reference_type=row.reference_type,
					reference_name=row.reference_name,
				)
				for row in je.accounts
			],
		)

	elif doctype in INVOICE_PARTY_FIELDS:
		invoice = _invoice_snapshot(doctype, name)
		entry.update(invoice or {})
		entry.amount = invoice.rounded_total or invoice.grand_total if invoice else 0

	elif doctype == "Bank Transaction":
		bt = frappe.db.get_value(
			doctype, name, ["date", "description", "deposit", "withdrawal", "bank_account", "reference_number", "status"], as_dict=True
		)
		entry.update(
			posting_date=bt.date,
			remarks=bt.description,
			amount=flt(bt.deposit) or flt(bt.withdrawal),
			reference_no=bt.reference_number,
			status=bt.status,
			party_name=bt.bank_account,
		)

	else:
		meta = frappe.get_meta(doctype)
		fields = [f for f in ("posting_date", "status", "grand_total", "total_sanctioned_amount", "employee_name", "remark") if meta.has_field(f)]
		values = frappe.db.get_value(doctype, name, fields, as_dict=True) or {}
		entry.update(
			posting_date=values.get("posting_date"),
			status=values.get("status"),
			amount=values.get("grand_total") or values.get("total_sanctioned_amount"),
			party_name=values.get("employee_name"),
			remarks=values.get("remark"),
		)
	return entry


@frappe.whitelist()
def get_reconciled_entries(bank_transaction):
	"""Vouchers a bank transaction is reconciled with, with what they settled."""
	transaction = _get_transaction_doc(bank_transaction)
	return {
		"bank_transaction": transaction.name,
		"status": transaction.status,
		"amount": _transaction_amount(transaction),
		"allocated_amount": flt(transaction.allocated_amount),
		"unallocated_amount": flt(transaction.unallocated_amount),
		"entries": [
			_reconciled_entry_details(row.payment_document, row.payment_entry, row.allocated_amount)
			for row in transaction.payment_entries
		],
	}


@frappe.whitelist()
def get_reconciliation_suggestions(
	bank_account=None,
	bank_transaction=None,
	amount=None,
	transaction_date=None,
	description="",
	reference_number="",
	search="",
	start=0,
	page_length=50,
):
	_check_perm("Bank Transaction", "read")
	if bank_transaction:
		transaction = frappe.get_doc("Bank Transaction", bank_transaction).as_dict()
	else:
		transaction = {
			"name": "",
			"bank_account": bank_account,
			"date": transaction_date,
			"deposit": flt(amount),
			"withdrawal": 0,
			"description": description,
			"reference_number": reference_number,
		}

	ctx = _bank_account_context(transaction.get("bank_account") or bank_account)
	page_length = min(cint(page_length) or 50, 100)
	candidates = []
	seen = set()
	for rows in (
		_payment_entry_candidates(ctx, transaction, search),
		_journal_entry_candidates(ctx, transaction, search),
		_invoice_suggestion_candidates("Sales Invoice", "customer", ctx, transaction, search),
		_invoice_suggestion_candidates("Purchase Invoice", "supplier", ctx, transaction, search),
		_expense_claim_candidates(ctx, transaction, search),
	):
		for row in rows:
			_append_candidate(candidates, seen, row)

	scored = []
	for candidate in candidates:
		score, comment, amount_difference = _score_candidate(transaction, candidate)
		candidate.score = score
		candidate.comment = comment
		candidate.amount_difference = amount_difference
		candidate.posting_date = str(candidate.get("posting_date") or "")
		scored.append(candidate)
	scored.sort(key=lambda row: (row.score, -row.amount_difference), reverse=True)
	start = cint(start)
	return {
		"suggestions": scored[start : start + page_length],
		"total": len(scored),
		"references": sorted(_extract_refs(" ".join([description or "", reference_number or ""]))),
	}


def _amount_window(transaction, percent=0.08, floor=10):
	amount = _transaction_amount(transaction)
	if not amount:
		return 0, 0
	delta = max(floor, amount * percent)
	return max(0, amount - delta), amount + delta


def _payment_entry_candidates(ctx, transaction, search=""):
	_check_perm("Payment Entry", "read")
	low, high = _amount_window(transaction)
	values = {
		"company": ctx.company,
		"bank_account": ctx.name,
		"gl_account": ctx.account,
		"low": low,
		"high": high,
		"from_date": add_days(transaction.get("date"), -15),
		"to_date": add_days(transaction.get("date"), 15),
		"exact": _transaction_amount(transaction),
	}
	search_sql, search_params = _conditions_for_search("pe", ["pe.name", "pe.party", "pe.reference_no", "pe.remarks"], search)
	values.update(search_params)
	return frappe.db.sql(
		f"""
		SELECT DISTINCT
			'Payment Entry' AS doctype,
			pe.name,
			pe.posting_date,
			pe.party,
			pe.party_name,
			pe.reference_no AS reference,
			pe.remarks,
			pe.unallocated_amount AS amount
		FROM `tabPayment Entry` pe
		LEFT JOIN `tabGL Entry` gle
			ON gle.voucher_type = 'Payment Entry'
			AND gle.voucher_no = pe.name
			AND gle.account = %(gl_account)s
			AND gle.is_cancelled = 0
		WHERE pe.docstatus = 1
			AND pe.company = %(company)s
			AND (
				pe.posting_date BETWEEN %(from_date)s AND %(to_date)s
				-- an uncleared payment of exactly this amount is offered whatever its date
				OR (pe.clearance_date IS NULL AND IF(pe.payment_type = 'Receive', pe.received_amount, pe.paid_amount) = %(exact)s)
			)
			AND IFNULL(pe.unallocated_amount, 0) > 0
			AND ABS(pe.unallocated_amount) BETWEEN %(low)s AND %(high)s
			AND (pe.bank_account = %(bank_account)s OR gle.name IS NOT NULL)
			{search_sql}
		ORDER BY pe.posting_date DESC
		LIMIT 40
		""",
		values,
		as_dict=True,
	)


def _invoice_suggestion_candidates(doctype, party_field, ctx, transaction, search=""):
	_check_perm(doctype, "read")
	low, high = _amount_window(transaction)
	values = {
		"company": ctx.company,
		"low": low,
		"high": high,
		"from_date": add_days(transaction.get("date"), -180),
		"to_date": add_days(transaction.get("date"), 30),
	}
	search_sql, search_params = _conditions_for_search(
		"inv",
		["name", party_field, "remarks"],
		search,
	)
	values.update(search_params)
	party_label = "customer_name" if doctype == "Sales Invoice" else "supplier_name"
	return frappe.db.sql(
		f"""
		SELECT
			'{doctype}' AS doctype,
			name,
			posting_date,
			{party_field} AS party,
			{party_label} AS party_name,
			outstanding_amount AS amount,
			grand_total,
			remarks,
			NULL AS reference
		FROM `tab{doctype}`
		WHERE docstatus = 1
			AND company = %(company)s
			AND outstanding_amount > 0
			AND posting_date BETWEEN %(from_date)s AND %(to_date)s
			AND outstanding_amount BETWEEN %(low)s AND %(high)s
			{search_sql}
		ORDER BY posting_date DESC, outstanding_amount DESC
		LIMIT 40
		""",
		values,
		as_dict=True,
	)


def _journal_entry_candidates(ctx, transaction, search=""):
	_check_perm("Journal Entry", "read")
	low, high = _amount_window(transaction)
	values = {
		"company": ctx.company,
		"gl_account": ctx.account,
		"low": low,
		"high": high,
		"from_date": add_days(transaction.get("date"), -15),
		"to_date": add_days(transaction.get("date"), 15),
	}
	search_sql, search_params = _conditions_for_search("je", ["je.name", "je.cheque_no", "je.user_remark", "je.remark"], search)
	values.update(search_params)
	return frappe.db.sql(
		f"""
		SELECT
			'Journal Entry' AS doctype,
			je.name,
			je.posting_date,
			NULL AS party,
			NULL AS party_name,
			je.cheque_no AS reference,
			COALESCE(je.user_remark, je.remark) AS remarks,
			ABS(SUM(gle.debit - gle.credit)) AS amount
		FROM `tabJournal Entry` je
		INNER JOIN `tabGL Entry` gle
			ON gle.voucher_type = 'Journal Entry'
			AND gle.voucher_no = je.name
			AND gle.account = %(gl_account)s
			AND gle.is_cancelled = 0
		WHERE je.docstatus = 1
			AND je.company = %(company)s
			AND je.posting_date BETWEEN %(from_date)s AND %(to_date)s
			{search_sql}
		GROUP BY je.name
		HAVING amount BETWEEN %(low)s AND %(high)s
		ORDER BY je.posting_date DESC
		LIMIT 30
		""",
		values,
		as_dict=True,
	)


def _expense_claim_candidates(ctx, transaction, search=""):
	if not frappe.db.exists("DocType", "Expense Claim"):
		return []
	_check_perm("Expense Claim", "read")
	low, high = _amount_window(transaction)
	values = {
		"company": ctx.company,
		"low": low,
		"high": high,
		"from_date": add_days(transaction.get("date"), -30),
		"to_date": add_days(transaction.get("date"), 30),
	}
	search_sql, search_params = _conditions_for_search("ec", ["ec.name", "ec.employee", "ec.employee_name", "ec.remark"], search)
	values.update(search_params)
	return frappe.db.sql(
		f"""
		SELECT
			'Expense Claim' AS doctype,
			ec.name,
			ec.posting_date,
			ec.employee AS party,
			ec.employee_name AS party_name,
			NULL AS reference,
			ec.remark AS remarks,
			ec.grand_total AS amount
		FROM `tabExpense Claim` ec
		WHERE ec.docstatus = 1
			AND ec.company = %(company)s
			AND ec.status NOT IN ('Paid', 'Rejected', 'Cancelled')
			AND ec.posting_date BETWEEN %(from_date)s AND %(to_date)s
			AND ec.grand_total BETWEEN %(low)s AND %(high)s
			{search_sql}
		ORDER BY ec.posting_date DESC
		LIMIT 20
		""",
		values,
		as_dict=True,
	)


@frappe.whitelist()
def reconcile_transaction(bank_transaction, vouchers):
	_check_perm("Bank Transaction", "write")
	vouchers = _as_json(vouchers, []) or []
	if not vouchers:
		frappe.throw(_("Select at least one voucher"))
	transaction = _get_transaction_doc(bank_transaction)
	existing = {(row.payment_document, row.payment_entry) for row in transaction.get("payment_entries")}
	payload = []
	for voucher in vouchers:
		doctype = voucher.get("doctype") or voucher.get("payment_doctype")
		name = voucher.get("name") or voucher.get("payment_name")
		if doctype not in PAYMENT_DOCTYPES:
			frappe.throw(_("Unsupported voucher type {0}").format(doctype))
		_check_perm(doctype, "read")
		if not frappe.db.exists(doctype, name):
			frappe.throw(_("{0} {1} not found").format(doctype, name))
		if (doctype, name) not in existing:
			payload.append({"payment_doctype": doctype, "payment_name": name})
	if not payload:
		return {"status": "ok", "message": _("Already reconciled"), "transaction": transaction.name}

	transaction.add_payment_entries(payload)
	transaction.validate_duplicate_references()
	transaction.allocate_payment_entries()
	transaction.update_allocated_amount()
	transaction.set_status()
	transaction.save()
	frappe.db.commit()
	return {
		"status": "ok",
		"transaction": transaction.name,
		"allocated_amount": transaction.allocated_amount,
		"unallocated_amount": transaction.unallocated_amount,
		"is_reconciled": flt(transaction.unallocated_amount) <= 0,
	}


@frappe.whitelist()
def auto_reconcile(bank_account, from_date, to_date, threshold=86, transaction_names=None):
	_check_perm("Bank Transaction", "write")
	threshold = cint(threshold) or 86
	transaction_names = _as_json(transaction_names, None)
	values = {
		"bank_account": bank_account,
		"from_date": from_date,
		"to_date": to_date,
		"limit": AUTO_MATCH_LIMIT,
	}
	where = [
		"docstatus = 1",
		"bank_account = %(bank_account)s",
		"date BETWEEN %(from_date)s AND %(to_date)s",
		"unallocated_amount > 0",
	]
	if transaction_names:
		names = [frappe.db.escape(name) for name in transaction_names]
		where.append(f"name IN ({', '.join(names)})")
	transactions = frappe.db.sql(
		f"""
		SELECT name, date, description, reference_number, transaction_id, bank_party_name,
			deposit, withdrawal, bank_account, unallocated_amount
		FROM `tabBank Transaction`
		WHERE {' AND '.join(where)}
		ORDER BY date ASC
		LIMIT %(limit)s
		""",
		values,
		as_dict=True,
	)

	matched = []
	review_queue = []
	errors = []
	used_vouchers = set()
	for transaction in transactions:
		try:
			suggestions = get_reconciliation_suggestions(bank_transaction=transaction.name, page_length=8).get("suggestions", [])
			available = [s for s in suggestions if _candidate_key(s) not in used_vouchers]
			exact = [s for s in available if cint(s.score) >= threshold and flt(s.amount_difference) == 0]
			if exact:
				best = exact[0]
				result = reconcile_transaction(transaction.name, [{"doctype": best.doctype, "name": best.name}])
				if result.get("is_reconciled"):
					matched.append({"bank_transaction": transaction.name, "doctype": best.doctype, "name": best.name, "score": best.score})
					used_vouchers.add(_candidate_key(best))
				else:
					review_queue.append({"bank_transaction": transaction.name, "suggestions": available[:3]})
			elif available:
				review_queue.append({"bank_transaction": transaction.name, "suggestions": available[:3]})
		except Exception as exc:
			frappe.log_error(frappe.get_traceback(), "Recon Tool Auto Reconcile")
			errors.append({"bank_transaction": transaction.name, "error": str(exc)})
	return {
		"matched_count": len(matched),
		"matched": matched,
		"review_queue": review_queue,
		"errors": errors,
		"threshold": threshold,
	}


@frappe.whitelist()
def create_voucher(
	voucher_type,
	bank_account,
	amount,
	date,
	entry_type=None,
	party_type=None,
	party=None,
	mode=None,
	narration=None,
	reference_number=None,
	counterparty_account=None,
	journal_template=None,
	journal_accounts=None,
	principal_amount=None,
	interest_amount=None,
	bank_transaction=None,
):
	amount = flt(amount)
	if amount <= 0:
		frappe.throw(_("Amount must be greater than zero"))
	if voucher_type not in PAYMENT_DOCTYPES:
		frappe.throw(_("Unsupported voucher type {0}").format(voucher_type))
	ctx = _bank_account_context(bank_account)
	transaction = frappe.get_doc("Bank Transaction", bank_transaction) if bank_transaction else None
	bank_direction = _transaction_direction(transaction.as_dict()) if transaction else "Pay"
	direction = entry_type if entry_type in ("Receive", "Pay") else bank_direction

	existing = None
	if voucher_type == "Payment Entry" and transaction and party_type in INVOICE_SETTINGS and party and direction == bank_direction:
		# A payment already booked for this bank line (e.g. an advance entered by hand) is reused, not duplicated.
		existing = _unlinked_payment_for_transaction(transaction, _party_advance_payments(ctx, party_type, party, direction))
		if existing and flt(existing.bank_amount, 2) != flt(amount, 2):
			existing = None

	if existing:
		name = existing.name
	elif voucher_type == "Payment Entry":
		name = _create_payment_entry(
			ctx,
			amount,
			date,
			party_type,
			party,
			mode,
			narration,
			reference_number,
			direction,
			counterparty_account,
			bank_direction,
		)
	elif voucher_type == "Journal Entry":
		name = _create_journal_entry(
			ctx,
			amount,
			date,
			counterparty_account,
			narration,
			reference_number,
			direction,
			entry_type,
			journal_template,
			journal_accounts,
		)
	elif voucher_type == "Loan":
		name = _create_loan_journal_entry(
			ctx,
			amount,
			date,
			journal_template,
			narration,
			reference_number,
			bank_direction,
			principal_amount,
			interest_amount,
		)
	elif voucher_type in ("Sales Invoice", "Purchase Invoice"):
		name = _create_invoice(voucher_type, ctx, amount, date, party, narration)
	else:
		frappe.throw(_("Create Expense Claim requires expense line details. Use Journal Entry for expense creation from this panel."))

	reconcile_doctype = "Journal Entry" if voucher_type == "Loan" else voucher_type
	result = {"status": "ok", "doctype": reconcile_doctype, "name": name, "used_existing_payment": bool(existing)}
	if bank_transaction and name:
		result["reconciliation"] = reconcile_transaction(bank_transaction, [{"doctype": reconcile_doctype, "name": name}])
	return result


@frappe.whitelist()
def create_voucher_and_reconcile(**kwargs):
	return create_voucher(**kwargs)


@frappe.whitelist()
def create_internal_transfer(
	bank_transaction,
	from_bank_account,
	to_bank_account,
	amount,
	date,
	reference_number=None,
	mode=None,
	remarks=None,
):
	_check_perm("Payment Entry", "create")
	transaction = _get_transaction_doc(bank_transaction)
	amount = flt(amount)
	if amount <= 0:
		frappe.throw(_("Amount must be greater than zero"))
	if from_bank_account == to_bank_account:
		frappe.throw(_("From Bank Account and To Bank Account cannot be the same"))

	from_ctx = _bank_account_context(from_bank_account)
	to_ctx = _bank_account_context(to_bank_account)
	if from_ctx.company != to_ctx.company:
		frappe.throw(_("Both bank accounts must belong to the same company"))
	if transaction.bank_account not in (from_bank_account, to_bank_account):
		frappe.throw(_("Selected Bank Transaction must belong to either the source or target bank account"))

	if flt(transaction.withdrawal) > 0 and transaction.bank_account != from_bank_account:
		frappe.throw(_("For a withdrawal transaction, From Bank Account must be the selected bank account"))
	if flt(transaction.deposit) > 0 and transaction.bank_account != to_bank_account:
		frappe.throw(_("For a deposit transaction, To Bank Account must be the selected bank account"))

	duplicate = _find_duplicate_internal_transfer(
		from_ctx.account,
		to_ctx.account,
		from_ctx.company,
		amount,
		date,
		reference_number,
	)
	if duplicate:
		frappe.throw(_("Possible duplicate Internal Transfer already exists: {0}").format(duplicate))

	doc = frappe.new_doc("Payment Entry")
	doc.company = from_ctx.company
	doc.posting_date = date
	doc.payment_type = "Internal Transfer"
	doc.paid_from = from_ctx.account
	doc.paid_to = to_ctx.account
	doc.paid_amount = amount
	doc.received_amount = amount
	doc.reference_no = reference_number or "BANK-TRANSFER"
	doc.reference_date = date
	doc.mode_of_payment = mode
	doc.remarks = remarks
	doc.insert()
	doc.submit()

	result = reconcile_transaction(bank_transaction, [{"doctype": "Payment Entry", "name": doc.name}])
	return {
		"status": "ok",
		"doctype": "Payment Entry",
		"name": doc.name,
		"reconciliation": result,
	}


def _find_duplicate_internal_transfer(from_account, to_account, company, amount, date, reference_number=None):
	values = {
		"company": company,
		"from_account": from_account,
		"to_account": to_account,
		"amount": amount,
		"from_date": add_days(date, -3),
		"to_date": add_days(date, 3),
	}
	ref_sql = ""
	if reference_number:
		values["reference_number"] = reference_number
		ref_sql = "AND pe.reference_no = %(reference_number)s"
	rows = frappe.db.sql(
		f"""
		SELECT pe.name
		FROM `tabPayment Entry` pe
		WHERE pe.docstatus = 1
			AND pe.company = %(company)s
			AND pe.payment_type = 'Internal Transfer'
			AND pe.paid_from = %(from_account)s
			AND pe.paid_to = %(to_account)s
			AND pe.posting_date BETWEEN %(from_date)s AND %(to_date)s
			AND pe.paid_amount = %(amount)s
			{ref_sql}
		LIMIT 1
		""",
		values,
		as_dict=True,
	)
	return rows[0].name if rows else None


@frappe.whitelist()
def create_contra_entry(
	bank_transaction,
	debit_account,
	credit_account,
	amount,
	date,
	remark=None,
	reference_number=None,
):
	_check_perm("Journal Entry", "create")
	transaction = _get_transaction_doc(bank_transaction)
	ctx = _bank_account_context(transaction.bank_account)
	amount = flt(amount)
	if amount <= 0:
		frappe.throw(_("Amount must be greater than zero"))
	if debit_account == credit_account:
		frappe.throw(_("Debit Account and Credit Account cannot be the same"))

	_validate_company_account(debit_account, ctx.company, _("Debit Account"))
	_validate_company_account(credit_account, ctx.company, _("Credit Account"))
	if ctx.account not in (debit_account, credit_account):
		frappe.throw(_("One row of the Contra Entry must use the selected bank account GL"))

	duplicate = _find_duplicate_contra_entry(
		ctx.company,
		debit_account,
		credit_account,
		amount,
		date,
		reference_number,
	)
	if duplicate:
		frappe.throw(_("Possible duplicate Contra Entry already exists: {0}").format(duplicate))

	doc = frappe.new_doc("Journal Entry")
	doc.company = ctx.company
	doc.voucher_type = "Contra Entry"
	doc.posting_date = date
	doc.cheque_no = reference_number
	doc.cheque_date = date
	doc.user_remark = remark
	doc.append(
		"accounts",
		{
			"account": debit_account,
			"debit_in_account_currency": amount,
			"credit_in_account_currency": 0,
		},
	)
	doc.append(
		"accounts",
		{
			"account": credit_account,
			"debit_in_account_currency": 0,
			"credit_in_account_currency": amount,
		},
	)
	_insert_and_submit_journal_entry(doc)

	result = reconcile_transaction(bank_transaction, [{"doctype": "Journal Entry", "name": doc.name}])
	return {
		"status": "ok",
		"doctype": "Journal Entry",
		"name": doc.name,
		"reconciliation": result,
	}


def _find_duplicate_contra_entry(company, debit_account, credit_account, amount, date, reference_number=None):
	values = {
		"company": company,
		"debit_account": debit_account,
		"credit_account": credit_account,
		"amount": amount,
		"from_date": add_days(date, -3),
		"to_date": add_days(date, 3),
	}
	ref_sql = ""
	if reference_number:
		values["reference_number"] = reference_number
		ref_sql = "AND je.cheque_no = %(reference_number)s"
	rows = frappe.db.sql(
		f"""
		SELECT je.name
		FROM `tabJournal Entry` je
		INNER JOIN `tabJournal Entry Account` debit
			ON debit.parent = je.name
			AND debit.account = %(debit_account)s
			AND debit.debit_in_account_currency = %(amount)s
		INNER JOIN `tabJournal Entry Account` credit
			ON credit.parent = je.name
			AND credit.account = %(credit_account)s
			AND credit.credit_in_account_currency = %(amount)s
		WHERE je.docstatus = 1
			AND je.company = %(company)s
			AND je.voucher_type = 'Contra Entry'
			AND je.posting_date BETWEEN %(from_date)s AND %(to_date)s
			{ref_sql}
		LIMIT 1
		""",
		values,
		as_dict=True,
	)
	return rows[0].name if rows else None


@frappe.whitelist()
def auto_reconcile_internal_transfer(bank_account, from_date, to_date, threshold=88):
	_check_perm("Bank Transaction", "write")
	ctx = _bank_account_context(bank_account)
	threshold = cint(threshold) or 88
	transactions = frappe.db.sql(
		"""
		SELECT name, date, description, reference_number, transaction_id, transaction_type,
			bank_party_name, bank_account, deposit, withdrawal, unallocated_amount
		FROM `tabBank Transaction`
		WHERE docstatus = 1
			AND bank_account = %(bank_account)s
			AND date BETWEEN %(from_date)s AND %(to_date)s
			AND unallocated_amount > 0
		ORDER BY date ASC
		LIMIT %(limit)s
		""",
		{
			"bank_account": bank_account,
			"from_date": from_date,
			"to_date": to_date,
			"limit": AUTO_MATCH_LIMIT,
		},
		as_dict=True,
	)

	matched = []
	review_queue = []
	errors = []
	for transaction in transactions:
		actions = _detect_actions(transaction)
		primary = actions[0] if actions else {}
		if primary.get("action") != "Internal Transfer" or cint(primary.get("score")) < threshold:
			continue
		try:
			pair = _find_internal_transfer_pair(ctx, transaction)
			if not pair:
				review_queue.append({"bank_transaction": transaction.name, "reason": _("No unique opposite bank transaction found")})
				continue
			from_bank = transaction.bank_account if flt(transaction.withdrawal) > 0 else pair.bank_account
			to_bank = pair.bank_account if flt(transaction.withdrawal) > 0 else transaction.bank_account
			result = create_internal_transfer(
				bank_transaction=transaction.name,
				from_bank_account=from_bank,
				to_bank_account=to_bank,
				amount=_transaction_amount(transaction),
				date=transaction.date,
				reference_number=transaction.reference_number or transaction.transaction_id,
				mode=None,
				remarks=transaction.description,
			)
			try:
				reconcile_transaction(pair.name, [{"doctype": "Payment Entry", "name": result["name"]}])
			except Exception:
				frappe.log_error(frappe.get_traceback(), "Recon Tool Internal Transfer Pair Reconcile")
			matched.append({"bank_transaction": transaction.name, "pair": pair.name, "payment_entry": result["name"]})
		except Exception as exc:
			frappe.log_error(frappe.get_traceback(), "Recon Tool Auto Internal Transfer")
			errors.append({"bank_transaction": transaction.name, "error": str(exc)})
	return {"matched_count": len(matched), "matched": matched, "review_queue": review_queue, "errors": errors}


def _find_internal_transfer_pair(ctx, transaction):
	amount = _transaction_amount(transaction)
	opposite_amount_field = "deposit" if flt(transaction.withdrawal) > 0 else "withdrawal"
	rows = frappe.db.sql(
		f"""
		SELECT bt.name, bt.bank_account, bt.date, bt.deposit, bt.withdrawal, bt.description,
			bt.reference_number, bt.transaction_id
		FROM `tabBank Transaction` bt
		INNER JOIN `tabBank Account` ba ON ba.name = bt.bank_account
		WHERE bt.docstatus = 1
			AND bt.unallocated_amount > 0
			AND bt.bank_account != %(bank_account)s
			AND ba.company = %(company)s
			AND bt.date BETWEEN %(from_date)s AND %(to_date)s
			AND bt.{opposite_amount_field} = %(amount)s
		ORDER BY ABS(DATEDIFF(bt.date, %(date)s)) ASC, bt.creation ASC
		LIMIT 2
		""",
		{
			"bank_account": transaction.bank_account,
			"company": ctx.company,
			"from_date": add_days(transaction.date, -3),
			"to_date": add_days(transaction.date, 3),
			"date": transaction.date,
			"amount": amount,
		},
		as_dict=True,
	)
	return rows[0] if len(rows) == 1 else None


def _create_payment_entry(
	ctx,
	amount,
	date,
	party_type,
	party,
	mode,
	narration,
	reference_number,
	direction,
	counterparty_account=None,
	bank_direction="Pay",
):
	_check_perm("Payment Entry", "create")
	if direction == "Internal Transfer":
		if not counterparty_account:
			frappe.throw(_("Counterparty Account is required for Internal Transfer"))
		_validate_company_account(counterparty_account, ctx.company, _("Counterparty Account"))
		doc = frappe.new_doc("Payment Entry")
		doc.company = ctx.company
		doc.posting_date = date
		doc.payment_type = "Internal Transfer"
		doc.mode_of_payment = mode
		doc.reference_no = reference_number or "BANK-TRANSFER"
		doc.reference_date = date
		doc.remarks = narration
		doc.paid_amount = amount
		doc.received_amount = amount
		if bank_direction == "Receive":
			doc.paid_from = counterparty_account
			doc.paid_to = ctx.account
		else:
			doc.paid_from = ctx.account
			doc.paid_to = counterparty_account
		doc.insert()
		doc.submit()
		return doc.name

	if party_type not in PARTY_DOCTYPES or not party:
		frappe.throw(_("Party Type and Party are required for Payment Entry"))
	from erpnext.accounts.party import get_party_account

	party_account = get_party_account(party_type, party, ctx.company)
	doc = frappe.new_doc("Payment Entry")
	doc.company = ctx.company
	doc.posting_date = date
	doc.payment_type = direction
	doc.party_type = party_type
	doc.party = party
	doc.mode_of_payment = mode
	doc.reference_no = reference_number or "BANK-RECON"
	doc.reference_date = date
	doc.remarks = narration
	doc.bank_account = ctx.name
	doc.paid_amount = amount
	doc.received_amount = amount
	if direction == "Receive":
		doc.paid_from = party_account
		doc.paid_to = ctx.account
	else:
		doc.paid_from = ctx.account
		doc.paid_to = party_account
	doc.insert()
	doc.submit()
	return doc.name


def _create_journal_entry(
	ctx,
	amount,
	date,
	counterparty_account,
	narration,
	reference_number,
	direction,
	entry_type=None,
	journal_template=None,
	journal_accounts=None,
):
	_check_perm("Journal Entry", "create")
	journal_accounts = _as_json(journal_accounts, []) or []
	if journal_accounts:
		return _create_journal_entry_from_rows(
			ctx,
			date,
			entry_type,
			journal_template,
			journal_accounts,
			narration,
			reference_number,
		)

	if not counterparty_account:
		frappe.throw(_("Counterparty Account is required for Journal Entry"))
	if not frappe.db.exists("Account", {"name": counterparty_account, "company": ctx.company, "is_group": 0}):
		frappe.throw(_("Select a ledger Account for the same company"))
	doc = frappe.new_doc("Journal Entry")
	doc.company = ctx.company
	doc.voucher_type = entry_type or "Journal Entry"
	doc.posting_date = date
	doc.cheque_no = reference_number
	doc.cheque_date = date
	doc.user_remark = narration
	if journal_template:
		_apply_journal_template_header(doc, journal_template, ctx.company)
	bank_is_debit = direction == "Receive"
	doc.append("accounts", {
		"account": ctx.account,
		"debit_in_account_currency": amount if bank_is_debit else 0,
		"credit_in_account_currency": 0 if bank_is_debit else amount,
	})
	doc.append("accounts", {
		"account": counterparty_account,
		"debit_in_account_currency": 0 if bank_is_debit else amount,
		"credit_in_account_currency": amount if bank_is_debit else 0,
	})
	_insert_and_submit_journal_entry(doc)
	return doc.name


def _create_journal_entry_from_rows(
	ctx,
	date,
	entry_type,
	journal_template,
	journal_accounts,
	narration,
	reference_number,
):
	rows = _clean_journal_account_rows(journal_accounts, ctx.company)
	if len(rows) < 2:
		frappe.throw(_("Add at least two accounting rows"))

	debit_total = sum(flt(row["debit_in_account_currency"]) for row in rows)
	credit_total = sum(flt(row["credit_in_account_currency"]) for row in rows)
	if flt(debit_total, 2) <= 0 or flt(debit_total, 2) != flt(credit_total, 2):
		frappe.throw(_("Debit and Credit totals must match"))

	if not any(row["account"] == ctx.account for row in rows):
		frappe.throw(_("One accounting row must use the selected bank account GL {0}").format(ctx.account))

	doc = frappe.new_doc("Journal Entry")
	doc.company = ctx.company
	doc.voucher_type = entry_type or "Journal Entry"
	doc.posting_date = date
	doc.cheque_no = reference_number
	doc.cheque_date = date
	doc.user_remark = narration
	if entry_type == "Opening Entry":
		doc.is_opening = "Yes"
	if journal_template:
		_apply_journal_template_header(doc, journal_template, ctx.company)
		doc.voucher_type = entry_type or doc.voucher_type

	for row in rows:
		doc.append("accounts", row)

	_insert_and_submit_journal_entry(doc)
	return doc.name


def _clean_journal_account_rows(rows, company):
	cleaned = []
	for row in rows:
		account = row.get("account")
		debit = flt(row.get("debit") or row.get("debit_in_account_currency"))
		credit = flt(row.get("credit") or row.get("credit_in_account_currency"))
		if not account and not debit and not credit:
			continue
		if not account:
			frappe.throw(_("Account is required in every accounting row"))
		if debit and credit:
			frappe.throw(_("A Journal Entry row cannot have both Debit and Credit"))
		if debit < 0 or credit < 0:
			frappe.throw(_("Debit and Credit cannot be negative"))

		_validate_company_account(account, company, _("Account"))
		party_type = row.get("party_type")
		party = row.get("party")
		if party and party_type:
			if party_type not in JOURNAL_PARTY_DOCTYPES:
				frappe.throw(_("Unsupported Party Type {0}").format(party_type))
			_check_perm(party_type, "read")
			if not frappe.db.exists(party_type, party):
				frappe.throw(_("{0} {1} not found").format(party_type, party))
		else:
			party_type = None
			party = None
		cleaned.append(
			{
				"account": account,
				"party_type": party_type,
				"party": party,
				"debit_in_account_currency": debit,
				"credit_in_account_currency": credit,
			}
		)
	return cleaned


def _apply_journal_template_header(doc, journal_template, company):
	_check_perm("Journal Entry Template", "read")
	template = frappe.get_doc("Journal Entry Template", journal_template)
	if template.company and template.company != company:
		frappe.throw(_("Template company must match the selected Bank Account company"))
	doc.from_template = journal_template
	doc.voucher_type = template.voucher_type or doc.voucher_type
	doc.naming_series = template.naming_series
	doc.is_opening = template.is_opening
	doc.multi_currency = template.multi_currency


def _create_loan_journal_entry(
	ctx,
	amount,
	date,
	journal_template,
	narration,
	reference_number,
	bank_direction,
	principal_amount=None,
	interest_amount=None,
):
	_check_perm("Journal Entry", "create")
	_check_perm("Journal Entry Template", "read")
	if not journal_template:
		frappe.throw(_("From Template is required for Loan"))

	template = frappe.get_doc("Journal Entry Template", journal_template)
	if template.company != ctx.company:
		frappe.throw(_("Template company must match the selected Bank Account company"))

	template_accounts = [row.account for row in template.accounts if row.account]
	if not template_accounts:
		frappe.throw(_("Selected template has no accounts"))

	for account in template_accounts:
		_validate_company_account(account, ctx.company, _("Template Account"))

	bank_account = ctx.account
	if bank_account not in template_accounts:
		frappe.throw(_("Selected template must include the Bank Account GL {0}").format(bank_account))

	non_bank_accounts = [account for account in template_accounts if account != bank_account]
	if not non_bank_accounts:
		frappe.throw(_("Selected template must include at least one loan account"))

	interest = flt(interest_amount)
	principal = flt(principal_amount)
	if interest and not principal:
		principal = amount - interest
	elif principal and not interest:
		interest = amount - principal
	elif not principal and not interest:
		principal = amount

	if principal < 0 or interest < 0:
		frappe.throw(_("Principal and Interest cannot be negative"))
	if flt(principal + interest, 2) != flt(amount, 2):
		frappe.throw(_("Principal and Interest must total Amount"))

	interest_account = next((account for account in non_bank_accounts if "interest" in account.lower()), None)
	principal_accounts = [account for account in non_bank_accounts if account != interest_account]
	principal_account = principal_accounts[0] if principal_accounts else interest_account
	if not principal_account:
		frappe.throw(_("Selected template must include a principal account"))

	allocations = {bank_account: amount, principal_account: principal}
	if interest_account and interest:
		allocations[interest_account] = interest
	elif interest:
		frappe.throw(_("Template needs an Interest account to post Interest amount"))

	doc = frappe.new_doc("Journal Entry")
	doc.company = ctx.company
	doc.from_template = journal_template
	doc.voucher_type = template.voucher_type or "Journal Entry"
	doc.naming_series = template.naming_series
	doc.is_opening = template.is_opening
	doc.multi_currency = template.multi_currency
	doc.posting_date = date
	doc.cheque_no = reference_number
	doc.cheque_date = date
	doc.user_remark = narration
	bank_is_debit = bank_direction == "Receive"

	for account in template_accounts:
		row_amount = flt(allocations.get(account))
		if not row_amount:
			continue
		is_bank_row = account == bank_account
		is_debit = bank_is_debit if is_bank_row else not bank_is_debit
		doc.append(
			"accounts",
			{
				"account": account,
				"debit_in_account_currency": row_amount if is_debit else 0,
				"credit_in_account_currency": 0 if is_debit else row_amount,
			},
		)

	_insert_and_submit_journal_entry(doc)
	return doc.name


def _create_invoice(voucher_type, ctx, amount, date, party, narration):
	_check_perm(voucher_type, "create")
	if not party:
		frappe.throw(_("Party is required for {0}").format(voucher_type))
	item = frappe.db.get_value("Item", {"is_stock_item": 0, "disabled": 0}, "name")
	if not item:
		frappe.throw(_("Create a non-stock Item before creating invoices from reconciliation"))
	doc = frappe.new_doc(voucher_type)
	doc.company = ctx.company
	doc.posting_date = date
	doc.due_date = date
	doc.remarks = narration
	if voucher_type == "Sales Invoice":
		doc.customer = party
	else:
		doc.supplier = party
	doc.append("items", {"item_code": item, "qty": 1, "rate": amount})
	doc.insert()
	doc.submit()
	return doc.name


@frappe.whitelist()
def split_transaction(bank_transaction, splits):
	_check_perm("Bank Transaction", "write")
	splits = _as_json(splits, []) or []
	if not splits:
		frappe.throw(_("Add at least one split row"))
	transaction = _get_transaction_doc(bank_transaction)
	total = sum(flt(row.get("amount")) for row in splits)
	if flt(total, 2) != flt(transaction.unallocated_amount, 2):
		frappe.throw(_("Split total must equal the transaction unallocated amount"))
	return {
		"status": "review",
		"bank_transaction": bank_transaction,
		"splits": splits,
		"message": _("Split rows are validated. Create vouchers for each split, then reconcile them against this Bank Transaction."),
	}
