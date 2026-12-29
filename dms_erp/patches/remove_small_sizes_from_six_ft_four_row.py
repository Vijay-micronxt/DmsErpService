"""Tiles under the interlock size (600 and under) go to floor bays, so the 6 ft 4 in stand row no longer lists 600x600
and 300x600 (client instruction). Only those two sizes are removed, and only if still there."""

import frappe

NAME = "6 ft 4 in stand"
GONE = {(600, 600), (300, 600)}


def execute():
	if not frappe.db.exists("Bay Configuration", NAME):
		return
	doc = frappe.get_doc("Bay Configuration", NAME)
	keep = [r for r in doc.sizes if tuple(sorted((round(r.width_mm), round(r.height_mm)))) not in GONE]
	if len(keep) != len(doc.sizes):
		doc.set("sizes", keep)
		doc.save(ignore_permissions=True)
