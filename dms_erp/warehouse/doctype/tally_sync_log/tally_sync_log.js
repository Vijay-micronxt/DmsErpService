// Frappe puts the site's time zone ("Asia/Kolkata") under every date-time field unless the field says
// hide_timezone. These fields show the site's own time, which is the one staff expect, so the note is only noise.
// A field's own description is kept; only the zone line is taken out. (A field cannot carry this in its JSON:
// hide_timezone is read from the form control, not stored on the field.)
function hide_timezone_hint(frm, fieldnames) {
	fieldnames.forEach((name) => {
		const control = frm.fields_dict[name];
		if (!control) return;
		control.df.hide_timezone = 1;
		const zone = control.get_user_time_zone ? control.get_user_time_zone() : "";
		const own = (control.df.description || "")
			.split("<br>")
			.filter((part) => part.trim() && part.trim() !== zone)
			.join("<br>");
		control.df.description = own || "";
		control.$wrapper.find(".help-box").html(own ? __(own, null, control.df.parent) : "");
		control._description = control.df.description;
	});
}

frappe.ui.form.on("Tally Sync Log", {
	refresh(frm) {
		hide_timezone_hint(frm, ["last_tried"]);
	},
});
