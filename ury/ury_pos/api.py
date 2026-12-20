from datetime import timedelta

import frappe
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import (
	get_invoices,
	make_closing_entry_from_opening,
)
from erpnext.accounts.doctype.pos_invoice.pos_invoice import get_stock_availability
from frappe import _
from frappe.query_builder import DocType
from frappe.utils import (
	flt,
	get_datetime,
	now_datetime,
	strip_html_tags,
	time_diff_in_seconds,
)

UMI = DocType("URY Menu Item")
IT = DocType("Item")


@frappe.whitelist()
def get_current_user_info():
	"""Return authoritative identity data for the authenticated POS user."""
	user = frappe.session.user
	if user == "Guest":
		frappe.throw(_("You must be logged in to access the POS"), frappe.AuthenticationError)

	return {
		"name": user,
		"full_name": frappe.db.get_value("User", user, "full_name") or user,
		"roles": frappe.get_roles(user),
	}


@frappe.whitelist()
def getTable(room):
	branch_name = getBranch()
	tables = frappe.get_all(
		"URY Table",
		fields=[
			"name",
			"occupied",
			"latest_invoice_time",
			"is_take_away",
			"restaurant_room",
			"table_shape",
		],
		filters={
			"branch": branch_name,
			"restaurant_room": room,
		},
	)
	return tables


@frappe.whitelist()
def getRestaurantMenu(pos_profile, room=None, order_type=None):
	"""
	Retrieves the restaurant menu items based on the provided POS profile, room, and order type.

	This function determines the appropriate menu for a restaurant by considering the user's role,
	the POS profile, the selected room, and the order type. It fetches menu items, checks their
	availability (including stock levels and QSR item groups), and filters out unavailable items
	if specified in the POS profile settings.

	Args:
		pos_profile (str): The name of the POS Profile to use for menu selection.
		room (str, optional): The room identifier to fetch a room-specific menu. Defaults to None.
		order_type (str, optional): The order type (e.g., dine-in, takeaway) to fetch an order-type-specific menu. Defaults to None.

	Returns:
		dict: A dictionary containing:
			- "items": A list of menu items with their details and stock availability.
			- "modified_time": The last modified timestamp of the menu.
			- "name": The name of the selected menu.

	Raises:
		frappe.ValidationError: If no active menu is set for the restaurant.
	"""
	user_role = frappe.get_roles()
	pos_profile_doc = frappe.get_doc("POS Profile", pos_profile)

	cashier = any(
		role.role in user_role for role in pos_profile_doc.role_allowed_for_billing
	)
	branch_name = getBranch()
	restaurant = frappe.db.get_value("URY Restaurant", {"branch": branch_name}, "name")

	menu = None
	if cashier and order_type:
		order_type_wise_menu = frappe.db.get_value(
			"URY Restaurant", restaurant, "order_type_wise_menu"
		)

		if order_type_wise_menu:
			menu = frappe.db.get_value(
				"Order Type Menu",
				{"parent": restaurant, "order_type": order_type},
				"menu",
			)

	if not menu and room:
		room_wise_menu = frappe.db.get_value(
			"URY Restaurant", restaurant, "room_wise_menu"
		)

		if room_wise_menu:
			menu = frappe.db.get_value(
				"Menu for Room", {"parent": restaurant, "room": room}, "menu"
			)

	if not menu:
		menu = frappe.db.get_value("URY Restaurant", restaurant, "active_menu")

	if not menu:
		frappe.throw(
			_("Please set an active menu for Restaurant {0}").format(restaurant)
		)

	# --- Caching Logic ---
	# Cache the list of items to avoid heavy SQL Join every time.
	menu_structure_cache_key = f"rest_menu_items:{menu}"
	menu_items = frappe.cache().get_value(menu_structure_cache_key)

	if not menu_items:
		# Cache Miss: Run the SQL query
		menu_items = (
			frappe.qb.from_(UMI)
			.join(IT)
			.on(UMI.item == IT.name)
			.select(
				UMI.item,
				UMI.item_name,
				UMI.rate,
				UMI.special_dish,
				UMI.disabled,
				UMI.course,
				IT.image.as_("item_image"),
				IT.item_code.as_("item_code"),
				IT.default_bom,
				IT.item_group,
			)
			.where(UMI.parent == menu)
			.where(UMI.disabled == 0)
			.where(IT.disabled == 0)
		).run(as_dict=True)

		# Store the menu structure for 24 hours
		frappe.cache().set_value(
			menu_structure_cache_key, menu_items, expires_in_sec=86400
		)

	# Get QSR item groups for this POS Profile
	qsr_item_groups = get_qsr_item_groups(pos_profile)
	warehouse = pos_profile_doc.warehouse
	filtered_menu_items = []

	for item in menu_items:
		# Check if item belongs to QSR item groups
		if item.item_group in qsr_item_groups:
			stock_balance = "QSR"
		else:
			# Check stock only if item does not have a BOM
			stock_cache_key = f"item_stock:{warehouse}:{item.item_code}"
			stock_balance = frappe.cache().get_value(stock_cache_key)

			if stock_balance is None:
				# Cache Miss: Calculate stock and save for 1 hour
				stock_balance = get_stock_availability(
					item.item_code, pos_profile_doc.warehouse
				)[0]
				frappe.cache().set_value(
					stock_cache_key, stock_balance, expires_in_sec=3600
				)

		is_available = (
			stock_balance == "QSR" or stock_balance is None or stock_balance > 0
		)

		if pos_profile_doc.hide_unavailable_items:
			if is_available:
				item_data = item.copy()
				item_data["stock_balance"] = stock_balance
				filtered_menu_items.append(item_data)

		else:
			item_data = item.copy()
			item_data["stock_balance"] = stock_balance
			filtered_menu_items.append(item_data)

	modified = frappe.db.get_value("URY Menu", menu, "modified")

	return {"items": filtered_menu_items, "modified_time": modified, "name": menu}


@frappe.whitelist()
def invalidate_item_stock_cache(item_code, warehouse):
	"""Call this when a sale is made to force a stock refresh"""
	frappe.cache().delete_value(f"item_stock:{warehouse}:{item_code}")


@frappe.whitelist()
def clear_all_pos_cache():
	"""Wipes all menu and stock cache"""
	frappe.cache().delete_keys("rest_menu_items:")
	frappe.cache().delete_keys("item_stock:")
	return True


def invalidate_item_stock_cache(doc, method=None):
	"""
	Triggered by Stock Ledger Entry (SLE).
	Covers ALL stock-changing transactions in ERPNext.
	"""
	if doc.item_code and doc.warehouse:
		stock_key = f"item_stock:{doc.warehouse}:{doc.item_code}"
		frappe.cache().delete_value(stock_key)


def get_qsr_item_groups(pos_profile):
	from ury.ury.production_routing import get_qsr_item_groups as _get_qsr_item_groups

	return _get_qsr_item_groups(pos_profile)


@frappe.whitelist()
def getBranch():
	user = frappe.session.user
	sql_query = """
		SELECT b.branch
		FROM `tabURY User` AS a
		INNER JOIN `tabBranch` AS b ON a.parent = b.name
		WHERE a.user = %s
	"""
	branch_array = frappe.db.sql(sql_query, user, as_dict=True)
	if not branch_array:
		frappe.throw(
			_("User {0} is not associated with any Branch.").format(user)
		)

	return branch_array[0].get("branch")


@frappe.whitelist()
def getBranchRoom():
	user = frappe.session.user
	if user != "Administrator":
		return [
			{
				"name": None,
				"branch": None,
			}
		]

	sql_query = """
		SELECT b.branch , a.room
		FROM `tabURY User` AS a
		INNER JOIN `tabBranch` AS b ON a.parent = b.name
		WHERE a.user = %s
	"""

	branch_array = frappe.db.sql(sql_query, user, as_dict=True)

	if not branch_array:
		frappe.throw(
			"User is not linked to any branch. Please contact your administrator."
		)

	branch_name = branch_array[0].get("branch")
	room_name = branch_array[0].get("room")

	if not branch_name:
		frappe.throw(
			"Branch information is missing for the user. Please contact your administrator."
		)

	if not room_name:
		frappe.throw(
			"No room assigned to this user. Please contact your administrator."
		)

	return [
		{
			"name": room_name,
			"branch": branch_name,
		}
	]


@frappe.whitelist()
def getRoom():
	user = frappe.session.user
	if user != "Administrator":
		sql_query = """
			SELECT b.branch, a.room
			FROM `tabURY User` AS a
			INNER JOIN `tabBranch` AS b ON a.parent = b.name
			WHERE a.user = %s
		"""
		branch_array = frappe.db.sql(sql_query, user, as_dict=True)

		if not branch_array:
			frappe.throw(
				"No branch or room information found for the user. Please contact your administrator."
			)

		room_details = [
			{"name": row.get("room"), "branch": row.get("branch")}
			for row in branch_array
		]

		return room_details


@frappe.whitelist()
def getModeOfPayment():
	posDetails = getPosProfile(frappe.form_dict.get("pos_profile"))
	posProfile = posDetails["pos_profile"]
	posProfiles = frappe.get_doc("POS Profile", posProfile)
	mode_of_payments = posProfiles.payments
	modeOfPayments = []
	for mop in mode_of_payments:
		modeOfPayments.append(
			{"mode_of_payment": mop.mode_of_payment, "opening_amount": float(0)}
		)
	return modeOfPayments


@frappe.whitelist()
def getInvoiceForCashier(status, cashier, limit, limit_start):
	invoice_type = frappe.get_single_value("POS Settings", "invoice_type")
	table_name = f"`tab{invoice_type}`"
	branch = getBranch()
	updatedlist = []
	limit = int(limit) + 1
	limit_start = int(limit_start)
	if status == "Draft":
		invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
				pi.cashier, u.full_name as cashier_name, pi.waiter, pi.net_total, pi.posting_time,
				pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
				pi.posting_date, pi.rounded_total, pi.order_type
			FROM {table_name} pi
			LEFT JOIN `tabUser` u ON pi.cashier = u.email
			WHERE pi.branch = %s AND pi.status = %s AND pi.cashier = %s
			AND (pi.invoice_printed = 1 OR (pi.invoice_printed = 0 AND COALESCE(pi.restaurant_table, '') = ''))
			ORDER BY pi.modified desc
			LIMIT %s OFFSET %s
			""",
			(branch, status, cashier, limit, limit_start),
			as_dict=True,
		)
		updatedlist.extend(invoices)
	elif status == "Unbilled":
		docstatus = "Draft"
		invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
				pi.cashier, u.full_name as cashier_name, pi.waiter, pi.net_total, pi.posting_time,
				pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
				pi.posting_date, pi.rounded_total, pi.order_type
			FROM {table_name} pi
			LEFT JOIN `tabUser` u ON pi.cashier = u.email
			WHERE pi.branch = %s AND pi.status = %s AND pi.cashier = %s
			AND (pi.invoice_printed = 0 AND pi.restaurant_table IS NOT NULL)
			ORDER BY pi.modified desc
			LIMIT %s OFFSET %s
			""",
			(branch, docstatus, cashier, limit, limit_start),
			as_dict=True,
		)
		updatedlist.extend(invoices)
	elif status == "Recently Paid":
		docstatus = "Paid"
		invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
				pi.cashier, u.full_name as cashier_name, pi.waiter, pi.net_total, pi.posting_time,
				pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
				pi.posting_date, pi.rounded_total, pi.order_type, pi.additional_discount_percentage, pi.discount_amount
			FROM {table_name} pi
			LEFT JOIN `tabUser` u ON pi.cashier = u.email
			WHERE pi.branch = %s AND pi.status = %s AND pi.cashier = %s
			ORDER BY pi.modified desc
			LIMIT %s OFFSET %s
			""",
			(branch, docstatus, cashier, limit, limit_start),
			as_dict=True,
		)
		updatedlist.extend(invoices)
	else:
		invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
				pi.cashier, u.full_name as cashier_name, pi.waiter, pi.net_total, pi.posting_time,
				pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
				pi.posting_date, pi.rounded_total, pi.order_type, pi.additional_discount_percentage, pi.discount_amount
			FROM {table_name} pi
			LEFT JOIN `tabUser` u ON pi.cashier = u.email
			WHERE pi.branch = %s AND pi.status = %s AND pi.cashier = %s
			ORDER BY pi.modified desc
			LIMIT %s OFFSET %s
			""",
			(branch, status, cashier, limit, limit_start),
			as_dict=True,
		)

		updatedlist.extend(invoices)
	if len(updatedlist) == limit and status != "Recently Paid":
		next = True
		updatedlist.pop()
	else:
		next = False
	return {"data": updatedlist, "next": next}


@frappe.whitelist()
def getPosInvoice(status, limit, limit_start):
	invoice_type = frappe.get_single_value("POS Settings", "invoice_type")
	table_name = f"`tab{invoice_type}`"

	branch = getBranch()
	updatedlist = []
	limit = int(limit) + 1
	limit_start = int(limit_start)
	if status == "Draft":
		invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name, '{invoice_type}' as doctype, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
				pi.cashier, u.full_name as cashier_name, pi.waiter, pi.net_total, pi.posting_time,
				pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
				pi.posting_date, pi.rounded_total, pi.order_type
			FROM {table_name} pi
			LEFT JOIN `tabUser` u ON pi.cashier = u.email
			WHERE pi.branch = %s AND pi.status = %s
			AND (pi.invoice_printed = 1 OR (pi.invoice_printed = 0 AND COALESCE(pi.restaurant_table, '') = ''))
			ORDER BY pi.modified desc
			LIMIT %s OFFSET %s
			""",
			(branch, status, limit, limit_start),
			as_dict=True,
		)
		updatedlist.extend(invoices)
	elif status == "Unbilled":
		docstatus = "Draft"
		invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name, '{invoice_type}' as doctype, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
				pi.cashier, u.full_name as cashier_name, pi.waiter, pi.net_total, pi.posting_time,
				pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
				pi.posting_date, pi.rounded_total, pi.order_type
			FROM {table_name} pi
			LEFT JOIN `tabUser` u ON pi.cashier = u.email
			WHERE pi.branch = %s AND pi.status = %s
			AND (pi.invoice_printed = 0 AND pi.restaurant_table IS NOT NULL)
			ORDER BY pi.modified desc
			LIMIT %s OFFSET %s
			""",
			(branch, docstatus, limit, limit_start),
			as_dict=True,
		)
		updatedlist.extend(invoices)
	elif status == "Recently Paid":
		docstatus = "Paid"
		invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name, '{invoice_type}' as doctype, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
				pi.cashier, u.full_name as cashier_name, pi.waiter, pi.net_total, pi.posting_time,
				pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
				pi.posting_date, pi.rounded_total, pi.order_type, pi.additional_discount_percentage, pi.discount_amount
			FROM {table_name} pi
			LEFT JOIN `tabUser` u ON pi.cashier = u.email
			WHERE pi.branch = %s AND pi.status = %s
			ORDER BY pi.modified desc
			LIMIT %s OFFSET %s
			""",
			(branch, docstatus, limit, limit_start),
			as_dict=True,
		)
		updatedlist.extend(invoices)
	else:
		invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name, '{invoice_type}' as doctype, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
				pi.cashier, u.full_name as cashier_name, pi.waiter, pi.net_total, pi.posting_time,
				pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
				pi.posting_date, pi.rounded_total, pi.order_type, pi.additional_discount_percentage, pi.discount_amount
			FROM {table_name} pi
			LEFT JOIN `tabUser` u ON pi.cashier = u.email
			WHERE pi.branch = %s AND pi.status = %s
			ORDER BY pi.modified desc
			LIMIT %s OFFSET %s
			""",
			(branch, status, limit, limit_start),
			as_dict=True,
		)

		updatedlist.extend(invoices)
	if len(updatedlist) == limit and status != "Recently Paid":
		next = True
		updatedlist.pop()
	else:
		next = False
	return {"data": updatedlist, "next": next}


@frappe.whitelist()
def searchPosInvoice(query, status):
	invoice_type = frappe.get_single_value("POS Settings", "invoice_type")
	table_name = f"`tab{invoice_type}`"
	if not query:
		return {"data": [], "next": False}
	query = query.lower()

	# Build the WHERE clause based on status
	status_condition = ""
	if status == "Recently Paid":
		status_condition = "pi.status = 'Paid'"
	elif status == "Unbilled":
		status_condition = """pi.status = 'Draft'
		AND pi.restaurant_table IS NOT NULL
		AND pi.restaurant_table != ''
		AND pi.invoice_printed = 0"""
	else:
		status_condition = f"pi.status = '{status}'"

	# Use SQL query to get orders with cashier full name
	pos_invoices = frappe.db.sql(
		f"""
		SELECT
			pi.name, '{invoice_type}' as doctype, pi.customer, pi.grand_total, pi.posting_date, pi.posting_time,
			pi.order_type, pi.restaurant_table, pi.status, pi.rounded_total,
			pi.net_total, pi.mobile_number, pi.cashier, u.full_name as cashier_name
		FROM {table_name} pi
		LEFT JOIN `tabUser` u ON pi.cashier = u.email
		WHERE ({status_condition})
		AND (
			LOWER(pi.name) LIKE %s
			OR LOWER(pi.customer) LIKE %s
			OR LOWER(pi.mobile_number) LIKE %s
		)
		ORDER BY pi.modified desc
		LIMIT 10
		""",
		(f"%{query}%", f"%{query}%", f"%{query}%"),
		as_dict=True,
	)

	return {"data": pos_invoices, "next": len(pos_invoices) == 10}


@frappe.whitelist()
def get_select_field_options():
	invoice_type = frappe.get_single_value("POS Settings", "invoice_type")

	options = frappe.get_meta(invoice_type).get_field("order_type").options
	if options:
		return [{"name": option} for option in options.split("\n")]
	else:
		return []


@frappe.whitelist()
def fav_items(customer):
	invoice_type = frappe.get_single_value("POS Settings", "invoice_type")

	pos_invoices = frappe.get_all(
		invoice_type, filters={"customer": customer}, fields=["name"]
	)
	item_qty = {}

	for invoice in pos_invoices:
		pos_invoice = frappe.get_doc(invoice_type, invoice.name)
		for item in pos_invoice.items:
			item_name = item.item_name
			qty = item.qty
			if item_name not in item_qty:
				item_qty[item_name] = 0
			item_qty[item_name] += qty

	favorite_items = [
		{"item_name": item_name, "qty": qty} for item_name, qty in item_qty.items()
	]
	return favorite_items


@frappe.whitelist()
def getCashier(room):
	branch = getBranch()
	cashier = None
	pos_opening_list = frappe.db.sql(
		"""
		SELECT DISTINCT `tabPOS Opening Entry`.name
		FROM `tabPOS Opening Entry`
		INNER JOIN `tabMultiple Rooms`
		ON `tabMultiple Rooms`.parent = `tabPOS Opening Entry`.name
		WHERE `tabPOS Opening Entry`.branch = %s
		AND `tabPOS Opening Entry`.status = 'Open'
		AND `tabPOS Opening Entry`.docstatus = 1
		AND `tabMultiple Rooms`.room = %s
	""",
		(branch, room),
		as_dict=True,
	)
	if pos_opening_list:
		cashier = frappe.db.get_value(
			"POS Opening Entry",
			{"name": pos_opening_list[0].name},
			"user",
		)
	return cashier


@frappe.whitelist()
def getPosProfiles():
	"""List enabled POS Profiles explicitly assigned to the current user."""
	user = frappe.session.user
	profiles = frappe.get_all(
		"POS Profile User", filters={"user": user, "parenttype": "POS Profile"}, pluck="parent"
	)
	return [
		name for name in profiles
		if not frappe.db.get_value("POS Profile", name, "disabled")
		and frappe.has_permission("POS Profile", "read", doc=name)
	]


@frappe.whitelist()
def getPosProfile(pos_profile=None):
	user_branch = getBranch()
	waiter = frappe.session.user
	bill_present = False
	qz_host = None
	printer = None
	cashier = None
	owner = None
	eligible_profiles = getPosProfiles()
	posProfile = pos_profile or next((p for p in eligible_profiles if frappe.db.get_value("POS Profile", p, "branch") == user_branch), None)
	if posProfile not in eligible_profiles:
		frappe.throw(_("You are not authorized to use POS Profile {0}.").format(posProfile or ""), frappe.PermissionError)
	if not posProfile:
		frappe.throw(
			_("No POS Profile is configured for Branch {0}.").format(user_branch)
		)
	pos_profiles = frappe.get_doc("POS Profile", posProfile)
	branchName = pos_profiles.branch
	global_defaults = frappe.get_single("Global Defaults")
	disable_rounded_total = global_defaults.disable_rounded_total

	if pos_profiles.branch == branchName:
		pos_profile_name = pos_profiles.name
		warehouse = pos_profiles.warehouse
		branch = pos_profiles.branch
		company = pos_profiles.company
		tableAttention = pos_profiles.table_attention_time
		get_cashier = frappe.get_doc("POS Profile", pos_profile_name)
		print_format = pos_profiles.print_format
		paid_limit = pos_profiles.paid_limit
		enable_discount = pos_profiles.custom_enable_discount
		multiple_cashier = pos_profiles.custom_enable_multiple_cashier
		edit_order_type = pos_profiles.custom_edit_order_type
		enable_kot_reprint = pos_profiles.custom_enable_kot_reprint

		# Initialize cashier and owner variables
		cashier = None
		owner = None

		if multiple_cashier:
			details = getBranchRoom()
			room = details[0].get("name")
			branch = details[0].get("branch")

			pos_opening_list = frappe.db.sql(
				"""
				SELECT DISTINCT `tabPOS Opening Entry`.name
				FROM `tabPOS Opening Entry`
				INNER JOIN `tabMultiple Rooms`
				ON `tabMultiple Rooms`.parent = `tabPOS Opening Entry`.name
				WHERE `tabPOS Opening Entry`.branch = %s
				AND `tabPOS Opening Entry`.status = 'Open'
				AND `tabPOS Opening Entry`.docstatus = 1
				AND `tabMultiple Rooms`.room = %s
			""",
				(branch, room),
				as_dict=True,
			)
			if pos_opening_list:
				pos_opened_cashier = frappe.db.get_value(
					"POS Opening Entry",
					{"name": pos_opening_list[0].name},
					"user",
				)
			else:
				pos_opened_cashier = None
			if not get_cashier.applicable_for_users:
				frappe.throw(
					_(
						"POS Profile {0} has no users assigned. Please add users to 'Applicable For Users' in the POS Profile."
					).format(pos_profile_name)
				)

			for user_details in get_cashier.applicable_for_users:
				if user_details.custom_main_cashier:
					owner = user_details.user

				if owner and frappe.session.user == owner:
					cashier = owner
				else:
					cashier = pos_opened_cashier

			if owner is None:
				frappe.throw(
					_(
						"POS Profile {0} has multiple_cashier enabled but no main cashier configured. Please set 'Custom Main Cashier' for at least one user."
					).format(pos_profile_name)
				)

		else:
			if not get_cashier.applicable_for_users:
				frappe.throw(
					_(
						"POS Profile {0} has no users assigned. Please add users to 'Applicable For Users' in the POS Profile."
					).format(pos_profile_name)
				)

			cashier = get_cashier.applicable_for_users[0].user
			owner = get_cashier.applicable_for_users[0].user

		qz_print = pos_profiles.qz_print
		print_type = None

		for pos_profile in pos_profiles.printer_settings:
			if pos_profile.bill == 1:
				printer = pos_profile.printer
				bill_present = True
				break

		if qz_print == 1:
			print_type = "qz"
			qz_host = pos_profiles.qz_host

		elif bill_present:
			print_type = "network"

		else:
			print_type = "socket"

	invoice_details = {
		"pos_profile": pos_profile_name,
		"branch": branch,
		"company": company,
		"waiter": waiter,
		"warehouse": warehouse,
		"cashier": cashier,
		"print_format": print_format,
		"qz_print": qz_print,
		"qz_host": qz_host,
		"printer": printer,
		"print_type": print_type,
		"tableAttention": tableAttention,
		"paid_limit": paid_limit,
		"disable_rounded_total": disable_rounded_total,
		"enable_discount": enable_discount,
		"multiple_cashier": multiple_cashier,
		"owner": owner,
		"edit_order_type": edit_order_type,
		"enable_kot_reprint": enable_kot_reprint,
	}

	return invoice_details


@frappe.whitelist()
def getPosInvoiceItems(invoice):
	itemDetails = []
	taxDetails = []

	invoice_type = frappe.get_single_value("POS Settings", "invoice_type")

	orderdItems = frappe.get_doc(invoice_type, invoice)
	posItems = orderdItems.items
	for items in posItems:
		item_name = items.item_name
		qty = items.qty
		amount = items.rate
		itemDetails.append(
			{
				"item_name": item_name,
				"qty": qty,
				"amount": amount,
			}
		)
	taxDetail = orderdItems.taxes
	for tax in taxDetail:
		description = tax.description
		rate = tax.tax_amount
		taxDetails.append(
			{
				"description": description,
				"rate": rate,
			}
		)
	return itemDetails, taxDetails


@frappe.whitelist()
def posOpening(pos_profile=None):
	if pos_profile and pos_profile not in getPosProfiles():
		frappe.throw(_("You are not authorized to use POS Profile {0}.").format(pos_profile), frappe.PermissionError)
	pos_opening_list = frappe.get_all(
		"POS Opening Entry",
		fields=["name", "docstatus", "status", "posting_date"],
		filters={
			"status": "Open",
			"docstatus": 1,
			"user": frappe.session.user,
			**({"pos_profile": pos_profile} if pos_profile else {}),
		},
	)
	if not pos_opening_list:
		return {"status": "not_opened", "opening_entry": None}

	return {"status": "open", "opening_entry": pos_opening_list[0].name}


@frappe.whitelist()
def getAggregator():
	branchName = getBranch()
	aggregatorList = frappe.get_all(
		"Aggregator Settings",
		fields=["customer"],
		filters={"parent": branchName, "parenttype": "Branch"},
	)
	return aggregatorList


@frappe.whitelist()
def getAggregatorItem(aggregator):
	branchName = getBranch()
	aggregatorItem = []
	aggregatorItemList = []
	priceList = frappe.db.get_value(
		"Aggregator Settings",
		{"customer": aggregator, "parent": branchName, "parenttype": "Branch"},
		"price_list",
	)
	aggregatorItem = frappe.get_all(
		"Item Price",
		fields=["item_code", "item_name", "price_list_rate"],
		filters={"selling": 1, "price_list": priceList},
	)
	aggregatorItemList = [
		{
			"item": item.item_code,
			"item_name": item.item_name,
			"rate": item.price_list_rate,
			"item_image": frappe.db.get_value("Item", item.item, "image"),
		}
		for item in aggregatorItem
		if not frappe.db.get_value("Item", item.item_code, "disabled")
	]
	return aggregatorItemList


@frappe.whitelist()
def getAggregatorMOP(aggregator):
	branchName = getBranch()

	modeOfPayment = frappe.db.get_value(
		"Aggregator Settings",
		{"customer": aggregator, "parent": branchName, "parenttype": "Branch"},
		"mode_of_payments",
	)
	modeOfPaymentsList = []
	modeOfPaymentsList.append(
		{"mode_of_payment": modeOfPayment, "opening_amount": float(0)}
	)
	return modeOfPaymentsList


@frappe.whitelist()
def validate_pos_close(pos_profile):
	enable_unclosed_pos_check = frappe.db.get_value(
		"POS Profile", pos_profile, "custom_daily_pos_close"
	)

	if not enable_unclosed_pos_check:
		return {"status": "Success"}

	current_datetime = frappe.utils.now_datetime()
	day_boundary_hour = 5

	if current_datetime.hour < day_boundary_hour:
		business_day_start = current_datetime.replace(
			hour=day_boundary_hour, minute=0, second=0, microsecond=0
		) - timedelta(days=1)
	else:
		business_day_start = current_datetime.replace(
			hour=day_boundary_hour, minute=0, second=0, microsecond=0
		)

	unclosed_entry = frappe.db.get_value(
		"POS Opening Entry",
		{
			"posting_date": ["<", business_day_start.date()],
			"status": "Open",
			"pos_profile": pos_profile,
			"docstatus": 1,
			"user": frappe.session.user,
		},
		["name", "posting_date"],
		as_dict=True,
	)

	if unclosed_entry:
		return {
			"status": "Failed",
			"message": _(
				"You have an unclosed POS session ({0}) from {1}. Please close it before opening a new one."
			).format(unclosed_entry.name, unclosed_entry.posting_date),
		}

	return {"status": "Success"}


@frappe.whitelist()
def getAllOrders(limit, limit_start):
	"""Fetch all orders that are either Draft or Draft with Dine In order type"""
	branch = getBranch()
	updatedlist = []
	limit = int(limit) + 1
	limit_start = int(limit_start)

	invoice_type = frappe.get_single_value("POS Settings", "invoice_type")
	table_name = f"`tab{invoice_type}`"

	invoices = frappe.db.sql(
		f"""
		SELECT
			pi.name, '{invoice_type}' as doctype, pi.invoice_printed, pi.grand_total, pi.restaurant_table,
			pi.cashier, pi.waiter, u.full_name as waiter_name, pi.net_total, pi.posting_time,
			pi.total_taxes_and_charges, pi.customer, pi.status, pi.mobile_number,
			pi.posting_date, pi.rounded_total, pi.order_type
		FROM {table_name} pi
		LEFT JOIN `tabUser` u ON pi.waiter = u.email
		WHERE pi.branch = %s AND pi.status = 'Draft'
		AND (
			pi.invoice_printed = 1
			OR (pi.invoice_printed = 0 AND COALESCE(pi.restaurant_table, '') = '')
			OR (pi.invoice_printed = 0 AND pi.order_type = 'Dine In')
		)
		ORDER BY pi.modified desc
		LIMIT %s OFFSET %s
		""",
		(branch, limit, limit_start),
		as_dict=True,
	)
	updatedlist.extend(invoices)

	if len(updatedlist) == limit:
		next = True
		updatedlist.pop()
	else:
		next = False

	return {"data": updatedlist, "next": next}


@frappe.whitelist()
def create_opening_voucher(company: str, pos_profile: str, balance_details: list):
	try:
		if pos_profile not in getPosProfiles():
			frappe.throw(_("You are not authorized to open POS Profile {0}.").format(pos_profile), frappe.PermissionError)
		if frappe.db.get_value("POS Profile", pos_profile, "company") != company:
			frappe.throw(_("Company does not match the selected POS Profile."))
		new_pos_opening = frappe.get_doc(
			{
				"doctype": "POS Opening Entry",
				"period_start_date": frappe.utils.get_datetime(),
				"posting_date": frappe.utils.getdate(),
				"user": frappe.session.user,
				"pos_profile": pos_profile,
				"company": company,
			}
		)
		new_pos_opening.set("balance_details", balance_details)
		new_pos_opening.submit()

		return {"status": "success", "opening_entry": new_pos_opening.name}
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "POS Opening Creation Failed")
		return {"status": "error", "message": str(e)}


@frappe.whitelist()
def get_closing_preview(pos_opening_entry: str):
	"""Return a preview summary for the dialog (doesn't save anything)."""
	opening_entry = frappe.get_doc("POS Opening Entry", pos_opening_entry)
	if opening_entry.user != frappe.session.user:
		frappe.throw(_("You can only close your own POS session."), frappe.PermissionError)

	existing_closing = check_existing_closing_entry(pos_opening_entry)
	if existing_closing:
		return existing_closing

	closing_entry = make_closing_entry_from_opening(opening_entry)

	# waiter summary
	data = get_invoices(
		get_datetime(closing_entry.period_start_date),
		get_datetime(closing_entry.period_end_date),
		closing_entry.pos_profile,
		closing_entry.user,
	)
	waiter_map = {}

	for inv in data.get("invoices"):
		waiter = inv.get("owner") or "Unassigned"
		if waiter not in waiter_map:
			waiter_map[waiter] = {"waiter": waiter, "total": 0.0, "invoices": 0}
		waiter_map[waiter]["invoices"] += 1
		waiter_map[waiter]["total"] += flt(inv.get("grand_total") or 0.0)

	waiter_summary = list(waiter_map.values())
	# Convert child tables on the closing_entry into serializable dicts
	payment_reconciliation = [p.as_dict() for p in closing_entry.payment_reconciliation]
	taxes = [t.as_dict() for t in closing_entry.taxes]
	pos_invoices = [p.as_dict() for p in closing_entry.pos_invoices]
	sales_invoices = [p.as_dict() for p in closing_entry.sales_invoices]

	print(pos_invoices + sales_invoices)

	return {
		"grand_total": closing_entry.grand_total,
		"net_total": closing_entry.net_total,
		"total_quantity": closing_entry.total_quantity,
		"taxes": taxes,
		"payments": payment_reconciliation,
		"pos_transactions": pos_invoices + sales_invoices,
		"waiter_summary": waiter_summary,
	}


def check_existing_closing_entry(pos_opening_entry: str):
	"""Check if there's a recent failed closing entry."""
	# Look for draft closing entries for this opening entry
	existing = frappe.get_all(
		"POS Closing Entry",
		filters={
			"pos_opening_entry": pos_opening_entry,
			"status": ["in", ["Failed", "Draft"]],
		},
		fields=["name", "modified", "creation", "docstatus", "error_message"],
		order_by="modified desc",
		limit=1,
	)

	if not existing:
		return None

	entry = existing[0]
	modified_time = get_datetime(entry.modified)
	current_time = now_datetime()
	time_diff = time_diff_in_seconds(current_time, modified_time)

	# If modified within last 30 minutes, consider it a recent failure
	if time_diff < 1800:
		closing_doc = frappe.get_doc("POS Closing Entry", entry.name)

		error_message = strip_html_tags(entry.error_message)

		return {
			"has_failed_closing": True,
			"failed_closing_entry": entry.name,
			"error_message": error_message,
			"modified": entry.modified,
			"grand_total": closing_doc.grand_total,
			"net_total": closing_doc.net_total,
			"total_quantity": closing_doc.total_quantity,
			"taxes": [t.as_dict() for t in closing_doc.taxes],
			"payments": [p.as_dict() for p in closing_doc.payment_reconciliation],
			"pos_transactions": [p.as_dict() for p in closing_doc.pos_transactions],
		}


@frappe.whitelist()
def retry_pos_closing(closing_entry_name: str):
	"""Retry submitting an existing failed closing entry using ERPNext's built-in retry."""
	try:
		closing_entry = frappe.get_doc("POS Closing Entry", closing_entry_name)

		if closing_entry.status != "Failed":
			return {
				"status": "error",
				"message": "This closing entry is not in failed status",
			}

		closing_entry.retry()

		return {"status": "success", "closing_entry": closing_entry.name}

	except Exception as e:
		error_msg = str(e)
		frappe.log_error("POS Closing Retry Failed", frappe.get_traceback())
		return {"status": "error", "message": error_msg}


@frappe.whitelist()
def submit_pos_closing(pos_opening_entry: str, closing_amounts: list | None = None):
	"""Actually create & submit a POS Closing Entry."""
	try:
		existing_closing = check_existing_closing_entry(pos_opening_entry)
		if existing_closing:
			return existing_closing

		opening_entry = frappe.get_doc("POS Opening Entry", pos_opening_entry)
		if opening_entry.user != frappe.session.user:
			frappe.throw(_("You can only close your own POS session."), frappe.PermissionError)
		closing_entry = make_closing_entry_from_opening(opening_entry)

		# inject actual amounts
		if closing_amounts:
			closing_map = {
				p["mode_of_payment"]: p["closing_amount"] for p in closing_amounts
			}
			for row in closing_entry.payment_reconciliation:
				row.closing_amount = closing_map.get(row.mode_of_payment, 0)
				row.difference = row.closing_amount - row.expected_amount

		closing_entry.insert(ignore_permissions=True)

		frappe.db.commit()

		try:
			closing_entry.submit()
		except Exception:
			frappe.db.commit()
			closing_entry.reload()

			return {
				"status": "failed",
				"has_failed_closing": True,
				"failed_closing_entry": closing_entry.name,
				"error_message": strip_html_tags(closing_entry.error_message)
				or strip_html_tags(frappe.get_traceback()),
			}

		return {"status": "success", "closing_entry": closing_entry.name}
	except Exception as e:
		frappe.log_error("POS Closing Failed", frappe.get_traceback())
		return {"status": "error", "message": str(e)}
