"""Rows read for a whole page at once, shaped like the documents the serializers were written for.

A list endpoint used to `frappe.get_doc` every row it returned, and a loaded document reads its header and
every child table (a Purchase Order alone is six queries, an Inquiry two plus its prices). Reading the
page's headers and the rows of the one child table a serializer needs is two queries for any number of
documents. These helpers make what comes back look enough like a loaded document that the same serializer
can run on it, so the list and the single-document endpoints never describe a record differently."""

import frappe
from frappe.utils import cint, flt

_KEYS_WITHOUT_A_FIELD = {"name", "creation", "modified", "idx", "parent", "owner", "docstatus"}
_WHOLE_NUMBERS = ("Int", "Check")
_DECIMALS = ("Float", "Currency", "Percent")


class Loaded:
	"""A document's worth of plain attributes. Not a frappe._dict: that cannot carry the `items` a document
	has, because dict.items would shadow it. A field the site does not have reads None, as it does on a
	loaded document through .get()."""

	def __init__(self, **fields):
		self.__dict__.update(fields)

	def get(self, key, default=None):
		return self.__dict__.get(key, default)

	def __getattr__(self, key):
		if key.startswith("__"):
			raise AttributeError(key)
		# anything else is a field this site lacks: it reads None (the implicit return), as .get() does


def fetch_rows(doctype: str, fields: list[str], filters, order_by: str | None = None) -> list:
	"""`frappe.get_all` for `fields` of `doctype`, with the two differences from a loaded document removed:
	a NULL number reads 0 rather than None (a serializer multiplying by it would otherwise fail), and a field
	this site does not have is left out rather than breaking the query (it then reads None)."""
	meta = frappe.get_meta(doctype)
	wanted = [f for f in dict.fromkeys(fields) if f in _KEYS_WITHOUT_A_FIELD or meta.has_field(f)]
	rows = frappe.get_all(doctype, filters=filters, fields=wanted, order_by=order_by or "creation asc", limit_page_length=0)
	cast = {}
	for f in wanted:
		df = meta.get_field(f)
		if df and df.fieldtype in _WHOLE_NUMBERS:
			cast[f] = cint
		elif df and df.fieldtype in _DECIMALS:
			cast[f] = flt
	for row in rows:
		for f, fn in cast.items():
			row[f] = fn(row.get(f))
	return rows
