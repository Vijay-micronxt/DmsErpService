// Quantities in Desk the way the warehouse counts them: "3 Box 2 pcs", not 3.222222.
// Only what is drawn changes -- the stored value, the box a number is typed into, report total rows
// and exports stay plain numbers. See dms_erp/catalog/box_qty.py for the rule.

(() => {
	// Quantities whose names do not say "qty": ERPNext's stock fields and our own report columns.
	const STOCK_NAMES =
		"available|on_order|avg_sales|missed_demand|pending_inquiries|moq|suggested|company_total_stock|current_stock|" +
		"boxes|total_boxes|custom_moq|custom_production_moq|opening_stock|safety_stock|warehouse_reorder_level|reorder_level|re_order_level";
	const QTY_FIELD = new RegExp(`(^|_)(qty|quantity)($|_)|^(reserved_stock|qty_after_transaction|${STOCK_NAMES})$`);
	// Counted in the item's stock unit whatever unit the row was entered in.
	const IN_STOCK_UNIT = new RegExp(
		`^(stock_qty|actual_qty|projected_qty|qty_after_transaction|reserved_stock|bal_qty|in_qty|out_qty|opening_qty|${STOCK_NAMES})$`
	);
	const isBox = (uom) => !uom || /^box(es)?$/i.test(uom);

	// (boxes, loose pieces) as text. Pieces are counted whole first, so 70.999999 is 71 boxes.
	function boxAndPieces(qty, perBox) {
		const total = Math.round(Math.abs(qty) * perBox);
		return { boxes: Math.floor(total / perBox), loose: total % perBox, negative: qty < 0 && total > 0 };
	}

	function join(boxes, loose) {
		const box = `${boxes.toLocaleString("en-IN", { maximumFractionDigits: 2 })} Box`;
		if (!loose) return box;
		return boxes ? `${box} ${loose} pcs` : `${loose} pcs`;
	}

	// A document's Total Quantity: only its own lines can say how many pieces are loose.
	function totalText(doc, pieces) {
		const rows = (doc.items || []).filter((row) => row.item_code);
		if (!rows.some((row) => pieces[row.item_code] && isBox(row.uom))) return null;
		let boxes = 0;
		let loose = 0;
		const others = {};
		// Added up per item before splitting, as in box_qty.total_text.
		const split = {};
		for (const row of rows) {
			const qty = Number(row.qty) || 0;
			if (!isBox(row.uom)) others[row.uom] = (others[row.uom] || 0) + qty;
			else if (!pieces[row.item_code]) boxes += qty;
			else split[row.item_code] = (split[row.item_code] || 0) + qty;
		}
		for (const [item, qty] of Object.entries(split)) {
			const part = boxAndPieces(qty, pieces[item]);
			const sign = part.negative ? -1 : 1;
			boxes += sign * part.boxes;
			loose += sign * part.loose;
		}
		const rest = Object.entries(others).map(([uom, qty]) => `${Number(qty.toFixed(2))} ${uom}`);
		return [join(boxes, loose), ...rest].join(" + ");
	}

	function boxText(value, df, doc) {
		const pieces = frappe.boot && frappe.boot.dms_pieces_per_box;
		if (!pieces || !df || !doc || !QTY_FIELD.test(df.fieldname || "")) return null;
		if (df.fieldname === "total_qty") return totalText(doc, pieces);
		const item = doc.item_code || doc.item || (doc.doctype === "Item" ? doc.name : null) || (doc.parenttype === "Item" ? doc.parent : null);
		const perBox = pieces[item];
		// A list view hands over "" for a stored zero.
		const raw = value === "" && doc[df.fieldname] === 0 ? 0 : value;
		const qty = Number(raw);
		if (raw === null || raw === "" || !Number.isFinite(qty)) return null;
		// No pieces per box to split by (or a total across items): still never ERPNext's six decimals.
		if (!perBox) return qty.toLocaleString("en-IN", { maximumFractionDigits: 2 });
		const uom = IN_STOCK_UNIT.test(df.fieldname) ? doc.stock_uom : doc.uom || doc.stock_uom;
		if (!isBox(uom)) return null;
		const part = boxAndPieces(qty, perBox);
		return (part.negative ? "-" : "") + join(part.boxes, part.loose);
	}

	// For screens that draw their own lists (bay map, scanning).
	frappe.provide("dms_erp");
	dms_erp.qty_text = (lines) => {
		const pieces = (frappe.boot && frappe.boot.dms_pieces_per_box) || {};
		const items = lines.map((line) => ({ item_code: line.item, qty: line.qty }));
		const total = items.reduce((sum, row) => sum + (Number(row.qty) || 0), 0);
		return totalText({ items }, pieces) || `${Number(total.toFixed(2)).toLocaleString("en-IN")} Box`;
	};

	const formatters = frappe.form.formatters;
	const plain = formatters.Float;
	formatters.Float = function (value, df, options, doc) {
		const text = boxText(value, df, doc);
		return text === null ? plain.apply(this, arguments) : formatters._right(text, options);
	};
})();
