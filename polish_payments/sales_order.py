"""
The app's rules for a Sales Order that is cancelled: what waits on it is closed, so nothing asks about it or
counts it any more.
"""

from polish_payments.tasks.check_payments import close_confirmations


def on_cancel(doc, method=None) -> None:
	"""
	Sales Order on_cancel: its Payment Confirmations that still wait, for the processor or a person, are closed
	(Order Cancelled). It runs before Frappe looks for the documents that link to the Sales Order.
	"""
	close_confirmations(doc.name)
