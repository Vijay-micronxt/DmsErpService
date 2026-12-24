// The staff app's status actions, for the same documents in Desk. Each button calls the server method
// the staff app calls, because those carry the accounting, stock and price effects a hand-edited
// status would skip (the forms refuse such edits, see dms_erp/desk_guard.py).

(() => {
	const call = (method, args) => frappe.call({ method, args, freeze: true }).then((r) => r.message);
	const act = (frm, label, method, args, group) =>
		frm.add_custom_button(
			__(label),
			() => call(method, args()).then(() => frm.reload_doc()),
			group ? __(group) : undefined,
		);
	const ask = (title, fields, primary, run, frm) =>
		frappe.prompt(fields, (values) => run(values).then(() => frm.reload_doc()), __(title), __(primary));

	frappe.ui.form.on("Item Price Proposal", {
		refresh(frm) {
			if (frm.is_new() || frm.doc.status === "Approved") return;
			frm.add_custom_button(__("Approve Price"), async () => {
				const rec = await frappe.call({ method: "dms_erp.pricing.api.get_price_record", args: { item: frm.doc.item }, type: "GET" }).then((r) => r.message);
				ask(
					"Approve Price",
					[
						{ fieldname: "price_list", fieldtype: "Select", label: __("Price List"), options: "Standard Dealer\nDealer\nMaster Dealer", default: "Dealer", reqd: 1 },
						{ fieldname: "final_price", fieldtype: "Currency", label: __("Final Price per Box"), default: (rec && rec.suggestedPrice) || 0, reqd: 1 },
						{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason") },
					],
					"Approve",
					(v) => call("dms_erp.pricing.api.approve_price", { item: frm.doc.item, ...v }),
					frm,
				);
			});
		},
	});

	frappe.ui.form.on("Sample Request", {
		refresh(frm) {
			if (frm.is_new()) return;
			const m = "dms_erp.catalog.sample_api";
			if (frm.doc.approval_status === "Pending") {
				act(frm, "Approve", `${m}.approve_sample_request`, () => ({ request: frm.doc.name, approve: 1 }), "Actions");
				act(frm, "Reject", `${m}.approve_sample_request`, () => ({ request: frm.doc.name, approve: 0 }), "Actions");
			}
			if (frm.doc.approval_status === "Cancelled") {
				frm.add_custom_button(
					__("Delete"),
					() =>
						frappe.confirm(__("Delete {0}? This can't be undone.", [frm.doc.name]), () =>
							call(`${m}.delete_sample_request`, { request: frm.doc.name }).then(() => frappe.set_route("List", "Sample Request")),
						),
					__("Actions"),
				);
			}
			if (frm.doc.approval_status === "Approved") {
				act(frm, "Cancel", `${m}.cancel_sample_request`, () => ({ request: frm.doc.name }), "Actions");
				frm.add_custom_button(
					__("Issue"),
					() =>
						ask(
							"Issue Sample",
							[
								{ fieldname: "warehouse", fieldtype: "Link", options: "Warehouse", label: __("Bay"), reqd: 1, get_query: () => ({ filters: { custom_bay_code: ["!=", ""] } }) },
								{ fieldname: "batch_no", fieldtype: "Link", options: "Batch", label: __("Batch"), default: frm.doc.batch },
							],
							"Issue",
							async (v) => {
								const bay = await frappe.db.get_value("Warehouse", v.warehouse, "custom_bay_code");
								return call(`${m}.issue_sample`, { request: frm.doc.name, bay: bay.message.custom_bay_code, batch_no: v.batch_no });
							},
							frm,
						),
					__("Actions"),
				);
			}
		},
	});

	frappe.ui.form.on("Display Placement Slip", {
		refresh(frm) {
			if (frm.is_new() || ["Pulled Back", "Removed"].includes(frm.doc.status)) return;
			frm.add_custom_button(__("Pull Back"), () =>
				ask(
					"Pull Back",
					[
						{ fieldname: "condition", fieldtype: "Select", label: __("Condition"), options: "Good\nFair\nDamaged", reqd: 1 },
						{ fieldname: "decision", fieldtype: "Select", label: __("Decision"), options: "Resell\nWrite-off\nClearance", reqd: 1 },
					],
					"Pull Back",
					(v) => call("dms_erp.catalog.sample_api.pullback_display", { placement_slip: frm.doc.name, ...v }),
					frm,
				),
			);
		},
	});

	frappe.ui.form.on("Unloading Charge", {
		refresh(frm) {
			if (frm.is_new() || frm.doc.status === "Paid") return;
			act(frm, "Mark Paid", "dms_erp.finance.unloading_api.mark_paid", () => ({ charge: frm.doc.name }));
		},
	});

	frappe.ui.form.on("Insurance Claim", {
		refresh(frm) {
			if (frm.is_new()) return;
			const m = "dms_erp.finance.claims_api.update_claim_status";
			const set = (status, fields, primary) => () =>
				fields.length
					? ask(primary, fields, primary, (v) => call(m, { claim: frm.doc.name, status, ...v }), frm)
					: call(m, { claim: frm.doc.name, status }).then(() => frm.reload_doc());
			if (frm.doc.status === "Filed") {
				frm.add_custom_button(__("Approve"), set("Approved", [{ fieldname: "approved_amount", fieldtype: "Currency", label: __("Approved Amount"), default: frm.doc.claim_amount, reqd: 1 }], "Approve"), __("Actions"));
				frm.add_custom_button(__("Reject"), set("Rejected", [], "Reject"), __("Actions"));
			}
			if (frm.doc.status === "Approved") {
				frm.add_custom_button(
					__("Settle"),
					set(
						"Settled",
						[
							{ fieldname: "settled_amount", fieldtype: "Currency", label: __("Settled Amount"), default: frm.doc.approved_amount || frm.doc.claim_amount, reqd: 1 },
							{ fieldname: "settlement_mode", fieldtype: "Select", label: __("Settlement Mode"), options: "Insurance\nVendor Credit Note\nPartial Settlement\nNon-Settlement (Write-off)", reqd: 1 },
							{ fieldname: "responsibility", fieldtype: "Select", label: __("Responsibility"), options: "\nFactory\nDriver\nAbsorbed" },
						],
						"Settle",
					),
					__("Actions"),
				);
			}
		},
	});

	frappe.ui.form.on("Labour Attendance And Payment", {
		setup(frm) {
			// Attendance is for today only (the server refuses any other date on a new line), so the
			// date is not offered for typing: a new line starts on today and stays there.
			frm.fields_dict.attendance.grid.update_docfield_property("date", "read_only", 1);
		},
		refresh(frm) {
			if (frm.is_new() || frm.doc.status === "Paid") return;
			frm.add_custom_button(__("Record Payment"), () =>
				ask(
					"Record Payment",
					[
						{ fieldname: "amount_paid", fieldtype: "Currency", label: __("Amount"), reqd: 1 },
						{ fieldname: "payment_mode", fieldtype: "Select", label: __("Mode"), options: "Cash\nBank Transfer\nUPI\nCheque", reqd: 1 },
						{ fieldname: "payment_reference", fieldtype: "Data", label: __("Reference") },
					],
					"Record",
					(v) => call("dms_erp.finance.labour_api.record_payment", { record: frm.doc.name, ...v }),
					frm,
				),
			);
		},
	});
})();
