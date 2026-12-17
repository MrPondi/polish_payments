"""
The app's rules for a Sales Order that is cancelled: what waits on it is closed, so nothing asks about it or
counts it any more, and its proformas go with it unless it was paid.
"""

from polish_payments.tasks.check_payments import close_confirmations
from polish_payments.tasks.proformas import cancel_unpaid_proformas, refuse_cancel_of_paid_proforma


def before_cancel(doc, method=None) -> None:
	"""
	Sales Order before_cancel: what pays the order is read before ERPNext's own on_cancel may unlink its
	advances, and a paid order whose proforma the customer paid on isn't cancelled with it
	"""
	refuse_cancel_of_paid_proforma(doc)


def on_cancel(doc, method=None) -> None:
	"""
	Sales Order on_cancel: its Payment Confirmations that still wait, for the processor or a person, are closed
	(Order Cancelled), and its proformas, unpaid, are cancelled. It runs before Frappe looks for the documents
	that link to the Sales Order, which a submitted proforma would stop the cancel with.
	"""
	close_confirmations(doc.name)
	cancel_unpaid_proformas(doc)
