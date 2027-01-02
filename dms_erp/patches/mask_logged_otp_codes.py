"""Blank the dealer login codes that were written into the WhatsApp message log.

request_otp used to log "Your Pacific Inc verification code is 123456", and that log is shown on the dealer's page
to every staff user. A code expires in five minutes, so the old ones are of no use for signing in, but they were
still a record of how codes are made and of whose phone they went to. New codes are logged without the number
(auth.dealer_api.request_otp); this replaces the ones already there with the same note.
"""

import frappe

NOTE = "A verification code was sent to the dealer's WhatsApp. It expires in 5 minutes."


def execute():
	frappe.db.sql(
		"""update `tabWhatsApp Message` set text = %s
		where direction = 'Outbound' and text like 'Your Pacific Inc verification code is %%'""",
		NOTE,
	)
