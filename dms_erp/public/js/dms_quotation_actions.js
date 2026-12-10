// The staff app's retail markup on the Quotation form. Typing in the Retail Markup field only stores the
// number; this reprices every line the way the app does (and asks Management first on a submitted one).

frappe.ui.form.on("Quotation", {
	refresh(frm) {
		const roles = ["DMS Sales", "DMS Management", "System Manager"];
		if (frm.is_new() || frm.doc.docstatus === 2 || frm.doc.quotation_to !== "Customer" || !roles.some((r) => frappe.user.has_role(r))) return;
		frm.add_custom_button(__("Apply Retail Markup"), () => {
			frappe.prompt(
				{ fieldname: "markup_pct", fieldtype: "Float", label: __("Retail Markup %"), default: frm.doc.custom_markup_pct, reqd: 1 },
				async ({ markup_pct }) => {
					const { message } = await frappe.call({ method: "dms_erp.sales.quotation_api.update_quotation_markup", args: { quotation: frm.doc.name, markup_pct }, freeze: true });
					if (message.approvalRequired) frappe.msgprint(__("Sent to Management for approval."));
					// A submitted quotation is re-issued under a new number.
					if (message.id && message.id !== frm.doc.name) frappe.set_route("Form", "Quotation", message.id);
					else frm.reload_doc();
				},
				__("Apply Retail Markup")
			);
		});
	},
});
