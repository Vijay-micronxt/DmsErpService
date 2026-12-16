"""Make sure the client's two buildings exist: Godown No 256/6 Kalkere (A and B bays) and Godown No 256/7 Kalkere
(C and D bays). A site migrated from Tally already has both, and nothing is created there.

Only creates them; no existing bay is moved, because re-parenting a bay on a live site is the client's
decision (do it from Bay Master or the bay sheet's Parent Warehouse column)."""

from dms_erp.warehouse.setup import create_physical_warehouses


def execute():
	create_physical_warehouses()
