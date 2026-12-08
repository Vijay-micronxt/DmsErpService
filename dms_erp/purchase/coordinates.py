"""Latitude/longitude checks for the points route planning draws and drives between.

Checked on the document, not in one endpoint, so ERP Desk, the staff app and data import are all
held to it. A pair typed the wrong way round is the case that matters: it is two perfectly good
numbers, and it only shows up later as a route that can't be worked out.
"""

import frappe
from frappe import _
from frappe.utils import flt

# Rough extent of India as (latitude, longitude). The two ranges don't overlap, so a point that
# lands inside them only once exchanged was typed the wrong way round.
INDIA = ((6.0, 38.0), (68.0, 98.0))


def coordinate_problem(latitude, longitude, country: str | None = None) -> str | None:
	"""What is wrong with the pair, or None. Pure apart from translation."""
	lat, lng = flt(latitude), flt(longitude)
	if not -90 <= lat <= 90:
		return _("Latitude must be between -90 and 90.")
	if not -180 <= lng <= 180:
		return _("Longitude must be between -180 and 180.")
	(lat_low, lat_high), (lng_low, lng_high) = INDIA
	# Only for a site set up in India: elsewhere the same numbers can be a real place.
	if country == "India" and lng_low <= lat <= lng_high and lat_low <= lng <= lat_high:
		return _("Latitude and longitude look swapped. Latitude is the smaller number here, e.g. 13.04, 77.67.")
	return None


def _site_country() -> str | None:
	"""A site brought in from Tally can have no country in its settings, only on its company."""
	country = frappe.db.get_single_value("System Settings", "country")
	if country:
		return country
	companies = frappe.get_all("Company", pluck="country", limit=1, order_by="creation")
	return companies[0] if companies else None


def check_pair(doc, latitude_field: str, longitude_field: str):
	# Only when touched, so an old bad pin doesn't block editing the rest of the record.
	if not (doc.has_value_changed(latitude_field) or doc.has_value_changed(longitude_field)):
		return
	problem = coordinate_problem(doc.get(latitude_field), doc.get(longitude_field), _site_country())
	if problem:
		frappe.throw(problem, frappe.ValidationError)


def check_supplier(doc, method=None):
	check_pair(doc, "custom_latitude", "custom_longitude")
