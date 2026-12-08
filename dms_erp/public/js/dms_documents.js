// Cancel and amend with approval on ERP Desk's own forms. Management keeps Desk's buttons; everyone
// else gets Request Cancel and Send for Approval, which call the same server methods as the staff
// app (dms_erp.document_api). The server refuses the plain buttons whatever the screen shows.

(() => {
	const MANAGERS = ["DMS Management", "System Manager"];
	// Who may ask, as in document_api.DOCUMENTS.
	const DOCUMENTS = {
		Quotation: ["DMS Sales"],
		"Sales Order": ["DMS Sales"],
		"Delivery Note": ["DMS Sales", "DMS Warehouse"],
		"Sales Invoice": ["DMS Sales", "DMS Finance"],
		"Purchase Order": ["DMS Purchase"],
		"Material Request": ["DMS Purchase"],
		"Purchase Invoice": ["DMS Purchase", "DMS Finance"],
		"Purchase Receipt": ["DMS Purchase", "DMS Warehouse"],
		"Payment Entry": ["DMS Finance"],
	};

	const call = (method, args, type) => frappe.call({ method: `dms_erp.document_api.${method}`, args, type, freeze: type !== "GET" }).then((r) => r.message);

	const done = (frm, result, message) => {
		frappe.show_alert({ message: result && result.approvalRequired ? __("Sent to Management for approval.") : message, indicator: "green" });
		frm.reload_doc();
	};

	async function refresh(frm) {
		const roles = DOCUMENTS[frm.doctype];
		if (frm.is_new() || frappe.user.has_role(MANAGERS)) return;
		const amendment = frm.doc.docstatus === 0 && frm.doc.amended_from;
		if (frm.doc.docstatus !== 1 && !amendment) return;

		// Desk's own button would only be refused.
		if (frm.doc.docstatus === 1) frm.page.clear_secondary_action();
		if (!frappe.user.has_role(roles)) return;

		const name = frm.doc.name;
		const state = await call("get_document_actions", { doctype: frm.doctype, name }, "GET");
		if (frm.doc.name !== name) return; // another document was opened meanwhile
		if (state.pending) {
			frm.dashboard.set_headline(__("Waiting for approval: {0}", [frappe.utils.get_form_link("Approval Request", state.pending.id, true)]));
			return;
		}
		if (amendment) {
			frm.add_custom_button(__("Send for Approval"), async () => {
				if (frm.is_dirty()) await frm.save();
				done(frm, await call("submit_amendment", { doctype: frm.doctype, name }), __("Submitted"));
			});
			return;
		}
		frm.add_custom_button(__("Request Cancel"), () => {
			if (state.blockers.length) {
				frappe.msgprint(__("Cancel these first: {0}", [state.blockers.map((b) => `${__(b.doctype)} ${b.name}`).join(", ")]));
				return;
			}
			const fields = [{ fieldname: "reason", fieldtype: "Small Text", label: __("Why is this being cancelled?"), reqd: 1 }];
			if (state.tallyNote) fields.unshift({ fieldtype: "HTML", options: `<p class="text-warning">${frappe.utils.escape_html(state.tallyNote)}</p>` });
			frappe.prompt(fields, async ({ reason }) => done(frm, await call("cancel_document", { doctype: frm.doctype, name, reason }), __("Cancelled")), __("Request Cancel"));
		});
	}

	Object.keys(DOCUMENTS).forEach((doctype) => frappe.ui.form.on(doctype, { refresh }));
})();
