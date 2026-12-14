import frappe
from erpnext.accounts.doctype.bank_transaction.bank_transaction import BankTransaction

class CustomBankTransaction(BankTransaction):
    def before_submit(self):
        super().before_submit()
        self.set_expense_account_and_party()

    def before_update_after_submit(self):
        super().before_update_after_submit()
        if self.reconciled_vouchers_changed():
            self.set_expense_account_and_party()

    def reconciled_vouchers_changed(self):
        """Whether the set of reconciled vouchers changed in this save, as
        opposed to e.g. a manual edit of expense_account/cost_center/party -
        those must survive the save instead of being recomputed away."""
        old_doc = self.get_doc_before_save()
        if not old_doc:
            return True
        old_vouchers = {(pe.payment_document, pe.payment_entry) for pe in old_doc.payment_entries}
        new_vouchers = {(pe.payment_document, pe.payment_entry) for pe in self.payment_entries}
        return old_vouchers != new_vouchers

    def set_expense_account_and_party(self):
        """Derive the Expense Account (and, for Journal Entries, backfill the
        Party) from the voucher(s) this Bank Transaction is reconciled against."""
        if self.unallocated_amount > 0 or not self.payment_entries:
            self.expense_account = None
            self.cost_center = None
            return

        company_account = frappe.get_value("Bank Account", self.bank_account, "account")

        self.expense_account = next(
            (
                account
                for pe in self.payment_entries
                if (account := get_voucher_expense_account(pe.payment_document, pe.payment_entry, company_account))
            ),
            None,
        )

        self.cost_center = next(
            (
                cost_center
                for pe in self.payment_entries
                if (cost_center := get_voucher_cost_center(pe.payment_document, pe.payment_entry))
            ),
            None,
        )

        if not self.party:
            for pe in self.payment_entries:
                if pe.payment_document != "Journal Entry":
                    continue
                party_type, party = get_journal_entry_party(pe.payment_entry)
                if party_type and party:
                    self.party_type, self.party = party_type, party
                    break

    @frappe.whitelist()
    def remove_payment_entries(self):
        payment_entries = []
        for payment_entry in self.payment_entries[:]:
            self.remove_payment_entry(payment_entry)
            payment_entries.append(payment_entry)
        # runs on_update_after_submit
        self.save()
        
        should_delete = self.delete_entries_on_unreconciling()
        if should_delete:
            for payment_entry in payment_entries:
                if payment_entry.payment_document == "Payment Entry":
                    self.delete_payment_entry(payment_entry)
                elif payment_entry.payment_document == "Journal Entry":
                    self.delete_journal_entry(payment_entry)

    def delete_entries_on_unreconciling(self):
        settings = frappe.get_single("Kefiya Settings")
        return settings.delete_payment_entries_on_unreconciliation
    
    def delete_payment_entry(self, payment_entry):
        payment_entry = frappe.get_doc("Payment Entry", payment_entry.payment_entry)
        payment_entry.cancel()
        payment_entry.delete()
    
    def delete_journal_entry(self, payment_entry):
        journal_entry = frappe.get_doc("Journal Entry", payment_entry.payment_entry)
        journal_entry.cancel()
        journal_entry.delete()


def get_voucher_expense_account(payment_document, payment_entry, company_account):
    """Best-effort guess of the Expense/Income Account booked against a
    reconciled voucher, excluding the company's own bank account."""
    if payment_document == "Payment Entry":
        # A Bank Transaction can be reconciled against a Payment Entry that was
        # itself created to settle one or more Purchase/Sales Invoices (e.g. the
        # Mastercard matching flow) - follow that reference to the real invoice.
        references = frappe.get_all(
            "Payment Entry Reference",
            filters={
                "parent": payment_entry,
                "reference_doctype": ["in", ["Purchase Invoice", "Sales Invoice"]],
            },
            fields=["reference_doctype", "reference_name"],
        )
        return next(
            (
                account
                for reference in references
                if (
                    account := get_voucher_expense_account(
                        reference.reference_doctype, reference.reference_name, company_account
                    )
                )
            ),
            None,
        )

    if payment_document == "Journal Entry":
        # A refund Journal Entry for a credit note (e.g. a Purchase Invoice
        # return) typically only carries the Bank and Payable/Receivable legs -
        # the expense/income account lives on the original invoice. Follow that
        # reference before falling back to the Journal Entry's own accounts.
        references = frappe.get_all(
            "Journal Entry Account",
            filters={"parent": payment_entry, "reference_type": ["in", ["Purchase Invoice", "Sales Invoice"]]},
            fields=["reference_type", "reference_name"],
        )
        account = next(
            (
                account
                for reference in references
                if (
                    account := get_voucher_expense_account(
                        reference.reference_type, reference.reference_name, company_account
                    )
                )
            ),
            None,
        )
        if account:
            return account

        accounts = frappe.get_all(
            "Journal Entry Account",
            filters={"parent": payment_entry, "party_type": ["in", ["", None]]},
            pluck="account",
        )
        accounts = sorted({account for account in accounts if account and account != company_account})
        return accounts[0] if accounts else None

    if payment_document == "Purchase Invoice":
        accounts = frappe.get_all(
            "Purchase Invoice Item", filters={"parent": payment_entry}, pluck="expense_account"
        )
    elif payment_document == "Sales Invoice":
        accounts = frappe.get_all(
            "Sales Invoice Item", filters={"parent": payment_entry}, pluck="income_account"
        )
    else:
        return None

    accounts = sorted({account for account in accounts if account and account != company_account})
    return accounts[0] if accounts else None


def get_voucher_cost_center(payment_document, payment_entry):
    """Return the Cost Center of the Purchase/Sales Invoice reconciled against
    this Bank Transaction, directly or through a Payment Entry that settles one."""
    if payment_document == "Payment Entry":
        references = frappe.get_all(
            "Payment Entry Reference",
            filters={
                "parent": payment_entry,
                "reference_doctype": ["in", ["Purchase Invoice", "Sales Invoice"]],
            },
            fields=["reference_doctype", "reference_name"],
        )
        return next(
            (
                cost_center
                for reference in references
                if (cost_center := get_voucher_cost_center(reference.reference_doctype, reference.reference_name))
            ),
            None,
        )

    if payment_document in ("Purchase Invoice", "Sales Invoice"):
        return frappe.db.get_value(payment_document, payment_entry, "cost_center")

    if payment_document == "Journal Entry":
        # Prefer the Cost Center of the Purchase/Sales Invoice a Journal Entry
        # row references (e.g. a credit note refund) over whatever Cost Center
        # happens to be set on the Journal Entry's own Bank/Payable legs.
        references = frappe.get_all(
            "Journal Entry Account",
            filters={"parent": payment_entry, "reference_type": ["in", ["Purchase Invoice", "Sales Invoice"]]},
            fields=["reference_type", "reference_name"],
        )
        cost_center = next(
            (
                cost_center
                for reference in references
                if (cost_center := get_voucher_cost_center(reference.reference_type, reference.reference_name))
            ),
            None,
        )
        if cost_center:
            return cost_center

        cost_centers = frappe.get_all(
            "Journal Entry Account", filters={"parent": payment_entry}, pluck="cost_center"
        )
        return next((cost_center for cost_center in cost_centers if cost_center), None)

    return None


def get_journal_entry_party(journal_entry):
    row = frappe.get_all(
        "Journal Entry Account",
        filters={"parent": journal_entry, "party_type": ["is", "set"], "party": ["is", "set"]},
        fields=["party_type", "party"],
        limit=1,
    )
    return (row[0].party_type, row[0].party) if row else (None, None)