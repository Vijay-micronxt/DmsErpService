frappe.ui.form.on("Pick Task", {
	refresh(frm) {
		if (frm.is_new() || frm.doc.status === "Picked") return;
		const run = async (method, args) => {
			await frappe.xcall(`dms_erp.sales.picking_api.${method}`, { task: frm.doc.name, ...args });
			frm.reload_doc();
		};
		frm.add_custom_button(__("Auto Allocate"), () => run("auto_allocate"));
		frm.add_custom_button(__("Mark Picked"), () => run("patch_task", { patch: { status: "Picked" } })).addClass("btn-primary");
		if (frm.doc.picker !== frappe.session.user) {
			frm.add_custom_button(__("Assign to Me"), () => run("patch_task", { patch: { picker: frappe.session.user } }));
		}
	},
});
