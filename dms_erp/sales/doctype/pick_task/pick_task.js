// The staff app's Picking screen, on the Pick Task form: allocate first, then mark picked. The server
// holds the rule (nothing can be Picked with nothing allocated); the buttons just follow it so the
// next step is always the one on offer, as it is on the staff app.
frappe.ui.form.on("Pick Task", {
	refresh(frm) {
		if (frm.is_new()) return;
		const status = frm.doc.status;
		const allocated = flt(frm.doc.allocated_qty);
		const short = flt(frm.doc.qty) - allocated;

		if (status === "Picked") {
			frm.dashboard.set_headline(
				frm.doc.confirmed_by_scan ? __("Picked — the box was scanned.") : __("Picked — confirmed by hand, not scanned."),
				frm.doc.confirmed_by_scan ? "green" : "orange"
			);
			return;
		}

		const run = async (method, args) => {
			await frappe.xcall(`dms_erp.sales.picking_api.${method}`, { task: frm.doc.name, ...args });
			frm.reload_doc();
		};
		const auto = frm.add_custom_button(__("Auto Allocate"), () => run("auto_allocate"));
		if (allocated > 0) {
			frm.add_custom_button(__("Mark Picked"), () => run("patch_task", { patch: { status: "Picked" } })).addClass("btn-primary");
			if (short > 0) frm.dashboard.set_headline(__("Short {0} boxes of the {1} ordered.", [short, frm.doc.qty]), "orange");
		} else {
			auto.addClass("btn-primary");
			frm.dashboard.set_headline(__("Nothing is allocated yet. Auto Allocate, or enter the boxes in Allocated Qty, before marking it picked."), "orange");
		}
		if (frm.doc.picker !== frappe.session.user) {
			frm.add_custom_button(__("Assign to Me"), () => run("patch_task", { patch: { picker: frappe.session.user } }));
		}
	},
});
