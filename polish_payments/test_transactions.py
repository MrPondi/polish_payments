from unittest.mock import MagicMock

import frappe
from frappe.tests import IntegrationTestCase

from polish_payments.transactions import savepoint


class TestSavepoint(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("transactions_test")
		self.addCleanup(frappe.db.rollback, save_point="transactions_test")

	def add_note(self, title: str) -> str:
		return frappe.get_doc({"doctype": "Note", "title": title}).insert(ignore_permissions=True).name

	def test_a_failed_block_takes_back_its_writes_and_what_it_queued_for_the_commit(self):
		kept, dropped, compensate = MagicMock(), MagicMock(), MagicMock()
		frappe.db.after_commit.add(kept)
		before = len(frappe.db.after_commit)
		with self.assertRaises(frappe.ValidationError):
			with savepoint("polish_payments_test"):
				name = self.add_note("_Test Polish Payments savepoint")
				frappe.db.after_commit.add(dropped)
				frappe.db.before_commit.add(dropped)
				frappe.db.after_rollback.add(compensate)
				frappe.flags.currently_saving = [*(frappe.flags.currently_saving or []), ("Note", name)]
				raise frappe.ValidationError("failed")
		self.assertFalse(frappe.db.exists("Note", name))
		self.assertNotIn(("Note", name), frappe.flags.currently_saving or [])
		self.assertEqual(len(frappe.db.after_commit), before)
		self.assertIs(frappe.db.after_commit._functions[-1], kept)
		self.assertNotIn(dropped, frappe.db.before_commit._functions)
		# A rollback watcher makes up for what the savepoint couldn't undo: it is run, not dropped
		compensate.assert_called_once()
		self.assertNotIn(compensate, frappe.db.after_rollback._functions)
		frappe.db.after_commit.truncate(before - 1)

	def test_a_block_that_succeeds_keeps_them(self):
		queued = MagicMock()
		before = len(frappe.db.after_commit)
		with savepoint("polish_payments_test"):
			name = self.add_note("_Test Polish Payments savepoint kept")
			frappe.db.after_commit.add(queued)
		self.assertTrue(frappe.db.exists("Note", name))
		self.assertIs(frappe.db.after_commit._functions[-1], queued)
		frappe.db.after_commit.truncate(before)

	def test_jobs_held_by_frappes_deferral_are_dropped_too(self):
		from frappe.utils.background_jobs import defer_enqueue_after_commit

		with defer_enqueue_after_commit() as deferred:
			with self.assertRaises(frappe.ValidationError):
				with savepoint("polish_payments_test"):
					# Where frappe.enqueue(..., enqueue_after_commit=True) puts a job while they are held
					frappe.local.deferred_enqueue_after_commit.add(MagicMock())
					raise frappe.ValidationError("failed")
			self.assertEqual(len(deferred.callbacks), 0)
			deferred.cancel()

	def test_realtime_messages_and_webhooks_of_a_failed_block_are_dropped(self):
		realtime = list(getattr(frappe.local, "_realtime_log", None) or [])
		webhooks = list(getattr(frappe.local, "_webhook_queue", None) or [])
		with self.assertRaises(frappe.ValidationError):
			with savepoint("polish_payments_test"):
				frappe.local._webhook_queue = [*webhooks, frappe._dict(doc=None, webhook=None)]
				frappe.publish_realtime("polish_payments_test", user="Administrator", after_commit=True)
				raise frappe.ValidationError("failed")
		self.assertEqual(list(getattr(frappe.local, "_webhook_queue", None) or []), webhooks)
		self.assertEqual(list(getattr(frappe.local, "_realtime_log", None) or []), realtime)
