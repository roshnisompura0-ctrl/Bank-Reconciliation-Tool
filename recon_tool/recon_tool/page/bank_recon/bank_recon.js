frappe.provide("recon_tool");

frappe.pages["bank-recon"].on_page_load = function(wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Bank Reconciliation"),
		single_column: true
	});

	wrapper.recon_tool = new recon_tool.BankReconWorkspace({ wrapper, page });
	wrapper.recon_tool.init();
};

recon_tool.BankReconWorkspace = class BankReconWorkspace {
	constructor({ wrapper, page }) {
		this.wrapper = $(wrapper);
		this.page = page;
		this.party_control = null;
		this.account_control = null;
		this.template_control = null;
		this.contra_debit_control = null;
		this.contra_credit_control = null;
		this.journal_account_controls = {};
		this.journal_party_controls = {};
		this.loading = {};
		this.state = {
			transactions: [],
			selected: null,
			selected_rows: new Set(),
			suggestions: [],
			selected_suggestions: new Set(),
			journal_rows: [],
			journal_row_index: 0,
			active_panel: "invoice",
			invoice_match: null,
			invoice_request: 0,
			voucher_type: "Payment Entry",
			party_type: "Customer",
			filters: {
				company: frappe.defaults.get_user_default("Company") || "",
				bank_account: "",
				from_date: frappe.datetime.add_months(frappe.datetime.get_today(), -1),
				to_date: frappe.datetime.get_today(),
				status: "unmatched",
				date_sort: "desc",
				search: "",
				statement_closing_balance: ""
			},
			balances: {
				account_opening_balance: 0,
				erp_closing_balance: 0,
				statement_closing_balance: null,
				difference: null
			},
			pagination: {
				start: 0,
				page_length: 50,
				total: 0
			}
		};
	}

	init() {
		this.page.set_primary_action(__("Auto Reconcile"), () => this.auto_reconcile(), "octicon octicon-check");
		this.page.add_menu_item(__("Refresh"), () => this.refresh(), "octicon octicon-sync");
		this.render_shell();
		this.cache_elements();
		this.bind_events();
		this.set_defaults();
		this.load_companies();
		this.render_empty_context();
		this.update_entry_type_options();
		this.render_dynamic_controls();
	}

	render_shell() {
		this.page.main.empty().append(`
			<div class="rt-workspace">
				<section class="rt-left">
					<div class="rt-filterbar">
						<div class="rt-control rt-control-wide">
							<label>${__("Company")}</label>
							<select id="rt-company" class="input-sm"></select>
						</div>
						<div class="rt-control rt-control-wide">
							<label>${__("Bank Account")}</label>
							<select id="rt-bank-account" class="input-sm"></select>
						</div>
						<div class="rt-control">
							<label>${__("From")}</label>
							<input id="rt-from-date" type="date" class="input-sm">
						</div>
						<div class="rt-control">
							<label>${__("To")}</label>
							<input id="rt-to-date" type="date" class="input-sm">
						</div>
						<div class="rt-control">
							<label>${__("Status")}</label>
							<select id="rt-status" class="input-sm">
								<option value="unmatched">${__("Unmatched")}</option>
								<option value="matched">${__("Matched")}</option>
								<option value="advance">${__("Advance pending")}</option>
								<option value="all">${__("All")}</option>
							</select>
						</div>
						<div class="rt-control">
							<label>${__("Date Sort")}</label>
							<select id="rt-date-sort" class="input-sm">
								<option value="desc">${__("Descending")}</option>
								<option value="asc">${__("Ascending")}</option>
							</select>
						</div>
						<div class="rt-control rt-search-control">
							<label>${__("Search")}</label>
							<input id="rt-search" type="search" class="input-sm" placeholder="${__("Narration, reference, amount")}">
						</div>
						<div class="rt-control">
							<label>${__("Statement Closing")}</label>
							<input id="rt-statement-closing" type="number" step="0.01" class="input-sm" placeholder="${__("Bank balance")}">
						</div>
						<div class="rt-fetch-actions">
							<button class="btn btn-primary btn-sm" id="rt-fetch">${__("Fetch")}</button>
						</div>
					</div>

					<div class="rt-balance-card">
						<div>
							<span>${__("Account Opening Balance")}</span>
							<strong id="rt-opening-balance">0.00</strong>
						</div>
						<div>
							<span>${__("Closing Balance as per Bank Statement")}</span>
							<strong id="rt-statement-balance">0.00</strong>
						</div>
						<div>
							<span>${__("Closing Balance as per ERP")}</span>
							<strong id="rt-erp-balance">0.00</strong>
						</div>
						<div>
							<span>${__("Difference")}</span>
							<strong id="rt-balance-difference" class="rt-difference-ok">0.00</strong>
						</div>
					</div>

					<div class="rt-summary">
						<div>
							<span>${__("Bank Total")}</span>
							<strong id="rt-bank-total">0.00</strong>
						</div>
						<div>
							<span>${__("Allocated")}</span>
							<strong id="rt-allocated-total">0.00</strong>
						</div>
						<div>
							<span>${__("Unallocated")}</span>
							<strong id="rt-unallocated-total">0.00</strong>
						</div>
						<div>
							<span>${__("Open Lines")}</span>
							<strong id="rt-open-count">0</strong>
						</div>
						<div class="rt-advance-card" id="rt-advance-card" title="${__("Reconciled bank lines whose payment still holds an advance not set against any invoice")}">
							<span>${__("Advance Pending")}</span>
							<strong id="rt-advance-total">0.00</strong>
							<small id="rt-advance-lines"></small>
						</div>
					</div>

					<div class="rt-table-card">
						<div class="rt-table-toolbar">
							<div>
								<div class="rt-title">${__("Bank Transactions")}</div>
								<div class="rt-subtitle" id="rt-count">${__("No transactions loaded")}</div>
							</div>
							<div class="rt-toolbar-actions">
								<button class="btn btn-default btn-sm" id="rt-prev">${__("Prev")}</button>
								<button class="btn btn-default btn-sm" id="rt-next">${__("Next")}</button>
								<button class="btn btn-default btn-sm" id="rt-auto-selected">${__("Auto Selected")}</button>
							</div>
						</div>
						<div id="rt-transactions" class="rt-transactions"></div>
					</div>
				</section>

				<aside class="rt-right">
					<div class="rt-context" id="rt-context"></div>
					<div class="rt-panel rt-reconciled-panel hidden" id="rt-reconciled-panel">
						<div class="rt-panel-head">
							<div>
								<div class="rt-title">${__("Reconciled With")}</div>
								<div class="rt-subtitle" id="rt-reconciled-subtitle"></div>
							</div>
						</div>
						<div id="rt-reconciled" class="rt-suggestions rt-reconciled-body"></div>
					</div>
					<div class="rt-tabs">
						<button class="rt-tab active" data-panel="invoice">${__("Match Invoice")}</button>
						<button class="rt-tab" data-panel="voucher">${__("Create Voucher")}</button>
					</div>
					<div class="rt-panel hidden" data-panel-body="voucher">
						<div class="rt-panel-head">
							<div>
								<div class="rt-title">${__("Create Voucher")}</div>
								<div class="rt-subtitle">${__("Create and reconcile without leaving this workspace")}</div>
							</div>
						</div>
						<div class="rt-voucher-types">
							<button class="rt-voucher-type active" data-voucher="Payment Entry">${__("Payment")}</button>
							<button class="rt-voucher-type" data-voucher="Journal Entry">${__("Journal")}</button>
							<button class="rt-voucher-type" data-voucher="Loan">${__("Loan")}</button>
						</div>
						<div class="rt-form">
							<div class="rt-form-row rt-entry-type-row">
								<div class="rt-control">
									<label>${__("Entry Type")}</label>
									<select id="v-entry-type" class="input-sm"></select>
								</div>
								<div class="rt-control rt-template-row hidden">
									<label>${__("From Template")}</label>
									<div id="rt-journal-template"></div>
								</div>
							</div>
							<div class="rt-form-row">
								<div class="rt-control">
									<label>${__("Date")}</label>
									<input id="rt-voucher-date" type="date" class="input-sm">
								</div>
								<div class="rt-control">
									<label>${__("Amount")}</label>
									<input id="rt-voucher-amount" type="number" step="0.01" class="input-sm">
								</div>
							</div>
							<div class="rt-form-row rt-loan-row hidden">
								<div class="rt-control">
									<label>${__("Principal")}</label>
									<input id="rt-loan-principal" type="number" step="0.01" class="input-sm">
								</div>
								<div class="rt-control">
									<label>${__("Interest")}</label>
									<input id="rt-loan-interest" type="number" step="0.01" class="input-sm">
								</div>
							</div>
							<div class="rt-form-row">
								<div class="rt-control">
									<label>${__("Reference")}</label>
									<input id="rt-voucher-reference" type="text" class="input-sm" placeholder="${__("UTR / cheque / ref")}">
								</div>
								<div class="rt-control rt-mode-field">
									<label>${__("Mode")}</label>
									<select id="rt-voucher-mode" class="input-sm">
										<option value="NEFT">NEFT</option>
										<option value="IMPS">IMPS</option>
										<option value="RTGS">RTGS</option>
										<option value="UPI">UPI</option>
										<option value="Cheque">Cheque</option>
										<option value="Cash">Cash</option>
									</select>
								</div>
							</div>
							<div class="rt-form-row rt-transfer-row hidden">
								<div class="rt-control">
									<label>${__("From Bank Account")}</label>
									<select id="rt-transfer-from-bank" class="input-sm"></select>
								</div>
								<div class="rt-control">
									<label>${__("To Bank Account")}</label>
									<select id="rt-transfer-to-bank" class="input-sm"></select>
								</div>
							</div>
							<div class="rt-form-row rt-party-row">
								<div class="rt-control">
									<label>${__("Party Type")}</label>
									<select id="rt-party-type" class="input-sm">
										<option value="Customer">${__("Customer")}</option>
										<option value="Supplier">${__("Supplier")}</option>
										<option value="Employee">${__("Employee")}</option>
									</select>
								</div>
								<div class="rt-control">
									<label>${__("Party")}</label>
									<div id="rt-party"></div>
								</div>
							</div>
							<div class="rt-form-row rt-account-row hidden">
								<div class="rt-control rt-control-full">
									<label>${__("Counterparty Account")}</label>
									<div id="rt-counterparty-account"></div>
								</div>
							</div>
							<div class="rt-form-row rt-contra-row hidden">
								<div class="rt-control">
									<label>${__("Debit Account")}</label>
									<div id="rt-contra-debit-account"></div>
								</div>
								<div class="rt-control">
									<label>${__("Credit Account")}</label>
									<div id="rt-contra-credit-account"></div>
								</div>
							</div>
							<div class="rt-journal-section hidden">
								<div class="rt-journal-head">
									<div>
										<div class="rt-title">${__("Accounting Entries")}</div>
										<div class="rt-subtitle">${__("Add account, party, debit and credit rows for this Journal Entry")}</div>
									</div>
									<div class="rt-journal-actions">
										<button class="btn btn-default btn-sm" id="rt-add-journal-row" type="button">${__("Add Row")}</button>
										<button class="btn btn-default btn-sm" id="rt-add-journal-multiple" type="button">${__("Add Multiple")}</button>
									</div>
								</div>
								<div class="rt-journal-scroll">
									<table class="rt-journal-table">
										<colgroup>
											<col class="rt-journal-col-no">
											<col class="rt-journal-col-account">
											<col class="rt-journal-col-party-type">
											<col class="rt-journal-col-party">
											<col class="rt-journal-col-amount">
											<col class="rt-journal-col-amount">
											<col class="rt-journal-col-action">
										</colgroup>
										<thead>
											<tr>
												<th>${__("No.")}</th>
												<th>${__("Account")} <span class="reqd">*</span></th>
												<th>${__("Party Type")}</th>
												<th>${__("Party")}</th>
												<th class="rt-align-right">${__("Debit")}</th>
												<th class="rt-align-right">${__("Credit")}</th>
												<th></th>
											</tr>
										</thead>
										<tbody id="rt-journal-accounts"></tbody>
										<tfoot>
											<tr>
												<td colspan="4">${__("Total")}</td>
												<td id="rt-journal-debit-total" class="rt-align-right">0.00</td>
												<td id="rt-journal-credit-total" class="rt-align-right">0.00</td>
												<td></td>
											</tr>
										</tfoot>
									</table>
								</div>
							</div>
							<div class="rt-control">
								<label>${__("Narration")}</label>
								<textarea id="rt-voucher-narration" class="input-sm" rows="3"></textarea>
							</div>
							<div class="rt-panel-footer rt-panel-footer-flat">
								<button class="btn btn-primary btn-sm" id="rt-create-voucher">${__("Create & Reconcile")}</button>
							</div>
						</div>
					</div>

					<div class="rt-panel" data-panel-body="invoice">
						<div class="rt-panel-head">
							<div>
								<div class="rt-title">${__("Match Invoices (FIFO)")}</div>
								<div class="rt-subtitle">${__("Party detected from narration, oldest invoice settled first")}</div>
							</div>
							<input id="rt-invoice-search" type="search" class="input-sm" placeholder="${__("Filter invoice no.")}">
						</div>
						<div class="rt-inv-party">
							<div class="rt-form-row">
								<div class="rt-control">
									<label>${__("Party Type")}</label>
									<select id="rt-inv-party-type" class="input-sm">
										<option value="Customer">${__("Customer")}</option>
										<option value="Supplier">${__("Supplier")}</option>
									</select>
								</div>
								<div class="rt-control">
									<label>${__("Party")}</label>
									<div id="rt-inv-party"></div>
								</div>
							</div>
							<div id="rt-inv-detected" class="rt-inv-detected"></div>
						</div>
						<div id="rt-invoices" class="rt-suggestions"></div>
						<div class="rt-panel-footer rt-inv-footer">
							<div class="rt-inv-totals">
								<div><span>${__("Bank")}</span><strong id="rt-inv-bank">0.00</strong></div>
								<div><span>${__("Allocated")}</span><strong id="rt-inv-allocated">0.00</strong></div>
								<div><span>${__("Advance")}</span><strong id="rt-inv-advance">0.00</strong></div>
							</div>
							<div class="rt-inv-actions">
								<button class="btn btn-default btn-sm" id="rt-inv-fifo" type="button">${__("Apply FIFO")}</button>
								<button class="btn btn-primary btn-sm" id="rt-inv-reconcile" type="button">${__("Reconcile & Update Invoices")}</button>
							</div>
						</div>
					</div>
				</aside>
			</div>
		`);
	}

	cache_elements() {
		this.$company = this.wrapper.find("#rt-company");
		this.$bank_account = this.wrapper.find("#rt-bank-account");
		this.$from_date = this.wrapper.find("#rt-from-date");
		this.$to_date = this.wrapper.find("#rt-to-date");
		this.$status = this.wrapper.find("#rt-status");
		this.$date_sort = this.wrapper.find("#rt-date-sort");
		this.$search = this.wrapper.find("#rt-search");
		this.$statement_closing = this.wrapper.find("#rt-statement-closing");
		this.$transactions = this.wrapper.find("#rt-transactions");
		this.$context = this.wrapper.find("#rt-context");
		this.$invoice_search = this.wrapper.find("#rt-invoice-search");
		this.$invoices = this.wrapper.find("#rt-invoices");
		this.$inv_party_type = this.wrapper.find("#rt-inv-party-type");
		this.$inv_party = this.wrapper.find("#rt-inv-party");
		this.$inv_detected = this.wrapper.find("#rt-inv-detected");
		this.$party_type = this.wrapper.find("#rt-party-type");
		this.$party = this.wrapper.find("#rt-party");
		this.$account = this.wrapper.find("#rt-counterparty-account");
		this.$template = this.wrapper.find("#rt-journal-template");
		this.$entry_type = this.wrapper.find("#v-entry-type");
		this.$voucher_date = this.wrapper.find("#rt-voucher-date");
		this.$voucher_amount = this.wrapper.find("#rt-voucher-amount");
		this.$loan_principal = this.wrapper.find("#rt-loan-principal");
		this.$loan_interest = this.wrapper.find("#rt-loan-interest");
		this.$voucher_reference = this.wrapper.find("#rt-voucher-reference");
		this.$voucher_mode = this.wrapper.find("#rt-voucher-mode");
		this.$voucher_narration = this.wrapper.find("#rt-voucher-narration");
		this.$transfer_from_bank = this.wrapper.find("#rt-transfer-from-bank");
		this.$transfer_to_bank = this.wrapper.find("#rt-transfer-to-bank");
		this.$contra_debit = this.wrapper.find("#rt-contra-debit-account");
		this.$contra_credit = this.wrapper.find("#rt-contra-credit-account");
		this.$journal_accounts = this.wrapper.find("#rt-journal-accounts");
		this.$journal_debit_total = this.wrapper.find("#rt-journal-debit-total");
		this.$journal_credit_total = this.wrapper.find("#rt-journal-credit-total");
	}

	bind_events() {
		this.wrapper.off();
		this.wrapper.on("change", "#rt-company", () => this.on_company_change());
		this.wrapper.on("change", "#rt-bank-account", () => this.on_bank_account_change());
		this.wrapper.on("change", "#rt-from-date, #rt-to-date, #rt-status, #rt-date-sort", () => this.reset_and_fetch());
		this.wrapper.on("input", "#rt-search", this.debounce(() => this.reset_and_fetch(), 300));
		this.wrapper.on("input", "#rt-statement-closing", this.debounce(() => this.fetch_balance_summary(), 250));
		this.wrapper.on("click", "#rt-fetch", () => this.reset_and_fetch());
		this.wrapper.on("click", "#rt-prev", () => this.change_page(-1));
		this.wrapper.on("click", "#rt-next", () => this.change_page(1));
		this.wrapper.on("click", "#rt-auto-selected", () => this.auto_reconcile(true));
		this.wrapper.on("click", ".rt-transaction-row", (event) => this.on_transaction_click(event));
		this.wrapper.on("change", ".rt-row-check", (event) => this.on_row_check(event));
		this.wrapper.on("click", ".rt-tab", (event) => this.switch_panel($(event.currentTarget).data("panel")));
		this.wrapper.on("click", ".rt-action-suggestion", (event) => this.apply_action_suggestion($(event.currentTarget).data("action")));
		this.wrapper.on("click", ".rt-voucher-type", (event) => this.set_voucher_type($(event.currentTarget).data("voucher")));
		this.wrapper.on("change", "#v-entry-type", () => this.on_entry_type_change());
		this.wrapper.on("change", "#rt-party-type", () => this.on_party_type_change());
		this.wrapper.on("click", "#rt-add-journal-row", () => this.add_journal_row());
		this.wrapper.on("click", "#rt-add-journal-multiple", () => this.add_multiple_journal_rows());
		this.wrapper.on("click", ".rt-remove-journal-row", (event) => this.remove_journal_row($(event.currentTarget).data("rowId")));
		this.wrapper.on("change", ".rt-journal-party-type", (event) => this.on_journal_party_type_change($(event.currentTarget).data("rowId")));
		this.wrapper.on("input", ".rt-journal-debit, .rt-journal-credit", () => this.update_journal_totals());
		this.wrapper.on("click", "#rt-create-voucher", () => this.create_voucher());
		this.wrapper.on("input", "#rt-invoice-search", this.debounce(() => this.render_invoice_matches(), 200));
		this.wrapper.on("change", "#rt-inv-party-type", () => this.fetch_invoices({ party_type: this.$inv_party_type.val() }));
		this.wrapper.on("click", ".rt-inv-party-chip", (event) => this.fetch_invoices({
			party_type: this.state.invoice_match?.party_type,
			party: $(event.currentTarget).data("party")
		}));
		this.wrapper.on("click", ".rt-open-invoice-tab", () => this.switch_panel("invoice"));
		this.wrapper.on("click", "#rt-advance-card.has-advance", () => {
			if (this.$status.val() === "advance") return;
			this.$status.val("advance").trigger("change");
		});
		this.wrapper.on("change", ".rt-inv-check", (event) => this.on_invoice_check(event));
		this.wrapper.on("input", ".rt-inv-alloc", (event) => this.on_invoice_allocation_input(event));
		this.wrapper.on("click", "#rt-inv-fifo", () => this.apply_invoice_fifo(false));
		this.wrapper.on("click", "#rt-inv-reconcile", () => this.reconcile_invoices());
		$(document).off("keydown.bank_recon").on("keydown.bank_recon", (event) => this.on_keydown(event));
	}

	set_defaults() {
		this.$from_date.val(this.state.filters.from_date);
		this.$to_date.val(this.state.filters.to_date);
		this.$status.val(this.state.filters.status);
		this.$date_sort.val(this.state.filters.date_sort);
		this.$statement_closing.val(this.state.filters.statement_closing_balance);
		this.$voucher_date.val(this.state.filters.to_date);
	}

	load_companies() {
		frappe.call({
			method: "frappe.client.get_list",
			args: {
				doctype: "Company",
				fields: ["name"],
				order_by: "name asc",
				limit_page_length: 200
			},
			callback: (r) => {
				const companies = r.message || [];
				this.$company.empty();
				companies.forEach((company) => this.$company.append(`<option value="${this.esc(company.name)}">${this.esc(company.name)}</option>`));
				const company = this.state.filters.company || companies[0]?.name || "";
				this.$company.val(company);
				this.state.filters.company = company;
				this.load_bank_accounts();
			}
		});
	}

	load_bank_accounts() {
		const company = this.$company.val();
		this.$bank_account.html(`<option value="">${__("Select bank account")}</option>`);
		if (!company) return;
		frappe.call({
			method: "frappe.client.get_list",
			args: {
				doctype: "Bank Account",
				filters: { company, is_company_account: 1 },
				fields: ["name", "account"],
				order_by: "name asc",
				limit_page_length: 300
			},
			callback: (r) => {
				(r.message || []).forEach((account) => this.$bank_account.append(`<option value="${this.esc(account.name)}">${this.esc(account.name)}</option>`));
				this.populate_transfer_bank_accounts(r.message || []);
				if (this.state.filters.bank_account) {
					this.$bank_account.val(this.state.filters.bank_account);
				}
			}
		});
	}

	populate_transfer_bank_accounts(accounts) {
		const options = [`<option value="">${__("Select bank account")}</option>`]
			.concat((accounts || []).map((account) => `<option value="${this.esc(account.name)}">${this.esc(account.name)}</option>`))
			.join("");
		this.$transfer_from_bank.html(options);
		this.$transfer_to_bank.html(options);
		this.set_transfer_defaults();
	}

	on_company_change() {
		this.state.filters.company = this.$company.val();
		this.state.filters.bank_account = "";
		this.load_bank_accounts();
	}

	on_bank_account_change() {
		this.state.filters.bank_account = this.$bank_account.val();
		this.reset_and_fetch();
	}

	reset_and_fetch() {
		this.sync_filters();
		this.state.pagination.start = 0;
		this.fetch_transactions();
	}

	sync_filters() {
		this.state.filters = {
			company: this.$company.val(),
			bank_account: this.$bank_account.val(),
			from_date: this.$from_date.val(),
			to_date: this.$to_date.val(),
			status: this.$status.val(),
			date_sort: this.$date_sort.val(),
			search: this.$search.val(),
			statement_closing_balance: this.$statement_closing.val()
		};
	}

	refresh() {
		this.fetch_transactions();
		this.fetch_balance_summary();
		if (this.state.selected) {
			this.load_selected_panels();
		}
	}

	fetch_transactions() {
		this.sync_filters();
		if (!this.state.filters.bank_account) {
			this.render_transactions_empty(__("Select a bank account to begin."));
			this.render_balance_summary({});
			return;
		}
		this.$transactions.html(this.skeleton_rows(8));
		frappe.call({
			method: "recon_tool.api.bank_recon.get_bank_transactions",
			args: {
				bank_account: this.state.filters.bank_account,
				from_date: this.state.filters.from_date,
				to_date: this.state.filters.to_date,
				status: this.state.filters.status,
				date_sort: this.state.filters.date_sort,
				search: this.state.filters.search,
				start: this.state.pagination.start,
				page_length: this.state.pagination.page_length
			},
			callback: (r) => {
				const data = r.message || {};
				this.state.transactions = data.transactions || [];
				this.sort_transactions_by_date();
				this.state.pagination.total = data.total || 0;
				this.render_table();
				this.render_summary(data);
				this.fetch_balance_summary();
			}

		});
	}

			sort_transactions_by_date() {
				const order = this.state.filters.date_sort;
				this.state.transactions.sort((a, b) => {
				const date_a = new Date(a.date);
				const date_b = new Date(b.date);
				return order === "asc" ? date_a - date_b : date_b - date_a;
				});
			}	
		

	fetch_balance_summary() {
		this.sync_filters();
		if (!this.state.filters.bank_account) {
			this.render_balance_summary({});
			return;
		}
		frappe.call({
			method: "recon_tool.api.bank_recon.get_balance_summary",
			args: {
				bank_account: this.state.filters.bank_account,
				from_date: this.state.filters.from_date,
				to_date: this.state.filters.to_date,
				statement_closing_balance: this.state.filters.statement_closing_balance
			},
			callback: (r) => this.render_balance_summary(r.message || {})
		});
	}

	render_balance_summary(data) {
		this.state.balances = Object.assign(this.state.balances, data || {});
		const statement = data.statement_closing_balance == null ? flt(this.$statement_closing.val()) : data.statement_closing_balance;
		const difference = data.difference == null && this.$statement_closing.val() !== ""
			? statement - flt(data.erp_closing_balance)
			: data.difference;
		this.wrapper.find("#rt-opening-balance").text(this.money(data.account_opening_balance || 0));
		this.wrapper.find("#rt-statement-balance").text(this.$statement_closing.val() === "" ? __("Enter balance") : this.money(statement));
		this.wrapper.find("#rt-erp-balance").text(this.money(data.erp_closing_balance || 0));
		const $difference = this.wrapper.find("#rt-balance-difference");
		$difference.text(difference == null ? __("Enter balance") : this.money(difference));
		$difference.toggleClass("rt-difference-ok", Math.abs(flt(difference)) < 0.005);
		$difference.toggleClass("rt-difference-alert", Math.abs(flt(difference)) >= 0.005);
	}

	render_summary(data) {
		this.wrapper.find("#rt-bank-total").text(this.money(data.bank_balance));
		this.wrapper.find("#rt-allocated-total").text(this.money(data.allocated_total));
		this.wrapper.find("#rt-unallocated-total").text(this.money(data.unallocated_total));
		this.wrapper.find("#rt-open-count").text(data.unmatched_count || 0);
		this.wrapper.find("#rt-advance-total").text(this.money(data.advance_pending_total || 0));
		this.wrapper.find("#rt-advance-lines").text(
			cint(data.advance_pending_lines) ? __("{0} line(s) · click to list", [cint(data.advance_pending_lines)]) : ""
		);
		this.wrapper.find("#rt-advance-card").toggleClass("has-advance", flt(data.advance_pending_total) > 0);
	}

	render_table() {
		const total = this.state.pagination.total;
		const start = this.state.pagination.start;
		this.wrapper.find("#rt-count").text(__("{0} transactions, showing {1}-{2}", [
			total,
			total ? start + 1 : 0,
			Math.min(start + this.state.pagination.page_length, total)
		]));
		if (!this.state.transactions.length) {
			this.render_transactions_empty(__("No bank transactions match these filters."));
			return;
		}
		const rows = this.state.transactions.map((row) => this.transaction_row(row)).join("");
		this.$transactions.html(`
			<div class="rt-table-scroll">
				<table class="rt-transaction-table">
					<colgroup>
						<col class="rt-col-check">
						<col class="rt-col-date">
						<col class="rt-col-details">
						<col class="rt-col-reference">
						<col class="rt-col-amount">
						<col class="rt-col-status">
						<col class="rt-col-action">
					</colgroup>
					<thead>
						<tr>
							<th class="rt-check-cell"></th>
							<th>${__("Date")}</th>
							<th>${__("Details")}</th>
							<th>${__("Reference")}</th>
							<th class="rt-align-right">${__("Amount")}</th>
							<th>${__("Status")}</th>
							<th>${__("Action")}</th>
						</tr>
					</thead>
					<tbody>${rows}</tbody>
				</table>
			</div>
		`);
	}

	render_transactions() {
		this.render_table();
	}

	render_transactions_empty(message) {
		this.$transactions.html(`<div class="rt-empty">${this.esc(message)}</div>`);
		this.wrapper.find("#rt-count").text(__("No transactions loaded"));
	}

	transaction_row(row) {
		const active = this.state.selected?.name === row.name ? "active" : "";
		const checked = this.state.selected_rows.has(row.name) ? "checked" : "";
		const direction = row.direction === "Receive" ? "credit" : "debit";
		const status = row.is_matched ? __("Reconciled") : __("Open");
		const action = row.is_matched ? __("View") : __("Match");
		return `
			<tr class="rt-transaction-row ${active}" data-name="${this.esc(row.name)}" tabindex="0">
				<td class="rt-check-cell">
					<input type="checkbox" class="rt-row-check" data-name="${this.esc(row.name)}" ${checked}>
				</td>
				<td class="rt-date-cell">${this.esc(row.date || "")}</td>
				<td class="rt-details-cell">
					<div class="rt-main">
						<strong title="${this.esc(row.description || row.name)}">${this.esc(row.description || row.name)}</strong>
						<span title="${this.esc(row.bank_party_name || row.transaction_type || row.name)}">${this.esc(row.bank_party_name || row.transaction_type || row.name)}</span>
					</div>
				</td>
				<td class="rt-reference-cell" title="${this.esc(row.reference_number || row.transaction_id || "-")}">${this.esc(row.reference_number || row.transaction_id || "-")}</td>
				<td class="rt-amount-cell"><span class="rt-amount ${direction}">${this.money(row.amount)}</span></td>
				<td class="rt-status-cell">
					<span class="rt-chip ${row.is_matched ? "rt-chip-green" : "rt-chip-amber"}">${status}</span>
					${this.advance_chip(row)}
				</td>
				<td class="rt-action-cell"><button class="btn btn-xs btn-default rt-row-action" type="button">${action}</button></td>
			</tr>
		`;
	}

	advance_chip(row) {
		if (!(flt(row.advance_pending) > 0)) return "";
		const parties = (row.advance_payments || []).map((adv) => `${adv.party_name || adv.party} (${adv.name})`).join(", ");
		return `<span class="rt-chip rt-chip-blue rt-advance-chip" title="${this.esc(__("Advance not yet set against an invoice: {0}", [parties]))}">
			${__("Advance {0}", [this.money(row.advance_pending)])}
		</span>`;
	}

	on_transaction_click(event) {
		if ($(event.target).is("input")) return;
		const name = $(event.currentTarget).data("name");
		const row = this.state.transactions.find((item) => item.name === name);
		if (!row) return;
		this.state.selected = row;
		this.state.selected_suggestions.clear();
		this.highlight_selected_row();
		this.render_context();
		this.render_voucher_defaults();
		this.load_selected_panels();
	}

	load_selected_panels() {
		const row = this.state.selected;
		if (!row) return;
		const fully = !!row.is_matched;
		const linked = fully || flt(row.allocated_amount) > 0;
		const advance_only = fully && flt(row.advance_pending) > 0;
		// A fully reconciled line has nothing left to match: show what it is matched with instead.
		// If its payment still holds an advance, only the invoice panel stays, to settle new invoices from it.
		this.wrapper.find(".rt-tabs").toggleClass("hidden", fully && !advance_only);
		this.wrapper.find('.rt-tab[data-panel="voucher"]').toggleClass("hidden", advance_only);
		this.wrapper.find("[data-panel-body]").addClass("hidden");
		if (!fully) {
			this.switch_panel(this.state.active_panel || "invoice");
		} else if (advance_only) {
			this.wrapper.find(".rt-tab").removeClass("active");
			this.wrapper.find('.rt-tab[data-panel="invoice"]').addClass("active");
			this.wrapper.find('[data-panel-body="invoice"]').removeClass("hidden");
		}
		this.wrapper.find("#rt-reconciled-panel").toggleClass("hidden", !linked);
		if (linked) {
			this.fetch_reconciled_entries();
		}
		this.fetch_invoices();
	}

	on_row_check(event) {
		event.stopPropagation();
		const name = $(event.currentTarget).data("name");
		if ($(event.currentTarget).is(":checked")) {
			this.state.selected_rows.add(name);
		} else {
			this.state.selected_rows.delete(name);
		}
	}

	render_empty_context() {
		this.$context.html(`
			<div class="rt-context-empty">
				<div class="rt-title">${__("Select a transaction")}</div>
				<p>${__("Choose a bank line to match its invoices, create vouchers, and reconcile from one panel.")}</p>
			</div>
		`);
		this.$invoices.html(`<div class="rt-empty">${__("Select a bank line: the customer or supplier in its narration is detected and their open invoices are listed oldest first.")}</div>`);
	}

	render_context() {
		const row = this.state.selected;
		this.$context.html(`
			<div class="rt-context-top">
				<div>
					<div class="rt-kicker">${row.direction === "Receive" ? __("Money In") : __("Money Out")}</div>
					<div class="rt-context-amount">${this.money(row.amount)}</div>
				</div>
				<div class="rt-context-chips">
					<span class="rt-chip ${row.is_matched ? "rt-chip-green" : "rt-chip-amber"}">${row.is_matched ? __("Reconciled") : __("Open")}</span>
					${this.advance_chip(row)}
				</div>
			</div>
			<div class="rt-context-detail">
				<div><span>${__("Date")}</span><strong>${this.esc(row.date || "")}</strong></div>
				<div><span>${__("Reference")}</span><strong>${this.esc(row.reference_number || row.transaction_id || "-")}</strong></div>
			</div>
			<p title="${this.esc(row.description || "")}">${this.esc(row.description || __("No narration"))}</p>
		`);
	}

	apply_action_suggestion(action) {
		const map = {
			"Internal Transfer": "Payment Entry",
			"Contra Entry": "Journal Entry",
			"Customer Receipt": "Payment Entry",
			"Supplier Payment": "Payment Entry"
		};
		const voucher = map[action] || "Payment Entry";
		this.switch_panel("voucher");
		this.set_voucher_type(voucher);
		if (action === "Internal Transfer") {
			this.$entry_type.val("Internal Transfer");
			this.render_dynamic_controls();
		}
		if (action === "Contra Entry") {
			this.$entry_type.val("Contra Entry");
			this.render_dynamic_controls();
		}
		if (action === "Supplier Payment") {
			this.$party_type.val("Supplier");
			this.render_party_control();
		}
	}

	action_class(action) {
		if (action === "Internal Transfer") return "internal";
		if (action === "Contra Entry") return "contra";
		if (action === "Customer Receipt") return "receipt";
		return "payment";
	}

	set_voucher_type(type) {
		this.state.voucher_type = type;
		this.wrapper.find(".rt-voucher-type").removeClass("active");
		this.wrapper.find(`.rt-voucher-type[data-voucher="${type}"]`).addClass("active");
		this.update_entry_type_options();
		this.render_dynamic_controls();
	}

	render_dynamic_controls() {
		const voucher_type = this.state.voucher_type;
		const entry_type = this.$entry_type.val();
		const uses_internal_transfer = voucher_type === "Payment Entry" && entry_type === "Internal Transfer";
		const uses_journal_grid = voucher_type === "Journal Entry";
		const uses_party = ["Payment Entry", "Sales Invoice", "Purchase Invoice"].includes(voucher_type) && !uses_internal_transfer;
		const uses_account = uses_internal_transfer;
		const uses_template = voucher_type === "Journal Entry" || voucher_type === "Loan";
		this.wrapper.find(".rt-party-row").toggleClass("hidden", !uses_party);
		this.wrapper.find(".rt-account-row").toggleClass("hidden", !uses_account);
		this.wrapper.find(".rt-template-row").toggleClass("hidden", !uses_template);
		this.wrapper.find(".rt-journal-section").toggleClass("hidden", !uses_journal_grid);
		this.wrapper.find(".rt-loan-row").toggleClass("hidden", voucher_type !== "Loan");
		this.wrapper.find(".rt-transfer-row").addClass("hidden");
		this.wrapper.find(".rt-contra-row").addClass("hidden");
		this.wrapper.find(".rt-mode-field").toggleClass("hidden", voucher_type !== "Payment Entry");
		const default_party = voucher_type === "Purchase Invoice" ? "Supplier" : "Customer";
		if (uses_party && this.$party_type.val() !== default_party && voucher_type !== "Payment Entry") {
			this.$party_type.val(default_party);
			this.state.party_type = default_party;
		}
		if (uses_party) {
			this.render_party_control();
		}
		if (uses_account) {
			this.render_account_control();
		}
		if (uses_template) {
			this.render_template_control();
		}
		if (uses_journal_grid) {
			this.ensure_journal_rows();
			this.render_journal_grid();
		}
		this.update_voucher_button_label();
	}

	update_voucher_button_label() {
		let label = __("Create & Reconcile");
		if (this.state.voucher_type === "Payment Entry" && this.$entry_type.val() === "Internal Transfer") {
			label = __("Create Transfer & Reconcile");
		} else if (this.state.voucher_type === "Journal Entry" && this.$entry_type.val() === "Contra Entry") {
			label = __("Create Contra & Reconcile");
		} else if (this.state.voucher_type === "Journal Entry") {
			label = __("Create Journal & Reconcile");
		} else if (this.state.voucher_type === "Loan") {
			label = __("Create Loan & Reconcile");
		}
		this.wrapper.find("#rt-create-voucher").text(label);
	}

	update_entry_type_options() {
		const voucher_type = this.state.voucher_type;
		let options = [];
		if (voucher_type === "Payment Entry") {
			options = ["Receive", "Pay", "Internal Transfer"];
		} else if (voucher_type === "Journal Entry") {
			options = [
				"Journal Entry",
				"Bank Entry",
				"Cash Entry",
				"Credit Card Entry",
				"Debit Note",
				"Credit Note",
				"Contra Entry",
				"Write Off Entry",
				"Opening Entry",
				"Depreciation Entry",
				"Exchange Rate Revaluation",
				"Deferred Revenue",
				"Deferred Expense"
			];
		} else if (voucher_type === "Loan") {
			options = ["Journal Entry"];
		}
		this.$entry_type.empty();
		options.forEach((option) => {
			this.$entry_type.append(`<option value="${this.esc(option)}">${this.esc(__(option))}</option>`);
		});
		if (voucher_type === "Payment Entry" && this.state.selected?.direction === "Pay") {
			this.$entry_type.val("Pay");
		}
		if (!options.length) {
			this.wrapper.find(".rt-entry-type-row").addClass("hidden");
		} else {
			this.wrapper.find(".rt-entry-type-row").removeClass("hidden");
		}
	}

	on_entry_type_change() {
		this.render_dynamic_controls();
	}

	on_party_type_change() {
		this.state.party_type = this.$party_type.val();
		this.render_party_control();
	}

	render_party_control() {
		if (this.party_control) {
			this.party_control.$wrapper.remove();
			this.party_control = null;
		}
		const party_type = this.$party_type.val();
		this.$party.empty();
		if (!party_type) return;
		this.party_control = new frappe.ui.form.ControlLink({
			parent: this.$party.get(0),
			df: {
				fieldtype: "Link",
				fieldname: "rt_party",
				label: __("Party"),
				options: party_type,
				placeholder: __("Select {0}", [__(party_type)]),
				get_query: () => ({
					query: "recon_tool.api.bank_recon.fetch_parties",
					filters: { party_type }
				})
			},
			render_input: true
		});
	}

	render_account_control() {
		if (this.account_control) {
			this.account_control.$wrapper.remove();
			this.account_control = null;
		}
		this.$account.empty();
		this.account_control = new frappe.ui.form.ControlLink({
			parent: this.$account.get(0),
			df: {
				fieldtype: "Link",
				fieldname: "rt_counterparty_account",
				label: __("Counterparty Account"),
				options: "Account",
				placeholder: __("Select counterparty account"),
				get_query: () => ({
					filters: {
						company: this.$company.val(),
						is_group: 0
					}
				})
			},
			render_input: true
		});
	}

	render_template_control() {
		if (this.template_control) {
			this.template_control.$wrapper.remove();
			this.template_control = null;
		}
		this.$template.empty();
		this.template_control = new frappe.ui.form.ControlLink({
			parent: this.$template.get(0),
			df: {
				fieldtype: "Link",
				fieldname: "rt_journal_template",
				label: __("From Template"),
				options: "Journal Entry Template",
				placeholder: __("Select template"),
				get_query: () => ({
					filters: {
						company: this.$company.val()
					}
				}),
				change: () => this.apply_journal_template()
			},
			render_input: true
		});
	}

	ensure_journal_rows() {
		if (this.state.journal_rows.length) return;
		const row = this.state.selected;
		const amount = flt(this.$voucher_amount.val() || row?.amount || 0);
		const bank_gl = row?.bank_gl_account || "";
		const bank_is_debit = row?.direction === "Receive";
		this.state.journal_rows = [];
		this.add_journal_row({
			account: bank_gl,
			debit: bank_is_debit ? amount : 0,
			credit: bank_is_debit ? 0 : amount
		}, false);
		this.add_journal_row({
			debit: bank_is_debit ? 0 : amount,
			credit: bank_is_debit ? amount : 0
		}, false);
	}

	add_journal_row(values = {}, render = true) {
		if (render) {
			this.state.journal_rows = this.collect_journal_rows();
		}
		this.state.journal_row_index += 1;
		this.state.journal_rows.push(Object.assign({
			id: `jr-${this.state.journal_row_index}`,
			account: "",
			party_type: "",
			party: "",
			debit: 0,
			credit: 0
		}, values));
		if (render) {
			this.render_journal_grid();
		}
	}

	add_multiple_journal_rows() {
		this.state.journal_rows = this.collect_journal_rows();
		for (let i = 0; i < 3; i += 1) {
			this.add_journal_row({}, false);
		}
		this.render_journal_grid();
	}

	remove_journal_row(row_id) {
		this.state.journal_rows = this.collect_journal_rows().filter((row) => row.id !== row_id);
		this.render_journal_grid();
	}

	render_journal_grid() {
		this.destroy_journal_controls();
		const rows = this.state.journal_rows.length ? this.state.journal_rows : [];
		this.$journal_accounts.html(rows.map((row, index) => this.journal_row_html(row, index)).join(""));
		rows.forEach((row) => {
			this.render_journal_account_control(row);
			this.render_journal_party_control(row);
		});
		this.update_journal_totals();
	}

	journal_row_html(row, index) {
		return `
			<tr class="rt-journal-row" data-row-id="${this.esc(row.id)}">
				<td class="rt-journal-no">${index + 1}</td>
				<td><div id="rt-journal-account-${this.esc(row.id)}"></div></td>
				<td>
					<select class="input-sm rt-journal-party-type" data-row-id="${this.esc(row.id)}">
						<option value=""></option>
						<option value="Customer" ${row.party_type === "Customer" ? "selected" : ""}>${__("Customer")}</option>
						<option value="Supplier" ${row.party_type === "Supplier" ? "selected" : ""}>${__("Supplier")}</option>
						<option value="Employee" ${row.party_type === "Employee" ? "selected" : ""}>${__("Employee")}</option>
						<option value="Shareholder" ${row.party_type === "Shareholder" ? "selected" : ""}>${__("Shareholder")}</option>
					</select>
				</td>
				<td><div id="rt-journal-party-${this.esc(row.id)}"></div></td>
				<td><input class="input-sm rt-journal-debit text-right" data-row-id="${this.esc(row.id)}" type="number" step="0.01" value="${flt(row.debit) || ""}"></td>
				<td><input class="input-sm rt-journal-credit text-right" data-row-id="${this.esc(row.id)}" type="number" step="0.01" value="${flt(row.credit) || ""}"></td>
				<td><button class="btn btn-xs btn-default rt-remove-journal-row" data-row-id="${this.esc(row.id)}" type="button" title="${__("Remove")}">&times;</button></td>
			</tr>
		`;
	}

	render_journal_account_control(row) {
    const parent = this.wrapper.find(`#rt-journal-account-${row.id}`).get(0);
    if (!parent) return;
    const control = new frappe.ui.form.ControlLink({
        parent,
        df: {
            fieldtype: "Link",
            fieldname: `rt_journal_account_${row.id}`,
            label: __("Account"),
            options: "Account",
            placeholder: __("Select account"),
            onchange: () => this.on_journal_account_change(row.id),   // ← NEW
            get_query: () => ({
                filters: {
                    company: this.$company.val(),
                    is_group: 0
                }
            })
        },
        render_input: true
    });
    control.set_value(row.account || "");
    this.journal_account_controls[row.id] = control;
}

// entirely new function, absent in Document 5:
render_journal_account_control(row) {
		const parent = this.wrapper.find(`#rt-journal-account-${row.id}`).get(0);
		if (!parent) return;
		const control = new frappe.ui.form.ControlLink({
			parent,
			df: {
				fieldtype: "Link",
				fieldname: `rt_journal_account_${row.id}`,
				label: __("Account"),
				options: "Account",
				placeholder: __("Select account"),
				get_query: () => ({
					filters: {
						company: this.$company.val(),
						is_group: 0
					}
				})
			},
			render_input: true
		});
		control.set_value(row.account || "");
		this.journal_account_controls[row.id] = control;
	}
	render_journal_party_control(row) {
		const parent = this.wrapper.find(`#rt-journal-party-${row.id}`).get(0);
		if (!parent) return;
		const party_type = this.wrapper.find(`.rt-journal-party-type[data-row-id="${row.id}"]`).val();
		const control = new frappe.ui.form.ControlLink({
			parent,
			df: {
				fieldtype: "Link",
				fieldname: `rt_journal_party_${row.id}`,
				label: __("Party"),
				options: party_type || "Customer",
				placeholder: party_type ? __("Select {0}", [__(party_type)]) : __("Select party"),
				read_only: !party_type,
				get_query: () => ({
					query: "recon_tool.api.bank_recon.fetch_parties",
					filters: { party_type }
				})
			},
			render_input: true
		});
		control.set_value(party_type ? row.party || "" : "");
		this.journal_party_controls[row.id] = control;
	}

	destroy_journal_controls() {
		Object.values(this.journal_account_controls).forEach((control) => control?.$wrapper?.remove());
		Object.values(this.journal_party_controls).forEach((control) => control?.$wrapper?.remove());
		this.journal_account_controls = {};
		this.journal_party_controls = {};
	}

	on_journal_party_type_change(row_id) {
		this.state.journal_rows = this.collect_journal_rows();
		const row = this.state.journal_rows.find((item) => item.id === row_id);
		if (row) {
			row.party = "";
		}
		this.render_journal_grid();
	}

	collect_journal_rows() {
		return this.state.journal_rows.map((row) => {
			const $row = this.wrapper.find(`.rt-journal-row[data-row-id="${row.id}"]`);
			return {
				id: row.id,
				account: this.journal_account_controls[row.id]?.get_value() || row.account || "",
				party_type: $row.find(".rt-journal-party-type").val() || "",
				party: this.journal_party_controls[row.id]?.get_value() || "",
				debit: flt($row.find(".rt-journal-debit").val()),
				credit: flt($row.find(".rt-journal-credit").val())
			};
		});
	}

	update_journal_totals() {
		const rows = this.collect_journal_rows();
		const debit = rows.reduce((total, row) => total + flt(row.debit), 0);
		const credit = rows.reduce((total, row) => total + flt(row.credit), 0);
		this.$journal_debit_total.text(this.money(debit));
		this.$journal_credit_total.text(this.money(credit));
		this.$journal_debit_total.toggleClass("rt-total-mismatch", flt(debit, 2) !== flt(credit, 2));
		this.$journal_credit_total.toggleClass("rt-total-mismatch", flt(debit, 2) !== flt(credit, 2));
	}

	apply_journal_template() {
		if (this.state.voucher_type !== "Journal Entry" || !this.template_control) return;
		const template = this.template_control.get_value();
		if (!template) return;
		frappe.call({
			method: "frappe.client.get",
			args: {
				doctype: "Journal Entry Template",
				name: template
			},
			callback: (r) => {
				const template_doc = r.message || {};
				const rows = (template_doc.accounts || []).filter((account) => account.account);
				if (!rows.length) return;
				const amount = flt(this.$voucher_amount.val() || this.state.selected?.amount || 0);
				const bank_gl = this.state.selected?.bank_gl_account || "";
				const bank_is_debit = this.state.selected?.direction === "Receive";
				const counterparty_account = rows.find((account) => account.account !== bank_gl)?.account;
				this.state.journal_rows = [];
				rows.forEach((account) => {
					const is_bank = account.account === bank_gl;
					const is_counterparty = account.account === counterparty_account;
					this.add_journal_row({
						account: account.account,
						party_type: account.party_type || "",
						party: account.party || "",
						debit: is_bank && bank_is_debit ? amount : (is_counterparty && !bank_is_debit ? amount : 0),
						credit: is_bank && !bank_is_debit ? amount : (is_counterparty && bank_is_debit ? amount : 0)
					}, false);
				});
				this.render_journal_grid();
			}
		});
	}

	render_contra_controls() {
		if (this.contra_debit_control) {
			this.contra_debit_control.$wrapper.remove();
			this.contra_debit_control = null;
		}
		if (this.contra_credit_control) {
			this.contra_credit_control.$wrapper.remove();
			this.contra_credit_control = null;
		}
		this.$contra_debit.empty();
		this.$contra_credit.empty();
		const query = () => ({
			filters: {
				company: this.$company.val(),
				is_group: 0
			}
		});
		this.contra_debit_control = new frappe.ui.form.ControlLink({
			parent: this.$contra_debit.get(0),
			df: {
				fieldtype: "Link",
				fieldname: "rt_contra_debit_account",
				label: __("Debit Account"),
				options: "Account",
				placeholder: __("Select debit account"),
				get_query: query
			},
			render_input: true
		});
		this.contra_credit_control = new frappe.ui.form.ControlLink({
			parent: this.$contra_credit.get(0),
			df: {
				fieldtype: "Link",
				fieldname: "rt_contra_credit_account",
				label: __("Credit Account"),
				options: "Account",
				placeholder: __("Select credit account"),
				get_query: query
			},
			render_input: true
		});
	}

	set_transfer_defaults() {
		const row = this.state.selected;
		const bank_account = this.$bank_account.val();
		if (!row || !bank_account || !this.$transfer_from_bank.length) return;
		if (row.direction === "Pay") {
			this.$transfer_from_bank.val(bank_account);
			if (this.$transfer_to_bank.val() === bank_account) {
				this.$transfer_to_bank.val("");
			}
		} else {
			this.$transfer_to_bank.val(bank_account);
			if (this.$transfer_from_bank.val() === bank_account) {
				this.$transfer_from_bank.val("");
			}
		}
	}

	set_contra_defaults() {
		const row = this.state.selected;
		if (!row || !this.contra_debit_control || !this.contra_credit_control) return;
		const bank_gl = row.bank_gl_account || "";
		if (!bank_gl) return;
		if (row.direction === "Receive") {
			this.contra_debit_control.set_value(bank_gl);
		} else {
			this.contra_credit_control.set_value(bank_gl);
		}
	}

	render_voucher_defaults() {
		const row = this.state.selected;
		if (!row) return;
		this.$voucher_date.val(row.date);
		this.$voucher_amount.val(row.amount);
		this.$loan_principal.val("");
		this.$loan_interest.val("");
		this.$voucher_reference.val(row.reference_number || row.transaction_id || "");
		this.$voucher_narration.val(row.description || "");
		if (row.direction === "Pay") {
			this.$party_type.val("Supplier");
		} else {
			this.$party_type.val("Customer");
		}
		this.state.journal_rows = [];
		this.update_entry_type_options();
		this.render_dynamic_controls();
	}

	create_voucher() {
		if (!this.state.selected) {
			frappe.show_alert({ message: __("Select a transaction first."), indicator: "orange" });
			return;
		}
		const voucher_type = this.state.voucher_type;
		const entry_type = this.$entry_type.val();
		const party = this.party_control ? this.party_control.get_value() : "";
		const account = this.account_control ? this.account_control.get_value() : "";
		const journal_template = this.template_control ? this.template_control.get_value() : "";
		const journal_accounts = voucher_type === "Journal Entry" ? this.collect_journal_rows() : [];
		const needs_party = ["Payment Entry", "Sales Invoice", "Purchase Invoice"].includes(voucher_type) && entry_type !== "Internal Transfer";
		if (needs_party && !party) {
			frappe.show_alert({ message: __("Select a party."), indicator: "orange" });
			return;
		}
		if (voucher_type === "Loan" && !journal_template) {
			frappe.show_alert({ message: __("Select a template."), indicator: "orange" });
			return;
		}
		if (entry_type === "Internal Transfer" && !account) {
			frappe.show_alert({ message: __("Select a counterparty account."), indicator: "orange" });
			return;
		}
		if (voucher_type === "Journal Entry" && !this.validate_journal_accounts(journal_accounts)) {
			return;
		}
		frappe.call({
			method: "recon_tool.api.bank_recon.create_voucher",
			args: {
				voucher_type,
				entry_type,
				bank_account: this.$bank_account.val(),
				amount: this.$voucher_amount.val(),
				date: this.$voucher_date.val(),
				party_type: this.$party_type.val(),
				party,
				mode: this.$voucher_mode.val(),
				narration: this.$voucher_narration.val(),
				reference_number: this.$voucher_reference.val(),
				counterparty_account: account,
				journal_template,
				journal_accounts: JSON.stringify(journal_accounts),
				principal_amount: this.$loan_principal.val(),
				interest_amount: this.$loan_interest.val(),
				bank_transaction: this.state.selected.name
			},
			freeze: true,
			freeze_message: __("Creating voucher..."),
			callback: (r) => {
				frappe.show_alert({
					message: r.message?.used_existing_payment
						? __("{0} was already booked for this payment; reconciled with it instead of creating a new one.", [r.message.name])
						: __("{0} created and reconciled.", [r.message?.name || __("Voucher")]),
					indicator: "green"
				}, 8);
				this.fetch_transactions();
				this.reload_selected_transaction(this.state.selected?.name);
			}
		});
	}

	validate_journal_accounts(rows) {
		const usable = rows.filter((row) => row.account || flt(row.debit) || flt(row.credit));
		if (usable.length < 2) {
			frappe.show_alert({ message: __("Add at least two accounting rows."), indicator: "orange" });
			return false;
		}
		if (usable.some((row) => !row.account)) {
			frappe.show_alert({ message: __("Select an account in every accounting row."), indicator: "orange" });
			return false;
		}
		if (usable.some((row) => flt(row.debit) && flt(row.credit))) {
			frappe.show_alert({ message: __("A row cannot have both Debit and Credit."), indicator: "orange" });
			return false;
		}
		const debit = usable.reduce((total, row) => total + flt(row.debit), 0);
		const credit = usable.reduce((total, row) => total + flt(row.credit), 0);
		if (flt(debit, 2) !== flt(credit, 2) || debit <= 0) {
			frappe.show_alert({ message: __("Debit and Credit totals must match."), indicator: "orange" });
			return false;
		}
		return true;
	}

	create_internal_transfer() {
		const from_bank = this.$transfer_from_bank.val();
		const to_bank = this.$transfer_to_bank.val();
		if (!from_bank || !to_bank) {
			frappe.show_alert({ message: __("Select both From and To Bank Account."), indicator: "orange" });
			return;
		}
		if (from_bank === to_bank) {
			frappe.show_alert({ message: __("From and To Bank Account cannot be the same."), indicator: "orange" });
			return;
		}
		frappe.call({
			method: "recon_tool.api.bank_recon.create_internal_transfer",
			args: {
				bank_transaction: this.state.selected.name,
				from_bank_account: from_bank,
				to_bank_account: to_bank,
				amount: this.$voucher_amount.val(),
				date: this.$voucher_date.val(),
				reference_number: this.$voucher_reference.val(),
				mode: this.$voucher_mode.val(),
				remarks: this.$voucher_narration.val()
			},
			freeze: true,
			freeze_message: __("Creating internal transfer..."),
			callback: (r) => {
				frappe.show_alert({ message: __("Internal Transfer {0} created and reconciled.", [r.message?.name]), indicator: "green" });
				this.fetch_transactions();
				this.switch_panel("invoice");
			}
		});
	}

	create_contra_entry() {
		const debit_account = this.contra_debit_control ? this.contra_debit_control.get_value() : "";
		const credit_account = this.contra_credit_control ? this.contra_credit_control.get_value() : "";
		if (!debit_account || !credit_account) {
			frappe.show_alert({ message: __("Select both Debit and Credit Account."), indicator: "orange" });
			return;
		}
		if (debit_account === credit_account) {
			frappe.show_alert({ message: __("Debit and Credit Account cannot be the same."), indicator: "orange" });
			return;
		}
		frappe.call({
			method: "recon_tool.api.bank_recon.create_contra_entry",
			args: {
				bank_transaction: this.state.selected.name,
				debit_account,
				credit_account,
				amount: this.$voucher_amount.val(),
				date: this.$voucher_date.val(),
				reference_number: this.$voucher_reference.val(),
				remark: this.$voucher_narration.val()
			},
			freeze: true,
			freeze_message: __("Creating contra entry..."),
			callback: (r) => {
				frappe.show_alert({ message: __("Contra Entry {0} created and reconciled.", [r.message?.name]), indicator: "green" });
				this.fetch_transactions();
				this.switch_panel("invoice");
			}
		});
	}

	// ---- Match Invoices (party from narration, FIFO settlement) ----

	fetch_invoices(opts = {}) {
		const txn = this.state.selected;
		if (!txn) return;
		const request = ++this.state.invoice_request;
		if (this.state.invoice_match?.bank_transaction !== txn.name) {
			this.$invoice_search.val("");
		}
		// Drop the previous answer at once so nothing can be reconciled against stale data.
		this.state.invoice_match = null;
		this.$inv_detected.empty();
		this.update_invoice_totals();
		this.render_invoice_hint();
		const advance_mode = txn.is_matched && flt(txn.advance_pending) > 0;
		if (txn.is_matched && !advance_mode) {
			this.$invoices.html(`<div class="rt-empty">${__("This bank line is already reconciled.")}</div>`);
			return;
		}
		this.$invoices.html(this.skeleton_rows(4));
		frappe.call({
			method: advance_mode ? "recon_tool.api.bank_recon.get_advance_matches" : "recon_tool.api.bank_recon.get_invoice_matches",
			args: advance_mode ? { bank_transaction: txn.name } : {
				bank_transaction: txn.name,
				party_type: opts.party_type || null,
				party: opts.party || null
			},
			callback: (r) => {
				// Ignore late answers for a bank line that is no longer selected.
				if (request !== this.state.invoice_request || this.state.selected?.name !== txn.name) return;
				const data = r.message || {};
				(data.invoices || []).forEach((row) => {
					row.checked = flt(row.fifo_allocation) > 0;
					row.allocation = flt(row.fifo_allocation);
				});
				this.state.invoice_match = data;
				const locked = data.mode === "advance";
				this.$inv_party_type.val(data.party_type || "Customer").prop("disabled", locked);
				this.render_invoice_party_control(data.party_type, data.party);
				this.inv_party_control?.$input?.prop("disabled", locked);
				this.render_detected_parties();
				this.render_invoice_matches();
				this.render_invoice_hint();
			},
			error: () => {
				if (request !== this.state.invoice_request) return;
				this.$invoices.html(`<div class="rt-empty">${__("Could not load invoices.")}</div>`);
			}
		});
	}

	render_invoice_party_control(party_type, party) {
		if (this.inv_party_control) {
			this.inv_party_control.$wrapper.remove();
			this.inv_party_control = null;
		}
		this.$inv_party.empty();
		if (!party_type) return;
		this.inv_party_control = new frappe.ui.form.ControlLink({
			parent: this.$inv_party.get(0),
			df: {
				fieldtype: "Link",
				fieldname: "rt_inv_party",
				label: __("Party"),
				options: party_type,
				placeholder: __("Select {0}", [__(party_type)]),
				get_query: () => ({
					query: "recon_tool.api.bank_recon.fetch_parties",
					filters: { party_type }
				}),
				change: () => {
					const value = this.inv_party_control?.get_value();
					const data = this.state.invoice_match;
					if (!data || value === data.party) return;
					if (value) {
						this.fetch_invoices({ party_type, party: value });
					} else {
						Object.assign(data, { party: null, party_name: null, invoices: [] });
						this.render_detected_parties();
						this.render_invoice_matches();
						this.render_invoice_hint();
					}
				}
			},
			render_input: true
		});
		this.inv_party_control.set_value(party || "");
	}

	render_detected_parties() {
		const data = this.state.invoice_match || {};
		const detected = data.detected_parties || [];
		const notes = [];
		if (data.is_reverse_direction) {
			notes.push(`<div class="rt-inv-note warn">${__("This bank line is money {0}; {1} cannot be settled from it.", [
				data.direction === "Receive" ? __("in") : __("out"),
				__(data.invoice_doctype)
			])}</div>`);
		}
		if (cint(data.excluded_currency_count)) {
			notes.push(`<div class="rt-inv-note">${__("{0} invoice(s) in another currency are hidden.", [cint(data.excluded_currency_count)])}</div>`);
		}
		notes.push(...this.advance_notes(data));
		if (data.mode === "advance") {
			this.$inv_detected.html(notes.join(""));
			return;
		}
		if (!detected.length) {
			this.$inv_detected.html(`
				<div class="rt-inv-note">${__("No {0} name found in the narration. Pick the party above.", [__(data.party_type || "party")])}</div>
				${notes.join("")}
			`);
			return;
		}
		if (!data.party) {
			notes.unshift(`<div class="rt-inv-note warn">${__("No confident match. Check the names below and pick the right party.")}</div>`);
		}
		const chips = detected.map((row) => `
			<button type="button" class="rt-inv-party-chip ${row.party === data.party ? "active" : ""}" data-party="${this.esc(row.party)}"
				title="${this.esc(row.reason)}">
				${this.esc(row.party_name || row.party)}
				<span>${cint(row.score)}%</span>
				<small>${__("{0} open", [cint(row.open_count)])}</small>
			</button>
		`).join("");
		this.$inv_detected.html(`
			<div class="rt-inv-detected-label">${__("Found in narration")}</div>
			<div class="rt-inv-party-chips">${chips}</div>
			${notes.join("")}
		`);
	}

	advance_notes(data) {
		const notes = [];
		const existing = data.existing_payment;
		if (data.mode === "advance") {
			notes.push(`<div class="rt-inv-note info">${__("This line is reconciled with {0}, which still has {1} advance for {2}. Allocate it to new invoices below; the bank line stays reconciled.", [
				this.doc_link("Payment Entry", data.payment_entry),
				`<b>${this.money(data.amount)}</b>`,
				`<b>${this.esc(data.party_name || data.party)}</b>`
			])}</div>`);
		} else if (existing) {
			notes.push(`<div class="rt-inv-note info">${__("{0} ({1}, {2} unallocated) was already booked for this payment. It will be used and reconciled with this line; no new Payment Entry is created.", [
				this.doc_link("Payment Entry", existing.name),
				this.money(existing.bank_amount),
				`<b>${this.money(existing.unallocated_amount)}</b>`
			])}</div>`);
		}
		const others = data.party_advances || [];
		if (others.length) {
			const total = others.reduce((sum, row) => sum + flt(row.unallocated_amount), 0);
			const list = others.map((row) => `${this.doc_link("Payment Entry", row.name)} ${this.money(row.unallocated_amount)}${row.bank_transaction ? ` (${this.esc(row.bank_transaction)})` : ""}`).join(", ");
			notes.push(`<div class="rt-inv-note">${__("{0} also has {1} in other advances: {2}", [
				this.esc(data.party_name || data.party), this.money(total), list
			])}</div>`);
		}
		return notes;
	}

	invoice_pool() {
		// Money the ticked invoices can be paid from: an already-booked payment only has its unallocated part.
		const data = this.state.invoice_match || {};
		return flt(data.existing_payment ? data.existing_payment.unallocated_amount : data.amount, 2);
	}

	render_invoice_matches() {
		const data = this.state.invoice_match;
		if (!data) return;
		const invoices = data.invoices || [];
		if (!data.party) {
			this.$invoices.html(`<div class="rt-empty">${__("Select a party to see open invoices.")}</div>`);
			this.update_invoice_totals();
			return;
		}
		if (!invoices.length) {
			const hint = data.mode === "advance"
				? __("{0} has no open {1} yet. Create the invoice; with Allocate Advances Automatically ticked it is paid from this advance on submit, or come back here to allocate it.", [
					this.esc(data.party_name || data.party), __(data.invoice_doctype)])
				: data.existing_payment
					? __("{0} has no open {1}. Reconcile to link this line with the existing payment; it stays as an advance.", [
						this.esc(data.party_name || data.party), __(data.invoice_doctype)])
					: __("{0} has no open {1}. Use Create Voucher to book an advance.", [
						this.esc(data.party_name || data.party), __(data.invoice_doctype)]);
			this.$invoices.html(`<div class="rt-empty">${hint}</div>`);
			this.update_invoice_totals();
			return;
		}
		const term = (this.$invoice_search.val() || "").trim().toLowerCase();
		const rows = invoices
			.map((row, index) => ({ row, index }))
			.filter(({ row }) => !term || row.name.toLowerCase().includes(term));
		const hidden = term ? invoices.filter((row) => row.checked && flt(row.allocation) > 0 && !row.name.toLowerCase().includes(term)).length : 0;
		this.$invoices.html(`
			<div class="rt-inv-table-wrap">
				<table class="rt-inv-table">
					<thead>
						<tr>
							<th></th>
							<th>${__("Invoice")}</th>
							<th class="rt-align-right">${__("Outstanding")}</th>
							<th class="rt-align-right">${__("Allocate")}</th>
							<th>${__("After")}</th>
						</tr>
					</thead>
					<tbody>
						${rows.map(({ row, index }) => this.invoice_match_row(row, index)).join("")}
					</tbody>
				</table>
			</div>
			${rows.length ? "" : `<div class="rt-empty">${__("No invoice matches this filter.")}</div>`}
			${hidden ? `<div class="rt-inv-note">${__("{0} ticked invoice(s) are hidden by the filter but still included.", [hidden])}</div>` : ""}
		`);
		this.update_invoice_totals();
	}

	invoice_match_row(row, index) {
		const status_after = this.invoice_status_after(row);
		const overdue = row.due_date && row.due_date < frappe.datetime.get_today();
		return `
			<tr class="rt-inv-row ${row.checked ? "selected" : ""}" data-index="${index}">
				<td><input type="checkbox" class="rt-inv-check" data-index="${index}" ${row.checked ? "checked" : ""}></td>
				<td>
					<a href="/app/${frappe.router.slug(row.doctype)}/${encodeURIComponent(row.name)}" target="_blank" rel="noopener">${this.esc(row.name)}</a>
					<small>${this.esc(frappe.datetime.str_to_user(row.posting_date))}
						${row.due_date ? ` · <span class="${overdue ? "rt-overdue" : ""}">${__("Due")} ${this.esc(frappe.datetime.str_to_user(row.due_date))}</span>` : ""}
					</small>
				</td>
				<td class="rt-align-right">
					${this.money(row.outstanding_amount)}
					<small>${__("of {0}", [this.money(row.rounded_total || row.grand_total)])}</small>
				</td>
				<td class="rt-align-right">
					<input type="number" step="0.01" min="0" class="input-sm rt-inv-alloc" data-index="${index}"
						value="${row.checked ? flt(row.allocation, 2) : ""}" ${row.checked ? "" : "disabled"}>
				</td>
				<td><span class="rt-chip ${this.invoice_status_class(status_after)}" data-status-index="${index}">${__(status_after)}</span></td>
			</tr>
		`;
	}

	invoice_status_after(row) {
		const allocation = row.checked ? flt(row.allocation) : 0;
		if (allocation <= 0) return row.status;
		if (flt(row.outstanding_amount - allocation, 2) <= 0) return "Paid";
		// ERPNext keeps a part-paid invoice in "Overdue" once its due date has passed.
		return row.due_date && row.due_date < frappe.datetime.get_today() ? "Partly Paid · Overdue" : "Partly Paid";
	}

	invoice_status_class(status) {
		if (["Paid", "Reconciled", "Submitted"].includes(status)) return "rt-chip-green";
		if (String(status).startsWith("Partly Paid")) return "rt-chip-blue";
		return "rt-chip-amber";
	}

	on_invoice_check(event) {
		const data = this.state.invoice_match;
		const row = data?.invoices?.[cint($(event.currentTarget).data("index"))];
		if (!row) return;
		row.checked = $(event.currentTarget).is(":checked");
		if (row.checked) {
			// Give the newly ticked invoice only what is still unallocated; typed amounts stay.
			const used = this.selected_invoice_allocations()
				.filter((item) => item.row !== row)
				.reduce((sum, item) => sum + item.allocated_amount, 0);
			row.allocation = flt(Math.min(flt(row.outstanding_amount), Math.max(this.invoice_pool() - used, 0)), 2);
		} else {
			row.allocation = 0;
		}
		this.render_invoice_matches();
	}

	apply_invoice_fifo(keep_selection = false) {
		const data = this.state.invoice_match;
		if (!data) return;
		let remaining = this.invoice_pool();
		(data.invoices || []).forEach((row) => {
			if (!keep_selection) row.checked = true;
			if (!row.checked) {
				row.allocation = 0;
				return;
			}
			row.allocation = flt(Math.min(flt(row.outstanding_amount), Math.max(remaining, 0)), 2);
			remaining = flt(remaining - row.allocation, 2);
			if (!keep_selection && row.allocation <= 0) row.checked = false;
		});
		this.render_invoice_matches();
	}

	on_invoice_allocation_input(event) {
		const invoices = this.state.invoice_match?.invoices || [];
		const $input = $(event.currentTarget);
		const index = cint($input.data("index"));
		const row = invoices[index];
		if (!row) return;
		row.allocation = flt($input.val());
		const status = this.invoice_status_after(row);
		this.wrapper.find(`[data-status-index="${index}"]`)
			.text(__(status))
			.removeClass("rt-chip-green rt-chip-blue rt-chip-amber")
			.addClass(this.invoice_status_class(status));
		$input.toggleClass("rt-input-error", row.allocation < 0 || flt(row.allocation, 2) > flt(row.outstanding_amount, 2));
		this.update_invoice_totals();
	}

	selected_invoice_allocations() {
		return (this.state.invoice_match?.invoices || [])
			.filter((row) => row.checked && flt(row.allocation) > 0)
			.map((row) => ({ name: row.name, allocated_amount: flt(row.allocation, 2), row }));
	}

	update_invoice_totals() {
		const data = this.state.invoice_match;
		const bank = flt(data?.amount || 0);
		const allocated = this.selected_invoice_allocations().reduce((sum, item) => sum + item.allocated_amount, 0);
		const advance = flt(this.invoice_pool() - allocated, 2);
		this.wrapper.find("#rt-inv-bank").text(this.money(bank));
		this.wrapper.find("#rt-inv-allocated").text(this.money(allocated));
		this.wrapper.find("#rt-inv-advance")
			.text(this.money(advance))
			.toggleClass("rt-difference-alert", advance < 0);
		const link_only = !!data?.existing_payment;
		this.wrapper.find("#rt-inv-reconcile")
			.text(data?.mode === "advance" ? __("Allocate Advance") : __("Reconcile & Update Invoices"))
			.prop("disabled", (!allocated && !link_only) || advance < 0 || !!data?.is_reverse_direction);
	}

	render_invoice_hint() {
		this.$context.find(".rt-inv-hint").remove();
		const data = this.state.invoice_match;
		if (!data?.party || !(data.invoices || []).length || data.is_reverse_direction) return;
		const detected = (data.detected_parties || []).find((row) => row.party === data.party);
		if (!detected) return;
		this.$context.append(`
			<button type="button" class="rt-inv-hint rt-open-invoice-tab">
				${__("{0} found in narration · {1} open invoice(s)", [this.esc(data.party_name || data.party), (data.invoices || []).length])}
				<span>${__("Match FIFO")} &rarr;</span>
			</button>
		`);
	}

	reconcile_invoices() {
		const data = this.state.invoice_match;
		const txn = this.state.selected;
		if (!data || !txn || data.bank_transaction !== txn.name) {
			frappe.show_alert({ message: __("Invoices are still loading for this bank line."), indicator: "orange" });
			return;
		}
		if (!data.party) {
			frappe.show_alert({ message: __("Select a party first."), indicator: "orange" });
			return;
		}
		const allocations = this.selected_invoice_allocations();
		const existing = data.existing_payment;
		const advance_mode = data.mode === "advance";
		if (!allocations.length && !existing) {
			frappe.show_alert({ message: __("Tick at least one invoice with an amount."), indicator: "orange" });
			return;
		}
		const over = allocations.find((item) => item.allocated_amount > flt(item.row.outstanding_amount, 2));
		if (over) {
			frappe.show_alert({ message: __("Allocation for {0} is more than its outstanding.", [over.name]), indicator: "orange" });
			return;
		}
		const allocated = allocations.reduce((sum, item) => sum + item.allocated_amount, 0);
		const advance = flt(this.invoice_pool() - allocated, 2);
		if (advance < 0) {
			frappe.show_alert({ message: __("Allocated total is more than the amount available."), indicator: "orange" });
			return;
		}
		const lines = allocations.map((item) =>
			`<li>${this.esc(item.name)}: ${this.money(item.allocated_amount)} &rarr; <b>${__(this.invoice_status_after(item.row))}</b></li>`
		).join("");
		const party = `<b>${this.esc(data.party_name || data.party)}</b>`;
		const intro = advance_mode
			? __("The advance on {0} will be allocated to these invoices. The bank line stays reconciled.", [this.esc(data.payment_entry)])
			: existing
				? __("The existing Payment Entry {0} for {1} will be used and reconciled with this bank line. No new payment is created.", [this.esc(existing.name), party])
				: __("A Payment Entry of {0} for {1} will be created and reconciled with this bank line.", [this.money(data.amount), party]);
		const allocation_rows = JSON.stringify(allocations.map(({ name, allocated_amount }) => ({ name, allocated_amount })));
		const message = `
			<p>${intro}</p>
			${lines ? `<ul>${lines}</ul>` : ""}
			${advance > 0 ? `<p>${__("{0} stays as an unallocated advance for this party. It shows as Advance Pending on this bank line.", [this.money(advance)])}</p>` : ""}
		`;
		frappe.confirm(message, () => {
			frappe.call({
				method: advance_mode ? "recon_tool.api.bank_recon.allocate_advance" : "recon_tool.api.bank_recon.reconcile_with_invoices",
				args: advance_mode ? {
					bank_transaction: txn.name,
					payment_entry: data.payment_entry,
					allocations: allocation_rows
				} : {
					bank_transaction: txn.name,
					party_type: data.party_type,
					party: data.party,
					allocations: allocation_rows,
					mode_of_payment: null,
					payment_entry: existing?.name || null
				},
				freeze: true,
				freeze_message: advance_mode ? __("Allocating advance...") : __("Reconciling..."),
				callback: (r) => {
					const result = r.message || {};
					const statuses = (result.invoices || []).map((inv) => `${inv.name}: ${__(inv.status)}`).join(", ");
					const done = advance_mode
						? __("Advance from {0} allocated.", [result.payment_entry])
						: result.used_existing_payment
							? __("{0} reconciled.", [result.payment_entry])
							: __("{0} created and reconciled.", [result.payment_entry]);
					const left = flt(result.unallocated_advance) > 0 ? __("{0} advance still pending.", [this.money(result.unallocated_advance)]) : "";
					frappe.show_alert({
						message: [done, statuses, left].filter(Boolean).join(" "),
						indicator: "green"
					}, 8);
					this.state.invoice_match = null;
					this.fetch_transactions();
					this.reload_selected_transaction(txn.name);
				}
			});
		});
	}

	reload_selected_transaction(name) {
		if (!name) return;
		// fetch_transactions() replaces the list; keep the panel in sync with the fresh row.
		frappe.xcall("recon_tool.api.bank_recon.get_transaction_state", { bank_transaction: name }).then((values) => {
			if (this.state.selected?.name !== name) return;
			Object.assign(this.state.selected, values || {});
			this.render_context();
			this.load_selected_panels();
		});
	}

	// ---- Reconciled With (vouchers already linked to the bank line) ----

	fetch_reconciled_entries() {
		const txn = this.state.selected;
		if (!txn) return;
		const request = (this.state.reconciled_request = (this.state.reconciled_request || 0) + 1);
		const $body = this.wrapper.find("#rt-reconciled");
		this.wrapper.find("#rt-reconciled-subtitle").text("");
		$body.html(this.skeleton_rows(2));
		frappe.call({
			method: "recon_tool.api.bank_recon.get_reconciled_entries",
			args: { bank_transaction: txn.name },
			callback: (r) => {
				if (request !== this.state.reconciled_request || this.state.selected?.name !== txn.name) return;
				const data = r.message || {};
				const entries = data.entries || [];
				this.wrapper.find("#rt-reconciled-subtitle").text(
					flt(data.unallocated_amount) > 0
						? __("{0} of {1} matched, {2} still open", [this.money(data.allocated_amount), this.money(data.amount), this.money(data.unallocated_amount)])
						: entries.length === 1
							? __("{0} matched with 1 voucher", [this.money(data.allocated_amount)])
							: __("{0} matched with {1} vouchers", [this.money(data.allocated_amount), entries.length])
				);
				$body.html(entries.length
					? entries.map((entry) => this.reconciled_entry_card(entry)).join("")
					: `<div class="rt-empty">${__("No linked vouchers found.")}</div>`);
			},
			error: () => {
				if (request !== this.state.reconciled_request) return;
				$body.html(`<div class="rt-empty">${__("Could not load reconciled entries.")}</div>`);
			}
		});
	}

	doc_link(doctype, name) {
		if (!doctype || !name) return this.esc(name || "");
		return `<a href="/app/${frappe.router.slug(doctype)}/${encodeURIComponent(name)}" target="_blank" rel="noopener">${this.esc(name)}</a>`;
	}

	date_text(value) {
		return value ? this.esc(frappe.datetime.str_to_user(String(value))) : "";
	}

	reconciled_entry_card(entry) {
		const kind = [__(entry.doctype), entry.payment_type || entry.voucher_type ? __(entry.payment_type || entry.voucher_type) : ""]
			.filter(Boolean)
			.filter((value, index, list) => list.indexOf(value) === index)
			.join(" · ");
		const status = entry.status && !entry.missing && entry.permitted
			? `<span class="rt-chip ${this.invoice_status_class(entry.status)}">${this.esc(__(entry.status))}</span>`
			: "";
		const head = `
			<div class="rt-rec-head">
				<div class="rt-rec-title">
					<div class="rt-rec-kind">${this.esc(kind)}</div>
					<div class="rt-rec-name">${this.doc_link(entry.doctype, entry.name)}${status}</div>
				</div>
				<div class="rt-rec-amount">
					<strong>${this.money(entry.allocated_amount)}</strong>
					<small>${__("matched")}</small>
				</div>
			</div>`;
		if (entry.missing) {
			return `<div class="rt-rec-card">${head}<div class="rt-inv-note warn">${__("This voucher no longer exists.")}</div></div>`;
		}
		if (!entry.permitted) {
			return `<div class="rt-rec-card">${head}<div class="rt-inv-note">${__("You do not have permission to view this voucher.")}</div></div>`;
		}
		const flow = entry.paid_from && entry.paid_to
			? `${this.esc(entry.paid_from)} <span class="rt-rec-arrow">&rarr;</span> ${this.esc(entry.paid_to)}`
			: "";
		const facts = [
			[__("Date"), this.date_text(entry.posting_date)],
			[__("Party"), entry.party || entry.party_name
				? `${this.esc(entry.party_name || entry.party)}${entry.party_type ? ` <small>${this.esc(__(entry.party_type))}</small>` : ""}`
				: ""],
			[__("Voucher Amount"), entry.amount ? this.money(entry.amount) : ""],
			[__("Reference"), this.esc(entry.reference_no || "")],
			[__("Mode"), this.esc(entry.mode_of_payment || "")],
			[__("Clearance Date"), this.date_text(entry.clearance_date)],
			[__("Outstanding"), entry.outstanding_amount != null && entry.doctype !== "Payment Entry" ? this.money(entry.outstanding_amount) : ""],
			[__("From → To"), flow, "wide"]
		].filter(([, value]) => value);
		const facts_html = `<div class="rt-rec-facts">${facts.map(([label, value, wide]) =>
			`<div class="${wide ? "rt-rec-fact-wide" : ""}"><span>${label}</span><strong>${value}</strong></div>`
		).join("")}</div>`;

		let detail = "";
		if (entry.doctype === "Payment Entry") {
			const refs = entry.references || [];
			detail = refs.length ? `
				<div class="rt-rec-subtitle">${__("Against")}</div>
				<div class="rt-inv-table-wrap">
					<table class="rt-inv-table">
						<thead><tr>
							<th>${__("Document")}</th>
							<th class="rt-align-right">${__("Allocated")}</th>
							<th class="rt-align-right">${__("Outstanding Now")}</th>
							<th>${__("Status")}</th>
						</tr></thead>
						<tbody>${refs.map((ref) => `
							<tr>
								<td>${this.doc_link(ref.reference_doctype, ref.reference_name)}
									<small>${this.esc(__(ref.reference_doctype))}${ref.posting_date ? ` · ${this.date_text(ref.posting_date)}` : ""}${ref.payment_term ? ` · ${this.esc(ref.payment_term)}` : ""}</small>
								</td>
								<td class="rt-align-right">${this.money(ref.allocated_amount)}</td>
								<td class="rt-align-right">${ref.outstanding_amount != null ? this.money(ref.outstanding_amount) : "-"}
									${ref.grand_total ? `<small>${__("of {0}", [this.money(ref.grand_total)])}</small>` : ""}</td>
								<td>${ref.status ? `<span class="rt-chip ${this.invoice_status_class(ref.status)}">${this.esc(__(ref.status))}</span>` : ""}
									${ref.status !== "Paid" && flt(ref.outstanding_amount) > 0 && flt(ref.grand_total) > flt(ref.outstanding_amount)
										? `<small>${__("part paid")}</small>` : ""}</td>
							</tr>`).join("")}
						</tbody>
					</table>
				</div>` : `<div class="rt-inv-note">${__("Not allocated against any invoice (on-account payment).")}</div>`;
			if (refs.length && flt(entry.unallocated_amount) > 0) {
				detail += `<div class="rt-inv-note">${__("{0} unallocated (advance).", [this.money(entry.unallocated_amount)])}</div>`;
			}
		} else if (entry.doctype === "Journal Entry") {
			const rows = entry.accounts || [];
			detail = `
				<div class="rt-rec-subtitle">${__("Accounting Entries")}</div>
				<div class="rt-inv-table-wrap">
					<table class="rt-inv-table">
						<thead><tr>
							<th>${__("Account")}</th>
							<th class="rt-align-right">${__("Debit")}</th>
							<th class="rt-align-right">${__("Credit")}</th>
						</tr></thead>
						<tbody>${rows.map((row) => `
							<tr>
								<td>${this.esc(row.account)}
									${row.party ? `<small>${this.esc(__(row.party_type || ""))}: ${this.esc(row.party)}</small>` : ""}
									${row.reference_name ? `<small>${__("Against")} ${this.doc_link(row.reference_type, row.reference_name)}</small>` : ""}
								</td>
								<td class="rt-align-right">${flt(row.debit) ? this.money(row.debit) : ""}</td>
								<td class="rt-align-right">${flt(row.credit) ? this.money(row.credit) : ""}</td>
							</tr>`).join("")}
						</tbody>
					</table>
				</div>`;
		}
		const remarks = entry.remarks
			? `<details class="rt-rec-remarks"><summary>${__("Remarks")}</summary><div>${this.esc(entry.remarks)}</div></details>`
			: "";
		return `<div class="rt-rec-card">${head}${facts_html}${detail}${remarks}</div>`;
	}

	auto_reconcile(only_selected) {
		const names = only_selected ? Array.from(this.state.selected_rows) : null;
		if (only_selected && !names.length) {
			frappe.show_alert({ message: __("Select rows first."), indicator: "orange" });
			return;
		}
		this.sync_filters();
		if (!this.state.filters.bank_account) {
			frappe.show_alert({ message: __("Select a bank account first."), indicator: "orange" });
			return;
		}
		frappe.call({
			method: "recon_tool.api.bank_recon.auto_reconcile",
			args: {
				bank_account: this.state.filters.bank_account,
				from_date: this.state.filters.from_date,
				to_date: this.state.filters.to_date,
				threshold: 86,
				transaction_names: names ? JSON.stringify(names) : null
			},
			freeze: true,
			freeze_message: __("Running auto reconciliation..."),
			callback: (r) => {
				const data = r.message || {};
				frappe.show_alert({
					message: __("{0} matched. {1} queued for review.", [data.matched_count || 0, (data.review_queue || []).length]),
					indicator: data.matched_count ? "green" : "blue"
				});
				this.fetch_transactions();
			}
		});
	}



	auto_internal_transfers() {
		this.sync_filters();
		if (!this.state.filters.bank_account) {
			frappe.show_alert({ message: __("Select a bank account first."), indicator: "orange" });
			return;
		}
		frappe.call({
			method: "recon_tool.api.bank_recon.auto_reconcile_internal_transfer",
			args: {
				bank_account: this.state.filters.bank_account,
				from_date: this.state.filters.from_date,
				to_date: this.state.filters.to_date,
				threshold: 88
			},
			freeze: true,
			freeze_message: __("Matching internal transfers..."),
			callback: (r) => {
				const data = r.message || {};
				frappe.show_alert({
					message: __("{0} internal transfers matched. {1} need review.", [
						data.matched_count || 0,
						(data.review_queue || []).length
					]),
					indicator: data.matched_count ? "green" : "blue"
				});
				this.fetch_transactions();
			}
		});
	}

	switch_panel(panel) {
		this.state.active_panel = panel;
		this.wrapper.find(".rt-tab").removeClass("active");
		this.wrapper.find(`.rt-tab[data-panel="${panel}"]`).addClass("active");
		this.wrapper.find("[data-panel-body]").addClass("hidden");
		this.wrapper.find(`[data-panel-body="${panel}"]`).removeClass("hidden");
	}

	change_page(direction) {
		const next = this.state.pagination.start + direction * this.state.pagination.page_length;
		if (next < 0 || next >= this.state.pagination.total) return;
		this.state.pagination.start = next;
		this.fetch_transactions();
	}

	on_keydown(event) {
		if ($(event.target).is("input, textarea, select")) return;
		if (event.key === "ArrowDown") {
			event.preventDefault();
			this.move_selection(1);
		} else if (event.key === "ArrowUp") {
			event.preventDefault();
			this.move_selection(-1);
		} else if (event.key.toLowerCase() === "a") {
			event.preventDefault();
			this.auto_reconcile(false);
		} else if (event.key >= "1" && event.key <= "2" && !this.state.selected?.is_matched) {
			const panels = ["invoice", "voucher"];
			this.switch_panel(panels[cint(event.key) - 1]);
		}
	}

	move_selection(delta) {
		if (!this.state.transactions.length) return;
		const current = this.state.selected ? this.state.transactions.findIndex((row) => row.name === this.state.selected.name) : -1;
		const next = Math.max(0, Math.min(this.state.transactions.length - 1, current + delta));
		this.state.selected = this.state.transactions[next];
		this.state.selected_suggestions.clear();
		this.render_table();
		this.render_context();
		this.render_voucher_defaults();
		this.load_selected_panels();
	}

	highlight_selected_row() {
		this.wrapper.find(".rt-transaction-row").removeClass("active");
		if (this.state.selected?.name) {
			this.wrapper
				.find(".rt-transaction-row")
				.filter((_, row) => $(row).data("name") === this.state.selected.name)
				.addClass("active");
		}
	}

	skeleton_rows(count) {
		return Array.from({ length: count }).map(() => `<div class="rt-skeleton"></div>`).join("");
	}

	money(value) {
		return format_currency(flt(value), frappe.defaults.get_default("currency") || undefined);
	}

	esc(value) {
		return frappe.utils.escape_html(value == null ? "" : String(value));
	}

	debounce(fn, wait) {
		let timeout;
		return (...args) => {
			clearTimeout(timeout);
			timeout = setTimeout(() => fn.apply(this, args), wait);
		};
	}
};
