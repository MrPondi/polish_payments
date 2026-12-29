"""
What the app does while its site may not call real services: woocommerce_conduit's `integrations_live` switch
(`woocommerce_conduit.integrations`), on only in the site's own site_config.json, so a restored or copied site
never calls one.

It is checked before every call out: Przelewy24's client refuses one while it is off, whoever asks. The scheduled
jobs skip what would call out (`skip_unless_live`), and a person's button says why (`throw_unless_live`). Unlike
conduit's own `skip_while_off` and `check_integrations_live`, these hold in tests too, which set the switch for
themselves (`tests.fixtures.set_integrations_live`).
"""

import logging

import frappe
from frappe import _
from woocommerce_conduit.integrations import SETTING, integrations_live


def skip_unless_live(what: str) -> bool:
	"""
	For a scheduled job: whether to skip what would call out. When skipping, says so once a run (a job, a
	request) in the app's log.
	"""
	if integrations_live():
		return False
	skipped = frappe.flags.setdefault("polish_payments_skipped", set())
	if what not in skipped:
		skipped.add(what)
		log_warning(f"{what}: skipped, as {SETTING} isn't on in the site's config")
	return True


def log_warning(message: str) -> None:
	"""
	A warning in the app's log, whatever the bench's log level (ERROR in production)
	"""
	logger = frappe.logger("polish_payments", allow_site=True)
	if logger.level > logging.WARNING:
		logger.setLevel(logging.WARNING)
	logger.warning(message)


def get_off_message(service: str) -> str:
	return _(
		"{0} isn't called from this site, as {1} isn't on in its site config: a restored or copied site never calls real services. The site that runs the shop has it on (bench --site … set-config {1} 1)."
	).format(service, SETTING)


def throw_unless_live(service: str) -> None:
	"""
	For a person's button: a clear message when the site may not call the service
	"""
	if not integrations_live():
		frappe.throw(get_off_message(service), title=_("Real services are off"))
