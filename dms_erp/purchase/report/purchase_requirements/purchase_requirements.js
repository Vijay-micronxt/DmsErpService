frappe.query_reports["Purchase Requirements"] = {
	filters: [
		{ fieldname: "supplier", label: __("Default Supplier"), fieldtype: "Link", options: "Supplier" },
		{ fieldname: "item_group", label: __("Item Group"), fieldtype: "Link", options: "Item Group" },
		{ fieldname: "urgency", label: __("Urgency"), fieldtype: "Select", options: "\nCritical\nHigh\nMedium\nLow\nHealthy" },
		{ fieldname: "only_needs_attention", label: __("Only items needing attention"), fieldtype: "Check", default: 1 },
	],
	formatter(value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (column.fieldname === "urgency" && data) {
			const colour = { Critical: "red", High: "orange", Watch: "blue" }[data.urgency];
			if (colour) value = `<span class="indicator-pill ${colour}">${data.urgency}</span>`;
		}
		return value;
	},
};
