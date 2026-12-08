// What the staff app does on a placed purchase order: record what the supplier has ready, mark it
// paid, and print box stickers before the goods arrive.

(() => {
	const WRITE = ["DMS Purchase", "DMS Management", "System Manager"];
	const api = (method, args) => frappe.call({ method: `dms_erp.purchase.po_api.${method}`, args, freeze: true }).then((r) => r.message);

	function ready_dialog(frm) {
		const rows = frm.doc.items.map((r) => ({ line: r.name, item: r.item_code, ordered: r.qty, ready: r.custom_ready_qty || 0 }));
		const dialog = new frappe.ui.Dialog({
			title: __("Ready at Supplier"),
			size: "large",
			fields: [
				{
					fieldname: "lines",
					fieldtype: "Table",
					cannot_add_rows: true,
					cannot_delete_rows: true,
					in_place_edit: true,
					data: rows,
					get_data: () => rows,
					fields: [
						{ fieldname: "item", fieldtype: "Data", label: __("Item"), read_only: 1, in_list_view: 1, columns: 5 },
						{ fieldname: "ordered", fieldtype: "Float", label: __("Ordered Boxes"), read_only: 1, in_list_view: 1, columns: 2 },
						{ fieldname: "ready", fieldtype: "Float", label: __("Ready Boxes"), in_list_view: 1, columns: 2 },
					],
				},
			],
			primary_action_label: __("Save"),
			primary_action: async () => {
				const before = Object.fromEntries(frm.doc.items.map((r) => [r.name, r.custom_ready_qty || 0]));
				try {
					for (const row of dialog.fields_dict.lines.df.data) {
						if (flt(row.ready) !== before[row.line]) await api("set_line_ready", { po: frm.doc.name, line: row.line, ready_qty: flt(row.ready) });
					}
					dialog.hide();
				} finally {
					frm.reload_doc();
				}
			},
		});
		dialog.show();
	}

	function print_stickers(frm) {
		frappe.prompt(
			{ fieldname: "copies", fieldtype: "Int", label: __("Copies per Box"), default: 1, reqd: 1 },
			async ({ copies }) => {
				// Opened before the request so the browser does not treat it as an unwanted pop-up.
				const tab = window.open("", "_blank");
				if (!tab) return frappe.msgprint(__("Allow pop-ups to print stickers."));
				try {
					tab.document.write(await api("render_po_stickers_html", { po: frm.doc.name, copies_per_box: copies }));
					tab.document.close();
				} catch (error) {
					tab.close();
					throw error;
				}
			},
			__("Print Box Stickers")
		);
	}

	frappe.ui.form.on("Purchase Order", {
		refresh(frm) {
			if (frm.doc.docstatus !== 1) return;
			frm.add_custom_button(__("Print Box Stickers"), () => print_stickers(frm), __("Actions"));
			if (!frappe.user.has_role(WRITE)) return;

			const paid = frm.doc.custom_payment_status === "Paid";
			frm.add_custom_button(
				paid ? __("Mark Unpaid") : __("Mark Paid"),
				() => {
					if (paid) {
						api("mark_po_paid", { po: frm.doc.name, paid: 0 }).then(() => frm.reload_doc());
						return;
					}
					frappe.prompt(
						{ fieldname: "paid_on", fieldtype: "Date", label: __("Paid On"), default: frappe.datetime.get_today(), reqd: 1 },
						({ paid_on }) => api("mark_po_paid", { po: frm.doc.name, paid: 1, paid_on }).then(() => frm.reload_doc()),
						__("Mark Paid")
					);
				},
				__("Actions")
			);
			if (!["Closed", "Completed"].includes(frm.doc.status) && !frm.doc.custom_drop_ship_sales_order) {
				frm.add_custom_button(__("Update Ready Quantity"), () => ready_dialog(frm), __("Actions"));
			}
		},
	});
})();
