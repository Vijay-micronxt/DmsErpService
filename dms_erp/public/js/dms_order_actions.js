// The staff app's order steps on the Sales Order form: move the order through fulfilment, confirm an
// advance, change the dispatch date or dealer PO. All through dms_erp.sales.order_api, which holds
// the rules (advance before Ready to Dispatch, picked before Dispatched, delivery note on dispatch).

(() => {
	const SALES = ["DMS Sales", "DMS Management", "System Manager"];
	const NEXT = {
		Confirmed: ["Picking", __("Start Picking")],
		Picking: ["Ready to Dispatch", __("Ready to Dispatch")],
		"Ready to Dispatch": ["Dispatched", __("Dispatch")],
		Dispatched: ["Delivered", __("Mark Delivered")],
	};

	const run = async (frm, method, args) => {
		await frappe.call({ method: `dms_erp.sales.order_api.${method}`, args: { order: frm.doc.name, ...args }, freeze: true });
		frm.reload_doc();
	};

	const clean = (values) => Object.fromEntries(Object.entries(values).filter(([, v]) => v !== undefined && v !== null && v !== ""));

	function advance_dialog(frm, next_stage, label) {
		const transport = ["Ready to Dispatch", "Dispatched"].includes(next_stage);
		const fields = [];
		if (transport) {
			fields.push(
				{ fieldname: "delivery_mode", fieldtype: "Select", label: __("Who Carries It"), options: ["", "Our Transporter", "Dealer Own Vehicle"], default: frm.doc.custom_delivery_mode, onchange: () => load_vehicles() },
				{ fieldname: "transporter", fieldtype: "Link", options: "Transporter", label: __("Transporter"), default: frm.doc.custom_outward_transporter, depends_on: "eval:doc.delivery_mode=='Our Transporter'", onchange: () => load_vehicles() },
				{ fieldname: "vehicle", fieldtype: "Autocomplete", label: __("Vehicle Number"), default: frm.doc.custom_vehicle },
				{ fieldname: "driver_mobile", fieldtype: "Data", label: __("Driver Mobile"), default: frm.doc.custom_driver_mobile },
				{ fieldname: "lr_no", fieldtype: "Data", label: __("LR Number"), default: frm.doc.custom_lr_no }
			);
		}
		fields.push({ fieldname: "note", fieldtype: "Small Text", label: __("Note") });

		const dialog = new frappe.ui.Dialog({
			title: label,
			fields,
			primary_action_label: label,
			primary_action: async (values) => {
				const args = clean(values);
				if (args.delivery_mode !== "Our Transporter") delete args.transporter;
				await run(frm, "advance_order_stage", { next_stage, ...args });
				dialog.hide();
			},
		});

		// Our transporter's own vehicles, as the server accepts no other.
		async function load_vehicles() {
			const transporter = dialog.get_value("delivery_mode") === "Our Transporter" && dialog.get_value("transporter");
			let plates = [];
			if (transporter) {
				const doc = await frappe.db.get_doc("Transporter", transporter);
				plates = (doc.vehicles || []).map((v) => v.vehicle_number);
			}
			if (dialog.fields_dict.vehicle) dialog.fields_dict.vehicle.set_data(plates);
		}

		dialog.show();
		if (transport) load_vehicles();
	}

	// How long the order still holds stock, as the staff app shows it. The window and the reminder day are
	// DMS Sales Settings, so the banner reads them from the server rather than knowing any number itself.
	async function show_reservation(frm) {
		const { message: r } = await frappe.call({
			method: "dms_erp.sales.reservation.get_reservation_banner",
			args: { order: frm.doc.name },
		});
		if (!r) return;
		const left = r.daysLeft >= 0
			? __("{0} day(s) left", [r.daysLeft])
			: __("{0} day(s) over", [-r.daysLeft]);
		let text = __("Stock is held until {0} ({1}).", [frappe.datetime.str_to_user(r.reservedUntil), left]);
		if (r.state === "Flagged for Review") {
			text += " " + __("It is past its window: dispatch it, or cancel it to release the stock.");
		} else if (r.state === "Reminder Sent") {
			text += " " + (r.expiryAction === "Flag for Review"
				? __("Reminder sent {0}. It is flagged for review if not dispatched in time.", [frappe.datetime.str_to_user(r.reminderSentOn)])
				: __("Reminder sent {0}. It is cancelled automatically if not dispatched in time.", [frappe.datetime.str_to_user(r.reminderSentOn)]));
		}
		frm.dashboard.set_headline_alert(text, r.state !== "Active" || r.daysLeft <= 0 ? "orange" : "blue");
	}

	frappe.ui.form.on("Sales Order", {
		refresh(frm) {
			if (frm.doc.docstatus !== 1) return;
			show_reservation(frm);
			const stage = frm.doc.custom_fulfillment_stage;
			const next = NEXT[stage];

			// Warehouse confirms the dispatch itself (the server allows them that step only).
			const can_step = frappe.user.has_role(SALES) || (stage === "Ready to Dispatch" && frappe.user.has_role("DMS Warehouse"));
			if (next && can_step) {
				frm.add_custom_button(next[1], () => advance_dialog(frm, next[0], next[1])).addClass("btn-primary");
			}
			if (["Confirmed", "Picking", "Ready to Dispatch"].includes(stage)) {
				if (frappe.user.has_role(["DMS Management", "System Manager"])) {
					const confirmed = frm.doc.custom_advance_confirmed;
					frm.add_custom_button(
						confirmed ? __("Remove Advance Confirmation") : __("Confirm Advance Payment"),
						() => run(frm, "confirm_advance_payment", { confirmed: confirmed ? 0 : 1 }),
						__("Actions")
					);
				}
				if (frappe.user.has_role(SALES)) {
					frm.add_custom_button(
						__("Change Dispatch Date or PO"),
						() =>
							frappe.prompt(
								[
									{ fieldname: "expected_dispatch", fieldtype: "Date", label: __("Expected Dispatch"), default: frm.doc.delivery_date },
									{ fieldname: "customer_po", fieldtype: "Data", label: __("Dealer PO Number"), default: frm.doc.po_no },
								],
								(values) => {
									const args = { customer_po: values.customer_po || "" };
									if (values.expected_dispatch && values.expected_dispatch !== frm.doc.delivery_date) args.expected_dispatch = values.expected_dispatch;
									run(frm, "update_order_details", args);
								},
								__("Change Dispatch Date or PO")
							),
						__("Actions")
					);
				}
			}
		},
	});
})();
