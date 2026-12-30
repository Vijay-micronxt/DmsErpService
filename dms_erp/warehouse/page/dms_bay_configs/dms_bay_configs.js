// The staff app's Bay Configuration screen in ERP Desk: the tile sizes each kind of bay takes, in one section
// per kind (by height, extra support, buffer). Same rows as the Bay Configuration list; this just groups them.

frappe.pages["dms-bay-configs"].on_page_load = (wrapper) => {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Bay Configuration"), single_column: true });
	const esc = (value) => frappe.utils.escape_html(String(value ?? ""));
	const API = "dms_erp.warehouse.bay_config_api.";
	const IN = 25.4;
	let configs = [];

	const ft_in = (mm) => {
		if (!mm) return "—";
		const total = Math.round(mm / IN);
		const inch = total % 12;
		return inch ? `${Math.floor(total / 12)} ft ${inch} in` : `${Math.floor(total / 12)} ft`;
	};

	const SECTIONS = [
		{
			key: "height", title: __("Bays by height"), add: __("Add height"), show_height: true,
			description: __("A stand bay: boxes stand on edge and lean on one steel stand, one in front of the other across the width, slot after slot along the length. Each row is a bay height and lists the tile sizes it takes."),
			has: (c) => c.appliesTo === "stand" && !c.extraSupport,
			preset: { appliesTo: "stand", extraSupport: 0, matchByHeight: 1 },
		},
		{
			key: "extra", title: __("Extra support bays"), add: __("Add extra support type"), show_height: true,
			description: __("Bays built with extra support bars take other tile sizes than a plain bay of the same height. The row applies only to the bays where it is picked."),
			has: (c) => c.appliesTo === "stand" && c.extraSupport,
			preset: { appliesTo: "stand", extraSupport: 1, matchByHeight: 0 },
		},
		{
			key: "buffer", title: __("Buffer bays"), add: __("Add buffer configuration"), show_height: false,
			description: __("Buffer bays have no stand: boxes are piled on the floor like a floor bay, for small lots of short tiles only. This row lists the sizes they take."),
			has: (c) => c.appliesTo === "buffer",
			preset: { appliesTo: "buffer", extraSupport: 0, matchByHeight: 0 },
		},
		{
			key: "wall", title: __("Wall bays"), add: __("Add wall configuration"), show_height: false, show_wall: true,
			description: __("A narrow strip beside a main bay where one small lot leans on the wall, up to the box count set here. Another batch or category cannot join that stack."),
			has: (c) => c.appliesTo === "wall",
			preset: { appliesTo: "wall", extraSupport: 0, matchByHeight: 0 },
		},
		{
			key: "floor", title: __("Floor bays"), add: __("Add floor configuration"), show_height: false, show_floor: true,
			description: __("Floor bays have no stand: boxes are piled in interlocked or flat stacks, whichever row fits the tile size. Capacity is the stacks that fit the floor times the boxes in a stack."),
			has: (c) => c.appliesTo === "floor",
			preset: { appliesTo: "floor", extraSupport: 0, matchByHeight: 0 },
		},
	];

	const $body = $('<div style="padding:12px 0"></div>').appendTo(page.body);
	page.set_primary_action(__("Refresh"), () => load());
	// Warehouse and Management change bay configurations (and System Manager). The server refuses anyone else,
	// this only stops offering what would be refused.
	const can_edit = ["System Manager", "DMS Warehouse", "DMS Management"].some((r) => frappe.user.has_role(r));

	const size_text = (s) => `${s.widthMm} x ${s.heightMm}`;

	function draw() {
		$body.html(
			`<p class="text-muted small" style="max-width:760px">${__("Each kind of bay takes only the tile sizes listed here, and nothing taller than its highest tile. A tile may stand a little over the bay's own height, up to the highest tile.")}</p>` +
				SECTIONS.map((section) => {
					const rows = configs.filter(section.has);
					return `<div style="margin:18px 0">
						<div class="flex justify-between" style="align-items:flex-end;margin-bottom:6px">
							<div style="max-width:760px"><h5 style="margin:0">${esc(section.title)} <button class="btn btn-xs btn-default" data-info="${section.key}" title="${__("How it is worked out")}">\u24D8</button></h5><div class="small text-muted">${esc(section.description)}</div></div>
							${can_edit ? `<button class="btn btn-primary btn-sm" data-add="${section.key}">${esc(section.add)}</button>` : ""}
						</div>
						<table class="table table-bordered" style="background:var(--card-bg)">
							<thead><tr><th>${__("Configuration")}</th>${section.show_height ? `<th>${__("Bay height")}</th>` : ""}${section.show_wall ? `<th>${__("Boxes held")}</th><th>${__("Series")}</th>` : ""}${section.show_floor ? `<th>${__("Method")}</th><th>${__("Floor series")}</th><th>${__("Tiles under")}</th><th>${__("Highest pile")}</th><th>${__("Boxes a stack")}</th>` : ""}<th>${__("Highest tile")}</th><th>${__("Tile sizes (mm)")}</th><th>${__("Bays")}</th><th></th></tr></thead>
							<tbody>${
								rows.length
									? rows
											.map(
												(c) => `<tr><td><b>${esc(c.name)}</b></td>${section.show_height ? `<td>${esc(ft_in(c.bayHeightMm))}</td>` : ""}
												${section.show_wall ? `<td>${esc(c.wallMaxBoxes ?? "—")}</td><td>${esc(c.series)}</td>` : ""}
												${section.show_floor ? `<td>${esc(c.floorMethod || "—")}</td><td>${esc(c.series || "—")}</td><td>${c.floorMethod === "Interlocked" ? (c.interlockBelowMm ? esc(c.interlockBelowMm) + " mm" : __("Settings")) : "—"}</td><td>${c.floorMethod === "Flat" ? "—" : c.floorMaxPileMm ? esc(c.floorMaxPileMm) + " mm" : __("Settings")}</td><td>${esc(c.floorStackBoxes ?? __("Settings"))}</td>` : ""}
												<td>${c.highestTileMm ? esc(c.highestTileMm) + " mm" : __("No limit")}</td>
												<td>${c.sizes.length ? c.sizes.map((s) => `<span class="indicator-pill gray" style="margin:2px">${esc(size_text(s))}</span>`).join("") : `<span class="text-muted">${__("Any size")}</span>`}</td>
												<td>${esc(c.baysChosen)}</td>
												<td style="white-space:nowrap">${can_edit ? `<a data-edit="${esc(c.id)}" data-section="${section.key}" style="cursor:pointer">${__("Edit")}</a> · <a data-del="${esc(c.id)}" style="cursor:pointer">${__("Delete")}</a>` : ""}</td></tr>`
											)
											.join("")
									: `<tr><td colspan="8" class="text-muted text-center">${__("None yet.")}</td></tr>`
							}</tbody></table></div>`;
				}).join("") + series_rules()
		);
		$body.find("[data-rule]").on("click", function () {
			edit_rule(configs.find((c) => c.id === $(this).attr("data-rule")));
		});
		$body.find("[data-add-rule]").on("click", () => edit_rule(null));
		$body.find("[data-info]").on("click", function () {
			explain(SECTIONS.find((x) => x.key === $(this).attr("data-info")));
		});
		$body.find("[data-add]").on("click", function () {
			edit(SECTIONS.find((s) => s.key === $(this).attr("data-add")), null);
		});
		$body.find("[data-edit]").on("click", function () {
			edit(SECTIONS.find((s) => s.key === $(this).attr("data-section")), configs.find((c) => c.id === $(this).attr("data-edit")));
		});
		$body.find("[data-del]").on("click", function () {
			const id = $(this).attr("data-del");
			frappe.confirm(__("Delete {0}?", [esc(id)]), async () => {
				await frappe.xcall(API + "delete_bay_config", { config: id });
				load();
			});
		});
	}

	// The two-line explanation of a section and, for each size configured on it, the system's own sums (the same
	// functions allocation uses), so what is written here and what happens on receiving cannot drift apart.
	function explain(section) {
		const rows = configs.filter(section.has);
		const floor = section.key === "floor" || section.key === "buffer";
		const limits = (text) =>
			String(text || "").split(/\r?\n/).map((l) => l.match(/^\s*([\d.]+)\s*[xX*\u00d7]\s*([\d.]+)\s*=/)).filter(Boolean).map((m) => ({ widthMm: Number(m[1]), heightMm: Number(m[2]) }));
		const entries = [];
		rows.forEach((c) => {
			let sizes = c.sizes || [];
			if (section.key === "floor") {
				const listed = limits(c.floorSizeLimits);
				const side = Math.max(1, (c.interlockBelowMm || 610) - 10);
				sizes = listed.length ? listed : [c.floorMethod === "Interlocked" ? { widthMm: side, heightMm: side } : { widthMm: 600, heightMm: 1200 }];
			}
			sizes.forEach((sz) => entries.push({ label: `${c.name}: ${sz.widthMm} x ${sz.heightMm}`, config: c.name, w: sz.widthMm, h: sz.heightMm }));
		});
		const f = (n) => String(Math.round(n * 10) / 10);
		const table = (pairs) => `<table class="table table-bordered table-sm" style="background:var(--card-bg)"><tbody>${pairs.map(([k, v], i) => `<tr><td style="width:38%" class="text-muted">${esc(k)}</td><td${i === pairs.length - 1 ? " style=\"font-weight:600\"" : ""}>${esc(v)}</td></tr>`).join("")}</tbody></table>`;
		const d = new frappe.ui.Dialog({
			title: section.title,
			size: "large",
			fields: [
				{ fieldtype: "HTML", fieldname: "lines", options: `<p>${esc(section.description)}</p>` },
				{ fieldname: "pick", fieldtype: "Select", label: __("Show the calculation for"), options: entries.map((e) => e.label), default: entries[0]?.label, change: () => show() },
				{ fieldtype: "HTML", fieldname: "calc" },
			],
		});
		async function show() {
			const e = entries.find((x) => x.label === d.get_value("pick"));
			const $c = d.fields_dict.calc.$wrapper;
			if (!e) return $c.html(`<p class="text-muted">${__("No sizes are listed yet. Add one and its calculation appears here.")}</p>`);
			const p = await frappe.call({ method: API + (floor ? "floor_preview" : "size_preview"), args: { config: e.config, width_mm: e.w, height_mm: e.h }, type: "GET" }).then((r) => r.message);
			if (floor) {
				if (!p.fits) return $c.html(`<p class="text-muted">${__("A tile this size is not piled on the floor by this row.")}</p>`);
				const tall = Math.max(p.tileWidthMm, p.tileHeightMm);
				$c.html(table([
					[__("Floor"), `${f(p.bayLengthMm)} x ${f(p.bayWidthMm)} mm`],
					...(p.method === "interlock" && p.boxesPerTier ? [[__("A full tier"), `${f(tall)} / ${f(p.boxThicknessMm)} = ${p.boxesPerTier} ${__("boxes (next tier turned a right angle)")}`]] : []),
					[__("One stack takes"), `${f(p.footprintAlongMm)} x ${f(p.footprintAcrossMm)} mm`],
					[__("Stacks that fit"), `${p.stacksAlong} x ${p.stacksAcross} = ${p.stacksFit}`],
					[__("Boxes in a stack"), String(p.boxesPerStack)],
					[__("Whole bay"), `${p.stacksFit} x ${p.boxesPerStack} = ${p.capacityBoxes.toLocaleString()} ${__("boxes")}`],
				]));
			} else {
				$c.html(table([
					[__("Slots along the length"), `(${f(p.bayLengthMm)} + ${f(p.slotGapMm)}) / (${f(p.tileWidthMm)} + ${f(p.slotGapMm)}) = ${p.slots}`],
					[__("Lower row across the width"), `${f(p.bayWidthMm)} / ${f(p.boxThicknessMm)} = ${p.lowerStackBoxes} ${__("boxes")}`],
					[__("Upper rows"), `${p.lowerStackBoxes} - ${p.backMarginBoxes} ${__("back")} - ${p.frontMarginBoxes} ${__("front")} = ${p.upperStackBoxes} ${__("boxes")}`],
					[__("Levels"), `(${f(p.bayHeightMm)} + ${f(p.topClearanceMm)}) / ${f(p.tileHeightMm)} = ${p.stacks}`],
					[__("One slot"), `${p.lowerStackBoxes} + ${p.upperStackBoxes} x ${Math.max(0, p.stacks - 1)} = ${p.boxesPerSlot} ${__("boxes")}`],
					[__("Whole bay"), `${p.slots} x ${p.boxesPerSlot} = ${p.capacityBoxes.toLocaleString()} ${__("boxes")}`],
				]));
			}
		}
		d.show();
		show();
	}

	// Not about a kind of bay: which bay series a lot may go to at all, by tile size or lot size.
	function series_rules() {
		const rows = configs.filter((c) => c.appliesTo === "series rule");
		return `<div style="margin:18px 0">
			<div class="flex justify-between" style="align-items:flex-end;margin-bottom:6px">
				<div style="max-width:760px"><h5 style="margin:0">${__("Which series a lot goes to")}</h5><div class="small text-muted">${__("Tiles go to floor or stand bays by size: a tile under the interlock size to floor bays, a size a stand row lists to stand bays. A rule here is an optional extra that narrows a lot to certain series. Delete a rule to lift it.")}</div></div>
				${can_edit ? `<button class="btn btn-primary btn-sm" data-add-rule>${__("Add rule")}</button>` : ""}
			</div>
			<table class="table table-bordered" style="background:var(--card-bg)">
				<thead><tr><th>${__("Rule")}</th><th>${__("Tiles under")}</th><th>${__("Lots up to")}</th><th>${__("Only these series")}</th><th></th></tr></thead>
				<tbody>${
					rows.length
						? rows
								.map(
									(c) => `<tr><td><b>${esc(c.name)}</b></td><td>${c.tilesUnderMm ? esc(c.tilesUnderMm) + " mm" : "—"}</td>
									<td>${c.lotUpToBoxes ? esc(c.lotUpToBoxes) + " " + __("boxes") : "—"}</td><td>${esc(c.series)}</td>
									<td style="white-space:nowrap">${can_edit ? `<a data-rule="${esc(c.id)}" style="cursor:pointer">${__("Edit")}</a> · <a data-del="${esc(c.id)}" style="cursor:pointer">${__("Delete")}</a>` : ""}</td></tr>`
								)
								.join("")
						: `<tr><td colspan="5" class="text-muted text-center">${__("No rules: any series may be offered.")}</td></tr>`
				}</tbody></table></div>`;
	}

	// How a lot is kept once it has a bay. One set of figures for the whole warehouse, not rows per kind of bay.
	// The server keeps these lists as one "300x600=20" per line; the dialog edits them as rows.
	function limits_rows(text) {
		return String(text || "").split(/\r?\n/).map((line) => line.match(/^\s*([\d.]+)\s*[xX*\u00d7]\s*([\d.]+)\s*=\s*([\d.]+)\s*$/))
			.filter(Boolean).map((m) => ({ width: Number(m[1]), height: Number(m[2]), boxes: Number(m[3]) }));
	}

	function limits_text(rows) {
		return (rows || []).filter((r) => r.width > 0 && r.height > 0 && r.boxes > 0).map((r) => `${r.width}x${r.height}=${r.boxes}`).join("\n");
	}

	function edit_rule(config) {
		const d = new frappe.ui.Dialog({
			title: config ? __("Edit {0}", [config.name]) : __("Add rule"),
			fields: [
				{ fieldname: "name", fieldtype: "Data", label: __("Name"), reqd: 1, read_only: config ? 1 : 0, default: config?.name },
				{ fieldname: "tiles", fieldtype: "Float", label: __("Tiles under (mm)"), default: config?.tilesUnderMm, description: __("Longest side. 3 ft is 914. Empty: any tile.") },
				{ fieldname: "lot", fieldtype: "Int", label: __("Lots up to (boxes)"), default: config?.lotUpToBoxes, description: __("Empty: any quantity.") },
				{ fieldname: "series", fieldtype: "Data", label: __("Only these bay series"), reqd: 1, default: config?.series, description: __("For example C, D") },
			],
			primary_action_label: __("Save"),
			primary_action: async (v) => {
				const patch = { tilesUnderMm: v.tiles || null, lotUpToBoxes: v.lot || null, series: v.series };
				if (config) await frappe.xcall(API + "update_bay_config", { config: config.id, patch });
				else
					await frappe.xcall(API + "create_bay_config", {
						name: v.name, applies_to: "series rule", match_by_height: 0,
						tiles_under_mm: patch.tilesUnderMm, lot_up_to_boxes: patch.lotUpToBoxes, series: v.series,
					});
				d.hide();
				load();
			},
		});
		d.show();
	}

	function edit(section, config) {
		const d = new frappe.ui.Dialog({
			title: config ? __("Edit {0}", [config.name]) : section.add,
			size: "large",
			fields: [
				{ fieldname: "name", fieldtype: "Data", label: __("Name"), reqd: 1, read_only: config ? 1 : 0, default: config?.name },
				...(section.show_height
					? [{ fieldname: "height", fieldtype: "Float", label: __("Bay height (mm)"), reqd: 1, default: config?.bayHeightMm, description: __("7 ft 8 in is 2336.8") }]
					: []),
				...(section.show_wall
					? [
							{ fieldname: "wall_boxes", fieldtype: "Int", label: __("Boxes one wall bay holds"), reqd: 1, default: config?.wallMaxBoxes || 8 },
							{ fieldname: "series", fieldtype: "Data", label: __("Series that have a wall bay"), reqd: 1, default: config?.series || "A, B", description: __("For example A, B") },
						]
					: []),
				...(section.show_floor
					? [
							{ fieldname: "method", fieldtype: "Select", label: __("Stacking method"), options: "Interlocked\nFlat", reqd: 1, default: config?.floorMethod || "Interlocked", description: __("Interlocked: small tiles, boxes on edge in tiers. Flat: boxes lie flat in stacks. A lot uses the row that fits its tile size.") },
							{ fieldname: "series", fieldtype: "Data", label: __("Series that are floor bays"), default: config?.series ?? "C, D", description: __("Main bays in these series are floor bays (no height, no margins) unless a bay is set to Stand placement. For example C, D.") },
							{ fieldname: "below", fieldtype: "Int", label: __("Interlock tiles under (mm)"), default: config?.interlockBelowMm, depends_on: "eval:doc.method=='Interlocked'", description: __("Longest side. A 600x600 tile is under 610, so it is interlocked. Empty uses the site default.") },
							{ fieldname: "pile", fieldtype: "Float", label: __("Highest pile (mm)"), default: config?.floorMaxPileMm, depends_on: "eval:doc.method=='Interlocked'", description: __("How high boxes may be piled. Empty uses the site default.") },
							{ fieldname: "stack_boxes", fieldtype: "Int", label: __("Most boxes in a stack"), default: config?.floorStackBoxes, description: __("Empty uses the site default.") },
							{
								fieldname: "limits", fieldtype: "Table", label: __("Sizes with their own limit"), cannot_add_rows: false, in_place_edit: true,
								description: __("Interlocked: boxes in one tier of that size. Flat: sizes kept flat with their own most boxes in a stack."),
								data: limits_rows(config?.floorSizeLimits),
								fields: [
									{ fieldname: "width", label: __("Width (mm)"), fieldtype: "Float", in_list_view: 1, reqd: 1, columns: 2 },
									{ fieldname: "height", label: __("Height (mm)"), fieldtype: "Float", in_list_view: 1, reqd: 1, columns: 2 },
									{ fieldname: "boxes", label: __("Boxes"), fieldtype: "Int", in_list_view: 1, reqd: 1, columns: 2 },
								],
							},
						]
					: []),
				{ fieldname: "highest", fieldtype: "Float", label: __("Highest tile (mm)"), default: config?.highestTileMm, description: __("The long side. Empty means no limit.") },
				{
					fieldname: "sizes", fieldtype: "Table", label: __("Tile sizes this bay takes (width x height, mm)"), cannot_add_rows: false, in_place_edit: true,
					data: (config?.sizes || []).map((s) => ({ width: s.widthMm, height: s.heightMm })),
					fields: [
						{ fieldname: "width", fieldtype: "Float", label: __("Width (mm)"), in_list_view: 1, reqd: 1 },
						{ fieldname: "height", fieldtype: "Float", label: __("Height (mm)"), in_list_view: 1, reqd: 1 },
					],
				},
			],
			primary_action_label: __("Save"),
			primary_action: async (v) => {
				const sizes = (v.sizes || []).filter((r) => r.width && r.height).map((r) => ({ widthMm: r.width, heightMm: r.height }));
				const height = section.show_height ? v.height : null;
				if (config) {
					await frappe.xcall(API + "update_bay_config", {
						config: config.id,
						patch: { bayHeightMm: height, highestTileMm: v.highest || null, sizes, ...(section.show_wall ? { wallMaxBoxes: v.wall_boxes, series: v.series } : {}), ...(section.show_floor ? { floorMethod: v.method, interlockBelowMm: v.method === "Interlocked" ? v.below || null : null, floorMaxPileMm: v.method === "Interlocked" ? v.pile || null : null, floorStackBoxes: v.stack_boxes || null, floorSizeLimits: limits_text(v.limits), series: v.series || "" } : {}) },
					});
				} else {
					await frappe.xcall(API + "create_bay_config", {
						name: v.name,
						applies_to: section.preset.appliesTo,
						bay_height_mm: height,
						highest_tile_mm: v.highest || null,
						match_by_height: section.preset.matchByHeight,
						extra_support: section.preset.extraSupport,
						sizes,
						...(section.show_wall ? { wall_max_boxes: v.wall_boxes, series: v.series } : {}),
						...(section.show_floor ? { floor_method: v.method, interlock_below_mm: v.method === "Interlocked" ? v.below || null : null, floor_max_pile_mm: v.method === "Interlocked" ? v.pile || null : null, floor_stack_boxes: v.stack_boxes || null, floor_size_limits: limits_text(v.limits), series: v.series || "" } : {}),
					});
				}
				d.hide();
				load();
			},
		});
		d.show();
	}

	async function load() {
		$body.html(`<p class="text-muted text-center">${__("Loading…")}</p>`);
		configs = (await frappe.call({ method: API + "list_bay_configs", type: "GET" })).message;
		draw();
	}

	wrapper.reload = load;
};

frappe.pages["dms-bay-configs"].on_page_show = (wrapper) => wrapper.reload && wrapper.reload();
