"""WhatsApp Auto-Reply moves off DMS Sales Settings onto its own WhatsApp
Settings doctype -- same checkbox, same default, just relocated. Carries over
whatever this site already has saved (pacific-inc.storenxt.in has -- the
auto-reply is live there) rather than silently resetting it to the default.
"""

import frappe


def execute():
	rows = frappe.db.sql(
		"select value from `tabSingles` where doctype = 'DMS Sales Settings' and field = 'whatsapp_auto_reply_send_enabled'"
	)
	if rows:
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_auto_reply_send_enabled", rows[0][0], update_modified=False)
	frappe.db.sql("delete from `tabSingles` where doctype = 'DMS Sales Settings' and field = 'whatsapp_auto_reply_send_enabled'")
