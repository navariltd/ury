import frappe

from frappe.core.doctype.user_permission.test_user_permission import create_user
from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import init_user_and_profile
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestURYPOSOpeningEntry(ERPNextTestSuite):
	def test_different_cashiers_can_open_same_profile(self):
		user, profile = init_user_and_profile()
		other = create_user("ury_second_cashier@example.com", "Accounts Manager", "Sales Manager")
		profile.append("applicable_for_users", {"user": other.name})
		profile.save()

		first = create_opening_entry(profile, user.name, get_obj=True)
		frappe.set_user(other.name)
		second = create_opening_entry(profile, other.name, get_obj=True)

		self.assertNotEqual(first.name, second.name)
		self.assertEqual(first.pos_profile, second.pos_profile)
		self.assertEqual(first.status, "Open")
		self.assertEqual(second.status, "Open")
		self.assertNotEqual(first.user, second.user)
