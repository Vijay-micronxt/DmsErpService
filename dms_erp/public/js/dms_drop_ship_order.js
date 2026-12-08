// "Supplier delivers" on a Sales Order, as in the staff app (sales/drop_ship.py).

frappe.ui.form.on("Sales Order", {
	refresh(frm) {
		const open = ["Confirmed", "Picking", "Ready to Dispatch"].includes(frm.doc.custom_fulfillment_stage);
		if (frm.doc.docstatus !== 1 || !open || !frappe.user.has_role(["DMS Purchase", "DMS Management", "System Manager"])) return;
		frm.add_custom_button(__("Supplier Delivery"), () => supplier_delivery(frm), __("Create"));
	},
});

async function supplier_delivery(frm) {
	const esc = (v) => frappe.utils.escape_html(String(v ?? ""));
	const { message: options } = await frappe.call({
		method: "dms_erp.sales.drop_ship.get_drop_ship_options",
		args: { order: frm.doc.name },
		type: "GET",
	});
	const controls = {};
	const d = new frappe.ui.Dialog({
		title: __("Supplier delivers to the dealer"),
		size: "large",
		fields: [
			{ fieldname: "info", fieldtype: "HTML" },
			{ fieldname: "lines", fieldtype: "HTML" },
			{ fieldname: "expected_ready_date", fieldtype: "Date", label: __("Supplier should deliver by"), reqd: 1 },
		],
		primary_action_label: __("Create Draft Purchase Orders"),
		primary_action: async ({ expected_ready_date }) => {
			const lines = Object.entries(controls)
				.filter(([, c]) => c.$check.prop("checked"))
				.map(([line, c]) => ({ line, supplier: c.supplier.get_value() }));
			const result = await frappe.xcall("dms_erp.sales.drop_ship.create_drop_ship_orders", {
				order: frm.doc.name,
				lines,
				expected_ready_date,
			});
			d.hide();
			frappe.msgprint(
				__("Created: {0}. Nothing goes to the supplier until it is submitted.", [
					result.purchaseOrders.map((n) => `<a href="/app/purchase-order/${encodeURIComponent(n)}">${esc(n)}</a>`).join(", "),
				])
			);
			frm.reload_doc();
		},
	});
	// The address arrives as ERPNext's own formatted HTML.
	d.fields_dict.info.$wrapper.html(`<p><b>${esc(options.dealer)}</b></p><div class="text-muted small">${options.address || ""}</div>`);
	const $lines = d.fields_dict.lines.$wrapper;
	for (const line of options.lines) {
		const $row = $(`<div class="row" style="margin-bottom:6px;align-items:center">
			<div class="col-sm-6"><label style="font-weight:normal"><input type="checkbox" ${line.blockedReason ? "disabled" : ""}>
			${esc(line.itemName)} · ${esc(dms_erp.qty_text([{ item: line.itemCode, qty: line.qty }]))}</label></div>
			<div class="col-sm-6 dms-supplier"></div></div>`).appendTo($lines);
		if (line.blockedReason) {
			$row.find(".dms-supplier").html(`<span class="text-muted">${esc(line.blockedReason)}</span>`);
			continue;
		}
		const supplier = frappe.ui.form.make_control({
			df: { fieldtype: "Link", options: "Supplier", fieldname: "supplier", placeholder: __("Supplier") },
			parent: $row.find(".dms-supplier"),
			render_input: true,
		});
		if (line.defaultSupplier) supplier.set_value(line.defaultSupplier);
		controls[line.line] = { $check: $row.find("input[type=checkbox]"), supplier };
	}
	d.show();
}
