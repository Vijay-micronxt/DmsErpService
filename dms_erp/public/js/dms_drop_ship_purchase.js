// A purchase order the supplier delivers straight to the dealer is closed from here, as in the staff app.

frappe.ui.form.on("Purchase Order", {
	refresh(frm) {
		if (frm.doc.docstatus !== 1 || !frm.doc.custom_drop_ship_sales_order || frm.doc.custom_delivered_to_dealer_on) return;
		if (!frappe.user.has_role(["DMS Purchase", "DMS Management", "System Manager"])) return;
		frm.add_custom_button(__("Delivered to Dealer"), () =>
			frappe.confirm(__("Has the supplier delivered these goods to the dealer?"), async () => {
				await frappe.xcall("dms_erp.sales.drop_ship.mark_delivered_to_dealer", { po: frm.doc.name });
				frm.reload_doc();
			})
		);
	},
});
