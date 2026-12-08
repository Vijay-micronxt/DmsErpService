// The staff app's Pickup Planner in ERP Desk: what the ready material suggests collecting, and the
// pickups already planned (single-supplier runs and multi-supplier routes in one list).

frappe.pages["dms-pickup-planner"].on_page_load = (wrapper) => {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Pickup Planner"), single_column: true });
	const pk = dms_erp.pickup;
	const esc = pk.esc;
	const PAGE = 20;
	let shown = PAGE;

	const status = page.add_field({
		fieldname: "status", fieldtype: "Select", label: __("Status"),
		options: ["", "Draft", "Dispatched", "Completed", "Cancelled"], change: () => pickups(true),
	});
	const search = page.add_field({ fieldname: "search", fieldtype: "Data", label: __("Number, supplier, vehicle or driver"), change: () => pickups(true) });

	const $body = $(
		`<div style="padding:12px 0"><div class="dms-suggested"></div><h5>${__("Pickups")}</h5><div class="dms-pickups"></div></div>`
	).appendTo(page.body);
	page.set_primary_action(__("New Pickup"), () => pk.new_pickup({}, load));
	page.add_inner_button(__("Refresh"), () => load());

	async function suggestions() {
		const $box = $body.find(".dms-suggested").html(`<p class="text-muted">${__("Looking for ready material…")}</p>`);
		const data = await pk.read("pickup_run_api.suggest_pickups");
		const cards = [];
		const add = (heading, title, load_, detail, lines) => cards.push({ heading, title, load_, detail, lines });
		const names = (stops) => stops.map((s) => s.supplierName).join(" + ");
		for (const f of data.fullLoads || []) {
			add(__("Fills a transporter's vehicle"), names(f.stops), f, __("{0} purchase orders", [f.orders]), f.stops.flatMap((s) => s.lines));
		}
		for (const c of data.combined || []) {
			add(__("Several suppliers in one trip"), names(c.stops), c, __("{0} stops, within {1} km", [c.stops.length, c.spreadKm]), c.stops.flatMap((s) => s.lines));
		}
		for (const s of data.suggestions) add(__("One supplier"), s.supplierName, s, __("{0} item(s)", [s.lines.length]), s.lines);
		if (!cards.length) return $box.html(`<p class="text-muted">${__("No ready material is waiting to be booked.")}</p>`);

		const card = (c, i) => {
			const l = c.load_;
			const when =
				l.daysLeft === null ? __("No date") : l.daysLeft < 0 ? __("{0} days overdue", [-l.daysLeft]) : __("needed in {0} days", [l.daysLeft]);
			const vehicle = l.vehicle
				? [l.vehicle.name, l.vehicle.vehicleNumber, l.vehicle.fillPct ? `${l.vehicle.fillPct}% ${__("full")}` : ""].filter(Boolean).join(" · ")
				: __("No suitable vehicle on file");
			return `<div class="frappe-card" style="padding:12px">
				<div class="flex justify-between"><b>${esc(c.title)}</b>${l.mode ? `<span class="indicator-pill ${l.mode === "Truck" ? "orange" : "blue"}">${esc(__(l.mode))}</span>` : ""}</div>
				<div class="small text-muted">${esc(c.detail)} · ${esc(when)}</div>
				<div class="small">${esc(pk.boxes(c.lines.map((x) => ({ item: x.itemCode, qty: x.readyQty }))))} · ${esc(pk.kg(l.weightKg))}</div>
				<div class="small">${esc(vehicle)}</div>
				<button class="btn btn-xs btn-default" data-i="${i}" style="margin-top:8px">${__("Plan this Pickup")}</button></div>`;
		};
		const headings = [...new Set(cards.map((c) => c.heading))];
		$box.html(
			`<h5>${__("Suggested pickups")}</h5>
			<p class="small text-muted">${__("Ready material not yet booked. Needed in under {0} days: truck. Otherwise: container.", [data.urgentDays])}</p>` +
				headings
					.map(
						(h) => `<h6 class="text-muted">${esc(h)}</h6>
						<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px;margin-bottom:16px">
						${cards.map((c, i) => (c.heading === h ? card(c, i) : "")).join("")}</div>`
					)
					.join("") +
				(data.withoutLocation.length
					? `<p class="small text-warning">${__("Not considered for shared trips, no location set: {0}.", [esc(data.withoutLocation.join(", "))])}</p>`
					: "")
		);
		$box.find("button[data-i]").on("click", function () {
			const c = cards[$(this).data("i")];
			pk.new_pickup({ lines: c.lines.map((x) => x.line), vehicle: c.load_.vehicle }, load);
		});
	}

	async function pickups(restart) {
		if (restart) shown = PAGE;
		const data = await pk.read("pickup_planner_api.list_pickups", { status: status.get_value(), search: search.get_value(), limit: shown });
		const $box = $body.find(".dms-pickups");
		if (!data.items.length) return $box.html(`<p class="text-muted">${__("No pickups.")}</p>`);
		const row = (item) => {
			const run = item.kind === "run";
			const doc = run ? item.run : item.plan;
			const suppliers = run ? doc.supplier : doc.stops.map((s) => s.supplier).join(" → ");
			const url = `/app/${run ? "pickup-run" : "route-plan"}/${encodeURIComponent(doc.id)}`;
			return `<tr><td><a href="${url}">${esc(doc.id)}</a></td><td>${run ? __("One supplier") : __("Route")}</td><td>${esc(suppliers)}</td>
				<td>${esc(doc.vehicleNumber || doc.vehicleKind || "")}</td><td>${esc(doc.driver || "")}</td>
				<td>${doc.scheduledDate ? esc(frappe.datetime.str_to_user(doc.scheduledDate)) : ""}</td>
				<td>${esc(pk.boxes(doc.lines.map((l) => ({ item: l.item, qty: l.qty }))))}</td><td>${esc(__(doc.status))}</td></tr>`;
		};
		const heads = [__("Number"), __("Kind"), __("Suppliers"), __("Vehicle"), __("Driver"), __("Date"), __("Quantity"), __("Status")];
		$box.html(
			`<div style="overflow-x:auto"><table class="table table-bordered"><tr>${heads.map((h) => `<th>${h}</th>`).join("")}</tr>${data.items.map(row).join("")}</table></div>` +
				(data.total > data.items.length ? `<button class="btn btn-sm btn-default dms-more">${__("Load more")}</button>` : "")
		);
		$box.find(".dms-more").on("click", () => {
			shown += PAGE;
			pickups();
		});
	}

	function load() {
		suggestions();
		pickups();
	}

	wrapper.reload = load;
};

// Material is marked ready and trucks move on other screens, so it is read again on each visit.
frappe.pages["dms-pickup-planner"].on_page_show = (wrapper) => wrapper.reload && wrapper.reload();
