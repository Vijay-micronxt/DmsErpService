// The staff app's Bay Configuration screen in ERP Desk: the tile sizes each kind of bay takes, in one section
// per kind (by height, extra support, buffer). Same rows as the Bay Configuration list; this just groups them.

frappe.pages["dms-bay-configs"].on_page_load = (wrapper) => {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Bay Configuration"), single_column: true });
	const esc = (value) => frappe.utils.escape_html(String(value ?? ""));
	const API = "dms_erp.warehouse.bay_config_api.";
	const IN = 25.4;
	let configs = [];
	let stacking = {};
	const TEXT_KEYS = ["flatExceptions", "interlockPerTier"];
	const STACKING = [
		["interlockBelowMm", __("Interlock tiles under (mm)"), __("Longest side. A 600x600 tile is under 610, so it is interlocked.")],
		["interlockStackBoxes", __("Most boxes in an interlocked stack"), ""],
		["interlockMaxHeightMm", __("Highest interlocked pile (mm)"), ""],
		["interlockPerTier", __("Boxes in one interlocked tier"), __("One per line: width x height = boxes, for example 300x600=20. Count one tier at the warehouse first.")],
		["flatStackBoxes", __("Most boxes in a flat stack"), ""],
		["standFromMm", __("Stand only from (mm)"), __("Tiles this tall or taller are never laid flat.")],
		["flatExceptions", __("Sizes kept flat with their own limit"), __("One per line: width x height = boxes. Add 600x600=50 to stack that size flat.")],
	];

	const ft_in = (mm) => {
		if (!mm) return "—";
		const total = Math.round(mm / IN);
		const inch = total % 12;
		return inch ? `${Math.floor(total / 12)} ft ${inch} in` : `${Math.floor(total / 12)} ft`;
	};

	const SECTIONS = [
		{
			key: "height", title: __("Bays by height"), add: __("Add height"), show_height: true, show_flat: true,
			description: __("Plain stand bays. A main bay uses the row for its height (7 ft 8 in, 6 ft 4 in, 10 ft 3 in) unless another is chosen on the bay."),
			has: (c) => c.appliesTo === "stand" && !c.extraSupport,
			preset: { appliesTo: "stand", extraSupport: 0, matchByHeight: 1 },
		},
		{
			key: "extra", title: __("Extra support bays"), add: __("Add extra support type"), show_height: true,
			description: __("Bays built with extra support (A21, A22, B16, B17). They take other sizes than a plain bay of the same height, and only apply to the bays they are chosen on."),
			has: (c) => c.appliesTo === "stand" && c.extraSupport,
			preset: { appliesTo: "stand", extraSupport: 1, matchByHeight: 0 },
		},
		{
			key: "buffer", title: __("Buffer bays"), add: __("Add buffer configuration"), show_height: false,
			description: __("What buffer bays take. A buffer bay is also only used for small lots of tiles under 4 ft."),
			has: (c) => c.appliesTo === "buffer",
			preset: { appliesTo: "buffer", extraSupport: 0, matchByHeight: 0 },
		},
		{
			key: "wall", title: __("Wall bays"), add: __("Add wall configuration"), show_height: false, show_wall: true,
			description: __("The strip between two bays in the A and B series, where a small lot is stacked starting at the wall. It holds the number of boxes set here, and takes only the tile sizes listed (none listed: any size). Never a buffer bay."),
			has: (c) => c.appliesTo === "wall",
			preset: { appliesTo: "wall", extraSupport: 0, matchByHeight: 0 },
		},
		{
			key: "floor", title: __("Floor bays"), add: __("Add floor configuration"), show_height: false, show_floor: true,
			description: __("Bays with no stand (C and D): short tiles lie flat or interlocked, and a tile of 6 ft or more is never put here. No bay height is needed. Pick this on the bay itself. The pile height and boxes a stack apply to the bays it is picked on; empty uses the figures in How tiles are stacked."),
			has: (c) => c.appliesTo === "floor",
			preset: { appliesTo: "floor", extraSupport: 0, matchByHeight: 0 },
		},
	];

	const $body = $('<div style="padding:12px 0"></div>').appendTo(page.body);
	page.set_primary_action(__("Refresh"), () => load());

	const size_text = (s) => `${s.widthMm} x ${s.heightMm}`;

	function draw() {
		$body.html(
			`<p class="text-muted small" style="max-width:760px">${__("Each kind of bay takes only the tile sizes listed here, and nothing taller than its highest tile. A tile may stand a little over the bay's own height, up to the highest tile.")}</p>` +
				SECTIONS.map((section) => {
					const rows = configs.filter(section.has);
					return `<div style="margin:18px 0">
						<div class="flex justify-between" style="align-items:flex-end;margin-bottom:6px">
							<div style="max-width:760px"><h5 style="margin:0">${esc(section.title)}</h5><div class="small text-muted">${esc(section.description)}</div></div>
							<button class="btn btn-primary btn-sm" data-add="${section.key}">${esc(section.add)}</button>
						</div>
						<table class="table table-bordered" style="background:var(--card-bg)">
							<thead><tr><th>${__("Configuration")}</th>${section.show_height ? `<th>${__("Bay height")}</th>` : ""}${section.show_wall ? `<th>${__("Boxes held")}</th><th>${__("Series")}</th>` : ""}${section.show_flat ? `<th>${__("Short tiles")}</th>` : ""}${section.show_floor ? `<th>${__("Highest pile")}</th><th>${__("Boxes a stack")}</th>` : ""}<th>${__("Highest tile")}</th><th>${__("Tile sizes (mm)")}</th><th>${__("Bays")}</th><th></th></tr></thead>
							<tbody>${
								rows.length
									? rows
											.map(
												(c) => `<tr><td><b>${esc(c.name)}</b></td>${section.show_height ? `<td>${esc(ft_in(c.bayHeightMm))}</td>` : ""}
												${section.show_wall ? `<td>${esc(c.wallMaxBoxes ?? "—")}</td><td>${esc(c.series)}</td>` : ""}
												${section.show_flat ? `<td>${c.refuseFlatTiles ? __("Refused") : __("Allowed")}</td>` : ""}
												${section.show_floor ? `<td>${c.floorMaxPileMm ? esc(c.floorMaxPileMm) + " mm" : __("Settings")}</td><td>${esc(c.floorStackBoxes ?? __("Settings"))}</td>` : ""}
												<td>${c.highestTileMm ? esc(c.highestTileMm) + " mm" : __("No limit")}</td>
												<td>${c.sizes.length ? c.sizes.map((s) => `<span class="indicator-pill gray" style="margin:2px">${esc(size_text(s))}</span>`).join("") : `<span class="text-muted">${__("Any size")}</span>`}</td>
												<td>${esc(c.baysChosen)}</td>
												<td style="white-space:nowrap"><a data-edit="${esc(c.id)}" data-section="${section.key}" style="cursor:pointer">${__("Edit")}</a> · <a data-del="${esc(c.id)}" style="cursor:pointer">${__("Delete")}</a></td></tr>`
											)
											.join("")
									: `<tr><td colspan="8" class="text-muted text-center">${__("None yet.")}</td></tr>`
							}</tbody></table></div>`;
				}).join("") + series_rules() + stacking_rules()
		);
		$body.find("[data-stacking]").on("click", edit_stacking);
		$body.find("[data-rule]").on("click", function () {
			edit_rule(configs.find((c) => c.id === $(this).attr("data-rule")));
		});
		$body.find("[data-add-rule]").on("click", () => edit_rule(null));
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

	// Not about a kind of bay: which bay series a lot may go to at all, by tile size or lot size.
	function series_rules() {
		const rows = configs.filter((c) => c.appliesTo === "series rule");
		return `<div style="margin:18px 0">
			<div class="flex justify-between" style="align-items:flex-end;margin-bottom:6px">
				<div style="max-width:760px"><h5 style="margin:0">${__("Which series a lot goes to")}</h5><div class="small text-muted">${__("A lot that matches a rule is offered those bay series only, and what doesn't fit there is left unplaced. Delete a rule to lift it.")}</div></div>
				<button class="btn btn-primary btn-sm" data-add-rule>${__("Add rule")}</button>
			</div>
			<table class="table table-bordered" style="background:var(--card-bg)">
				<thead><tr><th>${__("Rule")}</th><th>${__("Tiles under")}</th><th>${__("Lots up to")}</th><th>${__("Only these series")}</th><th></th></tr></thead>
				<tbody>${
					rows.length
						? rows
								.map(
									(c) => `<tr><td><b>${esc(c.name)}</b></td><td>${c.tilesUnderMm ? esc(c.tilesUnderMm) + " mm" : "—"}</td>
									<td>${c.lotUpToBoxes ? esc(c.lotUpToBoxes) + " " + __("boxes") : "—"}</td><td>${esc(c.series)}</td>
									<td style="white-space:nowrap"><a data-rule="${esc(c.id)}" style="cursor:pointer">${__("Edit")}</a> · <a data-del="${esc(c.id)}" style="cursor:pointer">${__("Delete")}</a></td></tr>`
								)
								.join("")
						: `<tr><td colspan="5" class="text-muted text-center">${__("No rules: any series may be offered.")}</td></tr>`
				}</tbody></table></div>`;
	}

	// How a lot is kept once it has a bay. One set of figures for the whole warehouse, not rows per kind of bay.
	function stacking_rules() {
		return `<div style="margin:18px 0">
			<div class="flex justify-between" style="align-items:flex-end;margin-bottom:6px">
				<div style="max-width:760px"><h5 style="margin:0">${__("How tiles are stacked")}</h5><div class="small text-muted">${__("Shown with each bay suggestion. Interlocked boxes stand on edge: two groups a tier at right angles, swapping sides on the next tier.")}</div></div>
				<button class="btn btn-primary btn-sm" data-stacking>${__("Edit")}</button>
			</div>
			<table class="table table-bordered" style="background:var(--card-bg)"><tbody>${STACKING.map(
				([key, label]) => `<tr><td style="width:45%">${esc(label)}</td><td style="white-space:pre-line">${esc(stacking[key])}</td></tr>`
			).join("")}</tbody></table></div>`;
	}

	function edit_stacking() {
		const d = new frappe.ui.Dialog({
			title: __("How tiles are stacked"),
			fields: STACKING.map(([key, label, description]) => ({
				fieldname: key, label, description, reqd: TEXT_KEYS.includes(key) ? 0 : 1, default: stacking[key],
				fieldtype: TEXT_KEYS.includes(key) ? "Small Text" : "Int",
			})),
			primary_action_label: __("Save"),
			primary_action: async (v) => {
				await frappe.xcall(API + "update_stacking_rules", { patch: { ...v, ...Object.fromEntries(TEXT_KEYS.map((key) => [key, v[key] || ""])) } });
				d.hide();
				load();
			},
		});
		d.show();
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
							{ fieldname: "pile", fieldtype: "Float", label: __("Highest pile (mm)"), default: config?.floorMaxPileMm, description: __("How high boxes may be piled. Empty uses the figure in How tiles are stacked.") },
							{ fieldname: "stack_boxes", fieldtype: "Int", label: __("Most boxes in a stack"), default: config?.floorStackBoxes, description: __("Flat or interlocked. Empty uses the figures in How tiles are stacked.") },
						]
					: []),
				...(section.show_flat
					? [{ fieldname: "refuse_flat", fieldtype: "Check", label: __("Refuse short tiles"), default: config ? (config.refuseFlatTiles ? 1 : 0) : 0, description: __("Tick on tall bays: a tile of 4 ft or less is refused unless its size is listed below.") }]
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
						patch: { bayHeightMm: height, highestTileMm: v.highest || null, sizes, ...(section.show_wall ? { wallMaxBoxes: v.wall_boxes, series: v.series } : {}), ...(section.show_flat ? { refuseFlatTiles: v.refuse_flat ? 1 : 0 } : {}), ...(section.show_floor ? { floorMaxPileMm: v.pile || null, floorStackBoxes: v.stack_boxes || null } : {}) },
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
						...(section.show_flat ? { refuse_flat_tiles: v.refuse_flat ? 1 : 0 } : {}),
						...(section.show_floor ? { floor_max_pile_mm: v.pile || null, floor_stack_boxes: v.stack_boxes || null } : {}),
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
		stacking = (await frappe.call({ method: API + "get_stacking_rules", type: "GET" })).message;
		draw();
	}

	wrapper.reload = load;
};

frappe.pages["dms-bay-configs"].on_page_show = (wrapper) => wrapper.reload && wrapper.reload();
