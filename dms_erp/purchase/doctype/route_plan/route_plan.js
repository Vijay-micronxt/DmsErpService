frappe.ui.form.on("Route Plan", {
	refresh(frm) {
		const pk = dms_erp.pickup;
		if (frm.is_new()) return pk.new_form(frm);
		frm.set_df_property("status", "read_only", 1);
		if (frm.doc.status !== "Draft") {
			["transporter", "transporter_vehicle", "vehicle_type", "vehicle_number", "stops", "lines"].forEach((f) =>
				frm.set_df_property(f, "read_only", 1)
			);
		} else {
			frm.add_custom_button(__("Optimise Route"), async () => {
				await pk.write("route_plan_api.optimize_route", { route_plan: frm.doc.name });
				frm.reload_doc();
			});
			if (frm.doc.stops.length > 1) frm.add_custom_button(__("Reorder Stops"), () => reorder_stops(frm));
			frm.add_custom_button(__("Add Ready Material"), () => pk.add_material(frm));
		}
		pk.status_buttons(frm, "route_plan_api.advance_route_plan_status", "route_plan");
		show_route(frm);
	},
});

async function show_route(frm) {
	const pk = dms_erp.pickup;
	const plan = await pk.read("route_plan_api.get_route_plan", { route_plan: frm.doc.name });
	if (frm.doc.name !== plan.id) return; // another plan was opened while this one was loading
	// The form empties its dashboard on every refresh, so the section is made again each time.
	frm.$wrapper.find(".dms-route").closest(".form-dashboard-section").remove();
	const $route = $('<div class="dms-route"><p class="dms-total"></p><div class="dms-map"></div></div>');
	frm.dashboard.add_section($route, __("Route"));
	frm.dashboard.show();
	const total = pk.distance(plan.totalDistanceKm, plan.totalDurationMinutes || 0);
	const back = plan.returnLeg
		? ` (${__("including the return")}: ${pk.distance(plan.returnLeg.distanceKm, plan.returnLeg.durationMinutes)})`
		: "";
	$route.find(".dms-total").text(total ? total + back : __("Not measured yet. Use Optimise Route."));
	if (plan.overloadWarning) $('<p class="text-danger"></p>').text(plan.overloadWarning).prependTo($route);
	pk.map($route.find(".dms-map"), plan);
}

function reorder_stops(frm) {
	const pk = dms_erp.pickup;
	const stops = [...frm.doc.stops].sort((a, b) => a.sequence_no - b.sequence_no);
	const d = new frappe.ui.Dialog({
		title: __("Reorder Stops"),
		fields: [{ fieldname: "list", fieldtype: "HTML" }],
		primary_action_label: __("Save Order"),
		primary_action: async () => {
			await pk.write("route_plan_api.resequence_route_stops", { route_plan: frm.doc.name, stop_order: stops.map((s) => s.name) });
			d.hide();
			frm.reload_doc();
		},
	});
	const $list = d.fields_dict.list.$wrapper;
	const draw = () => {
		$list.html(
			`<table class="table">${stops
				.map(
					(s, i) => `<tr><td>${i + 1}. ${pk.esc(s.supplier)}</td><td class="text-right">
					<button type="button" class="btn btn-xs btn-default" data-i="${i}" data-by="-1" ${i === 0 ? "disabled" : ""}>↑</button>
					<button type="button" class="btn btn-xs btn-default" data-i="${i}" data-by="1" ${i === stops.length - 1 ? "disabled" : ""}>↓</button></td></tr>`
				)
				.join("")}</table>`
		);
		$list.find("button").on("click", function () {
			const i = $(this).data("i");
			const j = i + $(this).data("by");
			[stops[i], stops[j]] = [stops[j], stops[i]];
			draw();
		});
	};
	draw();
	d.show();
}
