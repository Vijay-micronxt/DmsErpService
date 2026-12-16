// ISS-2026-00798: a Quotation or Sales Order made in ERP Desk is priced from the dealer's own list (the one
// tagged on the customer, else their Standard / Dealer / Master tier), as the staff app prices it.
// ERPNext picks its own default list when the customer is chosen; this switches it to the dealer's and
// ERPNext then re-fetches every line's rate from it.

(() => {
	const PARTY = { Quotation: "party_name", "Sales Order": "customer" };

	async function use_dealer_list(frm) {
		const dealer = frm.doc[PARTY[frm.doctype]];
		if (frm.doc.docstatus !== 0 || !dealer || (frm.doctype === "Quotation" && frm.doc.quotation_to !== "Customer")) return;
		const { message: list } = await frappe.call({ method: "dms_erp.pricing.api.get_dealer_price_list", type: "GET", args: { dealer } });
		// ERPNext fills its default list in after the customer's details arrive; wait for that, then override.
		setTimeout(() => {
			if (list && frm.doc[PARTY[frm.doctype]] === dealer && frm.doc.selling_price_list !== list) frm.set_value("selling_price_list", list);
		}, 1200);
	}

	for (const doctype of Object.keys(PARTY)) {
		frappe.ui.form.on(doctype, { [PARTY[doctype]]: use_dealer_list });
	}
})();
