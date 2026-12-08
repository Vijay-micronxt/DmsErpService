// Pickup planning in ERP Desk: choosing ready material, the route map and the planning dialogs. Every
// action calls the same server method the staff app calls.

frappe.provide("dms_erp.pickup");

(() => {
	const pk = dms_erp.pickup;
	const P = "dms_erp.purchase.";
	const esc = (value) => frappe.utils.escape_html(String(value ?? ""));
	const clean = (args) =>
		Object.fromEntries(Object.entries(args).filter(([, v]) => v !== undefined && v !== null && v !== ""));

	pk.read = (method, args) => frappe.call({ method: P + method, args: clean(args || {}), type: "GET" }).then((r) => r.message);
	pk.write = (method, args) => frappe.xcall(P + method, clean(args || {}));
	pk.esc = esc;

	const kg = (value) => (value ? `${Number((value / 1000).toFixed(2))} t` : __("weight not known"));
	pk.kg = kg;
	pk.boxes = (lines) => dms_erp.qty_text(lines);
	pk.distance = (km, minutes) =>
		km ? `${Math.round(km).toLocaleString("en-IN")} km · ${Math.floor(minutes / 60)} h ${Math.round(minutes % 60)} min` : "";

	// ---- Map --------------------------------------------------------------------------------------

	// The encoded polyline format both routing providers return.
	function decode(encoded) {
		const points = [];
		let index = 0;
		let lat = 0;
		let lng = 0;
		const next = () => {
			let result = 0;
			let shift = 0;
			let byte;
			do {
				byte = encoded.charCodeAt(index++) - 63;
				result |= (byte & 0x1f) << shift;
				shift += 5;
			} while (byte >= 0x20);
			return result & 1 ? ~(result >> 1) : result >> 1;
		};
		while (index < encoded.length) {
			lat += next();
			lng += next();
			points.push([lat / 1e5, lng / 1e5]);
		}
		return points;
	}

	const pin = (text, colour) =>
		L.divIcon({
			className: "",
			html: `<div style="background:${colour};color:#fff;width:28px;height:28px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:600;border:2px solid #fff;box-shadow:0 1px 4px rgba(0,0,0,.35)">${esc(text)}</div>`,
			iconSize: [28, 28],
			iconAnchor: [14, 14],
		});

	/** Draws a route into `$box`: numbered stops, the starting point "S" and the road path when there is
	 * one (a dashed straight line otherwise). `route` is a route plan or a preview as the server returns them. */
	pk.map = ($box, route) => {
		const stops = (route.stops || []).filter((s) => s.latitude && s.longitude).sort((a, b) => a.sequenceNo - b.sequenceNo);
		const start = route.origin ? [[route.origin.latitude, route.origin.longitude]] : [];
		const straight = [...start, ...stops.map((s) => [s.latitude, s.longitude])];
		if ($box.data("map")) $box.data("map").remove();
		$box.removeData("map").empty();
		if (!straight.length) return $box.html(`<p class="text-muted">${__("No stops with a location to show.")}</p>`);

		const $canvas = $('<div style="height:340px;border-radius:8px;z-index:1;isolation:isolate"></div>').appendTo($box);
		const map = L.map($canvas[0]);
		$box.data("map", map);
		L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
			attribution: [
				'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
				route.routingAttribution,
			]
				.filter(Boolean)
				.join(" | "),
		}).addTo(map);
		if (route.origin) {
			L.marker(start[0], { icon: pin("S", "#047857") }).addTo(map).bindPopup(`${__("Starting point")}<br>${esc(route.origin.address)}`);
		}
		for (const s of stops) {
			L.marker([s.latitude, s.longitude], { icon: pin(s.sequenceNo, "#4f46e5") })
				.addTo(map)
				.bindPopup(`${esc(s.sequenceNo)}. ${esc(s.supplier)}<br>${esc(pk.distance(s.legDistanceKm, s.legDurationMinutes || 0))}`);
		}
		const road = route.routePolyline ? decode(route.routePolyline) : null;
		const has_road = road && road.length > 1;
		const path = has_road ? road : straight;
		if (path.length > 1) {
			L.polyline(path, { color: "#4f46e5", weight: 3, dashArray: has_road ? null : "6 6" }).addTo(map);
		}
		const fit = () => {
			map.invalidateSize();
			if (straight.length === 1) map.setView(straight[0], 10);
			else map.fitBounds(straight, { padding: [30, 30] });
		};
		fit();
		// A map drawn inside a dialog or a section still opening has no size yet.
		setTimeout(() => $box.data("map") === map && fit(), 400);
	};

	// ---- Vehicles ---------------------------------------------------------------------------------

	async function registered_vehicles() {
		const rows = [];
		let offset = 0;
		for (;;) {
			const page = await pk.read("transporter_api.list_transporters", { limit: 200, offset });
			offset += page.items.length;
			for (const t of page.items) {
				for (const v of t.vehicles) {
					rows.push({
						...v,
						transporter: t.id,
						label: `${v.vehicleNumber} · ${v.vehicleType}${v.capacityTonnes ? ` · ${v.capacityTonnes} t` : ""} · ${t.transporterName}`,
					});
				}
			}
			if (!page.items.length || offset >= page.total) return rows;
		}
	}

	// ---- New pickup -------------------------------------------------------------------------------

	/** One supplier ticked makes a Pickup Run; several make a Route Plan, as in the staff app.
	 * `preset.lines` are Purchase Order Item names to tick, `preset.vehicle` a suggested vehicle. */
	pk.new_pickup = async (preset = {}, on_done) => {
		const [ready, vehicles] = await Promise.all([pk.read("route_plan_api.list_available_pickup_lines"), registered_vehicles()]);
		if (!ready.length) return frappe.msgprint(__("No supplier-ready material is waiting to be booked."));
		const wanted = new Set(preset.lines || []);
		const suggested = vehicles.find((v) => v.id === preset.vehicle?.transporterVehicle);
		let route = null;
		let previewed = null;

		const d = new frappe.ui.Dialog({
			title: __("New Pickup"),
			size: "extra-large",
			fields: [
				{ fieldname: "lines", fieldtype: "HTML" },
				{ fieldtype: "Section Break", label: __("Vehicle") },
				{ fieldname: "registered", fieldtype: "Select", label: __("Transporter's Vehicle"), options: ["", ...vehicles.map((v) => v.label)] },
				{ fieldname: "vehicle_type", fieldtype: "Link", options: "Vehicle Type", label: __("or Vehicle Type"), depends_on: "eval:!doc.registered" },
				{ fieldname: "vehicle_number", fieldtype: "Data", label: __("Vehicle Number"), depends_on: "eval:!doc.registered" },
				{ fieldtype: "Column Break" },
				{ fieldname: "driver", fieldtype: "Data", label: __("Driver") },
				{ fieldname: "scheduled_date", fieldtype: "Date", label: __("Scheduled Date"), default: frappe.datetime.get_today() },
				{ fieldtype: "Section Break", label: __("Route") },
				{ fieldname: "summary", fieldtype: "HTML" },
				{ fieldname: "map", fieldtype: "HTML" },
			],
			primary_action_label: __("Create Pickup"),
			primary_action: () => submit(),
		});

		const $lines = d.fields_dict.lines.$wrapper;
		const by_supplier = {};
		for (const line of ready) (by_supplier[line.supplier] ||= []).push(line);
		$lines.html(
			`<div style="max-height:300px;overflow:auto">${Object.values(by_supplier)
				.map(
					(rows) => `<h6>${esc(rows[0].supplierName)}${rows[0].hasLocation ? "" : ` <span class="text-warning">(${__("no location set")})</span>`}</h6>
					<table class="table table-condensed">${rows
						.map(
							(l) => `<tr data-line="${esc(l.line)}">
							<td style="width:30px"><input type="checkbox" ${wanted.has(l.line) ? "checked" : ""}></td>
							<td>${esc(l.po)}</td><td>${esc(l.itemName)}</td>
							<td>${l.neededBy ? __("needed {0}", [esc(frappe.datetime.str_to_user(l.neededBy))]) : ""}</td>
							<td class="text-right">${esc(pk.boxes([{ item: l.itemCode, qty: l.readyQty }]))} ${__("ready")}</td>
							<td style="width:110px"><input type="number" min="1" step="1" max="${l.readyQty}" value="${Math.floor(l.readyQty)}" class="form-control input-xs"></td></tr>`
						)
						.join("")}</table>`
				)
				.join("")}</div><p class="dms-load text-muted"></p>`
		);

		const picks = () =>
			$lines
				.find("tr[data-line]")
				.toArray()
				.filter((tr) => $(tr).find("[type=checkbox]").prop("checked"))
				.map((tr) => ({ ...ready.find((l) => l.line === $(tr).attr("data-line")), qty: Number($(tr).find("[type=number]").val()) }));

		async function refresh() {
			const chosen = picks();
			const weight = chosen.every((l) => l.weightPerBoxKg) ? chosen.reduce((sum, l) => sum + l.weightPerBoxKg * l.qty, 0) : 0;
			$lines
				.find(".dms-load")
				.text(chosen.length ? `${__("Load")}: ${pk.boxes(chosen.map((l) => ({ item: l.itemCode, qty: l.qty })))} · ${kg(weight)}` : "");

			const loads = {};
			for (const l of chosen) loads[l.supplier] = (loads[l.supplier] || 0) + Math.round((l.weightPerBoxKg || 0) * l.qty);
			const key = JSON.stringify(Object.keys(loads).sort());
			if (key === previewed) return;
			previewed = key;
			const $summary = d.fields_dict.summary.$wrapper;
			if (!chosen.length) {
				route = null;
				$summary.html(`<p class="text-muted">${__("Tick material to see the route.")}</p>`);
				return d.fields_dict.map.$wrapper.empty();
			}
			$summary.html(`<p class="text-muted">${__("Measuring the route…")}</p>`);
			const result = await pk.write("route_plan_api.preview_route", { suppliers: Object.keys(loads), loads });
			if (key !== previewed) return; // the ticks changed while this was being measured
			route = result;
			const order = result.stops.map((s) => s.supplier).join(" → ");
			$summary.html(
				`<p>${esc(order)}</p><p>${esc(pk.distance(result.totalDistanceKm, result.totalDurationMinutes || 0))}</p>` +
					(result.message ? `<p class="text-warning">${esc(result.message)}</p>` : "")
			);
			pk.map(d.fields_dict.map.$wrapper, result);
		}

		$lines.on("change", "input", frappe.utils.debounce(refresh, 300));

		async function submit() {
			const v = d.get_values(true);
			const chosen = picks();
			if (!chosen.length) return frappe.msgprint(__("Tick at least one purchase order to collect."));
			if (chosen.some((l) => !(l.qty > 0))) return frappe.msgprint(__("Enter a quantity greater than zero for every ticked item."));
			const vehicle = vehicles.find((x) => x.label === v.registered);
			if (!vehicle && !(v.vehicle_type && v.vehicle_number)) {
				return frappe.msgprint(__("Choose a transporter's vehicle, or a vehicle type and the vehicle number."));
			}
			const suppliers = [...new Set(chosen.map((l) => l.supplier))];
			const unplaced = chosen.find((l) => !l.hasLocation);
			if (suppliers.length > 1 && unplaced) {
				return frappe.msgprint(
					__("{0} has no location set, so it can't be on a route. Add it on the Supplier, or plan that supplier on its own.", [
						esc(unplaced.supplierName),
					])
				);
			}
			const common = { driver: v.driver, scheduled_date: v.scheduled_date };
			d.disable_primary_action();
			try {
				if (suppliers.length === 1) {
					const run = await pk.write("pickup_run_api.create_pickup_run", {
						...common,
						supplier: suppliers[0],
						vehicle_type: vehicle ? vehicle.vehicleType : v.vehicle_type,
						vehicle_number: vehicle ? vehicle.vehicleNumber : v.vehicle_number,
						transporter_vehicle: vehicle?.id,
						lines: chosen.map((l) => ({ purchase_order_item: l.line, qty: l.qty })),
					});
					done("Pickup Run", run.id);
				} else {
					// Stops start in the order the previewed route visits them.
					const visit = (route?.stops || []).map((s) => s.supplier);
					suppliers.sort((a, b) => visit.indexOf(a) - visit.indexOf(b));
					const plan = await pk.write("route_plan_api.create_route_plan", {
						...common,
						...(vehicle
							? { transporter: vehicle.transporter, transporter_vehicle: vehicle.id }
							: { vehicle_type: v.vehicle_type, vehicle_number: v.vehicle_number }),
						stops: suppliers.map((supplier) => ({ supplier })),
						lines: chosen.map((l) => ({ purchase_order_item: l.line, qty: l.qty })),
					});
					try {
						await pk.write("route_plan_api.optimize_route", { route_plan: plan.id });
					} catch {
						frappe.show_alert({ message: __("Saved. The route couldn't be measured; use Optimise Route."), indicator: "orange" });
					}
					done("Route Plan", plan.id);
				}
			} finally {
				d.enable_primary_action();
			}
		}

		function done(doctype, name) {
			d.hide();
			frappe.show_alert({ message: __("{0} created", [esc(name)]), indicator: "green" });
			if (on_done) on_done();
			frappe.set_route("Form", doctype, name);
		}

		d.show();
		if (suggested) d.set_value("registered", suggested.label);
		else if (preset.vehicle && !preset.vehicle.transporterVehicle) d.set_value("vehicle_type", preset.vehicle.vehicleType);
		refresh();
	};

	/** Adds one more ready line to a Draft run (its supplier only) or route plan (any supplier, adding the
	 * stop when it is new). */
	pk.add_material = async (frm) => {
		const is_run = frm.doctype === "Pickup Run";
		const ready = (await pk.read("route_plan_api.list_available_pickup_lines")).filter(
			(l) => !is_run || l.supplier === frm.doc.supplier
		);
		if (!ready.length) return frappe.msgprint(__("No more ready material is waiting."));
		const label = (l) => `${l.po} · ${l.itemName} · ${l.supplierName} (${l.readyQty} ${__("ready")})`;
		frappe.prompt(
			[
				{ fieldname: "line", fieldtype: "Select", label: __("Ready Material"), options: ready.map(label), default: label(ready[0]), reqd: 1 },
				{ fieldname: "qty", fieldtype: "Int", label: __("Boxes"), reqd: 1 },
			],
			async ({ line, qty }) => {
				const chosen = ready.find((l) => label(l) === line);
				if (is_run) {
					await pk.write("pickup_run_api.add_pickup_run_line", { pickup_run: frm.doc.name, purchase_order_item: chosen.line, qty });
				} else {
					if (!frm.doc.stops.some((s) => s.supplier === chosen.supplier)) {
						await pk.write("route_plan_api.add_route_plan_stop", { route_plan: frm.doc.name, supplier: chosen.supplier });
					}
					await pk.write("route_plan_api.add_route_plan_line", { route_plan: frm.doc.name, purchase_order_item: chosen.line, qty });
				}
				frm.reload_doc();
			},
			__("Add Ready Material"),
			__("Add")
		);
	};

	/** Dispatch, complete or cancel, whichever the status allows. */
	pk.status_buttons = (frm, method, key) => {
		const move = (next_status, message) => () =>
			frappe.confirm(message, async () => {
				await pk.write(method, { [key]: frm.doc.name, next_status });
				frm.reload_doc();
			});
		if (frm.doc.status === "Draft") {
			frm.add_custom_button(__("Dispatch"), move("Dispatched", __("Dispatch and add the trucks to the inward queue?"))).addClass("btn-primary");
			frm.add_custom_button(__("Cancel Pickup"), move("Cancelled", __("Cancel this pickup? The material becomes available again.")));
		} else if (frm.doc.status === "Dispatched") {
			frm.add_custom_button(__("Mark Completed"), move("Completed", __("Mark this pickup completed?"))).addClass("btn-primary");
			frm.add_custom_button(__("Inward Trucks"), () => frappe.set_route("List", "Inward Truck", { [key]: frm.doc.name }));
		}
	};

	/** The new-form of both doctypes: their lines name Purchase Order rows nobody can type by hand. */
	pk.new_form = (frm) => {
		frm.set_intro(__("Use Plan Pickup to choose supplier-ready material and a vehicle."));
		frm.add_custom_button(__("Plan Pickup"), () => pk.new_pickup()).addClass("btn-primary");
	};
})();
