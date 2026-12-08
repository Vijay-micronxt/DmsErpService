// Review a reorder plan, raise its purchase orders and close it, as in the staff app.

frappe.ui.form.on("Reorder Plan", {
	refresh(frm) {
		const closed = frm.doc.status === "Closed";
		frm.set_df_property("status", "read_only", 1);
		if (closed) frm.disable_save();
		if (frm.is_new() || closed || !frappe.user.has_role(["DMS Purchase", "DMS Management", "System Manager"])) return;

		const api = async (method, args) => {
			if (frm.is_dirty()) await frm.save();
			const { message } = await frappe.call({ method: `dms_erp.purchase.reorder_plan_api.${method}`, args: { plan: frm.doc.name, ...args }, freeze: true });
			await frm.reload_doc();
			return message;
		};

		if (frm.doc.status === "Draft") {
			frm.add_custom_button(__("Mark Reviewed"), () => api("mark_plan_reviewed")).addClass("btn-primary");
		} else {
			frm.add_custom_button(__("Create Purchase Orders"), () =>
				frappe.prompt(
					{ fieldname: "date", fieldtype: "Date", label: __("Expected Ready Date"), default: frappe.datetime.add_days(frappe.datetime.get_today(), 10), reqd: 1 },
					async ({ date }) => {
						const result = await api("create_plan_orders", { expected_ready_date: date });
						const links = result.orders.map((name) => frappe.utils.get_form_link("Purchase Order", name, true));
						let message = links.length ? __("Draft purchase orders: {0}", [links.join(", ")]) : __("No lines are left to order.");
						if (result.withoutSupplier.length) {
							message += "<br>" + __("No default supplier, so not ordered: {0}", [frappe.utils.escape_html(result.withoutSupplier.join(", "))]);
						}
						frappe.msgprint(message);
					},
					__("Create Purchase Orders")
				)
			).addClass("btn-primary");
		}
		frm.add_custom_button(__("Close Plan"), () => frappe.confirm(__("Close this plan? It cannot be changed afterwards."), () => api("close_plan")));
	},
});
