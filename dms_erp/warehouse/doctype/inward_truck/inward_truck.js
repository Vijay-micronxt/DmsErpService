const TRUCK_FLOW = ["Scheduled", "At Gate", "Unloading", "Put-away"];

function set_batch(frm) {
	const labels = frm.doc.items.map((i) => `${i.idx}. ${i.item}`);
	frappe.prompt(
		[
			{ fieldname: "line", fieldtype: "Select", label: __("Item"), options: labels, default: labels[0], reqd: 1 },
			{ fieldname: "batch_no", fieldtype: "Data", label: __("Batch No"), reqd: 1 },
		],
		async ({ line, batch_no }) => {
			const row = frm.doc.items[labels.indexOf(line)];
			await dms_erp.warehouse.write("inward_api.update_truck_batch", { truck: frm.doc.name, batch_no, row: row.name });
			frm.reload_doc();
		},
		__("Set Batch")
	);
}

frappe.ui.form.on("Inward Truck", {
	refresh(frm) {
		if (frm.is_new()) return;
		const wh = dms_erp.warehouse;
		const missing_batch = (frm.doc.items || []).filter((i) => !i.batch_no).length;
		if (frm.doc.allocation_slip) {
			frm.set_intro(__("This load is received. Open the Bay Allocation to see where each lot goes and to confirm the put-away."), "green");
		} else if (missing_batch) {
			frm.set_intro(__("Next: set the batch for {0} item(s) (Set Batch), then press Receive into Bays.", [missing_batch]), "orange");
		} else {
			frm.set_intro(__("Next: press Receive into Bays. The system suggests a bay for each lot by tile size and free space, and checks every bay before it receives."), "blue");
		}
		if (frm.doc.allocation_slip) {
			frm.set_df_property("items", "read_only", 1);
			frm.add_custom_button(__("Open Bay Allocation"), () => frappe.set_route("Form", "Bay Allocation", frm.doc.allocation_slip));
		} else {
			frm.add_custom_button(__("Receive into Bays"), () =>
				wh.receive_stock({ inward_truck: frm.doc.name })
			).addClass("btn-primary");
			frm.add_custom_button(__("Set Batch"), () => set_batch(frm));
		}
		// Put-away is not offered here: it follows from receiving the load and confirming the placement.
		const next = TRUCK_FLOW[TRUCK_FLOW.indexOf(frm.doc.status) + 1];
		if (next && next !== "Put-away") {
			frm.add_custom_button(__("Mark {0}", [__(next)]), async () => {
				await wh.write("inward_api.advance_truck", { truck: frm.doc.name, next_status: next });
				frm.reload_doc();
			});
		}
	},
});
