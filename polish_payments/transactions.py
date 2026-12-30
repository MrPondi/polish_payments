"""
The transactions of the app's jobs: each order is settled for good, committed or rolled back, before the next,
and a savepoint undoes an attempt whole: its writes, and what it queued to happen once the transaction commits.

Rolling back to a savepoint undoes only the database's writes. What the attempt queued for the commit stays
queued: the jobs enqueued with `enqueue_after_commit` (a Sales Invoice's `on_submit` may queue its sending to
KSeF), the webhooks, the realtime messages, the caches to clear. They would run when the job commits what came
after, about documents that don't exist, or under a number the next document takes. So `savepoint` drops them,
as Frappe's own bulk cancel does (`frappe.desk.form.linked_with.discard_side_effects_since`, which this copies
rather than imports, as it isn't an API), and runs the rollback watchers the attempt queued, which make up for
what a savepoint can't undo.
"""

from contextlib import contextmanager

import frappe


def commit() -> None:
	"""
	Keep what was done so far for good, which also makes the next read see what others committed meanwhile: what
	an order's lock (`booking.order_lock`) does once it is held, and before it is let go
	"""
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def rollback() -> None:
	frappe.db.rollback()


@contextmanager
def savepoint(name: str):
	"""
	A savepoint around the block: when the block raises, the database is rolled back to it, what the block
	queued for the commit is dropped, and the error raised again
	"""
	counts = capture_pending_side_effects()
	frappe.db.savepoint(name)
	try:
		yield
	except BaseException:
		frappe.db.rollback(save_point=name)
		discard_side_effects_since(counts)
		raise


def capture_pending_side_effects() -> dict:
	"""
	How much of each queue that a savepoint can't restore was queued so far
	"""
	deferred = getattr(frappe.local, "deferred_enqueue_after_commit", None)
	return {
		"message_log": list(frappe.local.message_log),
		# The documents being saved: one the attempt left there would skip its `modified` when saved again
		"currently_saving": list(frappe.flags.currently_saving or []),
		"before_commit": len(frappe.db.before_commit),
		"after_commit": len(frappe.db.after_commit),
		"before_rollback": len(frappe.db.before_rollback),
		"after_rollback": len(frappe.db.after_rollback),
		# Jobs held by Frappe's defer_enqueue_after_commit, when a caller holds them
		"deferred_jobs": (deferred, len(deferred)) if deferred is not None else None,
		"realtime_log": len(frappe.local._realtime_log) if hasattr(frappe.local, "_realtime_log") else None,
		"webhook_queue": len(getattr(frappe.local, "_webhook_queue", None) or []),
	}


def discard_side_effects_since(counts: dict) -> None:
	"""
	Drop what was queued for the commit since `counts`, and run the rollback watchers queued since, as they
	make up for what was undone
	"""
	frappe.local.message_log = counts["message_log"]
	frappe.flags.currently_saving = counts["currently_saving"]
	frappe.db.before_commit.truncate(counts["before_commit"])
	frappe.db.after_commit.truncate(counts["after_commit"])
	if counts["deferred_jobs"]:
		deferred, count = counts["deferred_jobs"]
		deferred.truncate(count)

	for callback in [
		*frappe.db.before_rollback.cut(counts["before_rollback"]),
		*frappe.db.after_rollback.cut(counts["after_rollback"]),
	]:
		callback()

	# The realtime log and the webhook queue register their flush once, when they are started: one started
	# since lost its flush above, so it is dropped, to be started again
	if counts["realtime_log"] is None:
		if hasattr(frappe.local, "_realtime_log"):
			del frappe.local._realtime_log
	elif hasattr(frappe.local, "_realtime_log"):
		frappe.local._realtime_log = frappe.local._realtime_log[: counts["realtime_log"]]
	if getattr(frappe.local, "_webhook_queue", None):
		frappe.local._webhook_queue = frappe.local._webhook_queue[: counts["webhook_queue"]]
