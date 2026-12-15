"""
The site's switch for real services, the rule every app of the bench shares: a restored or copied site must
never call one.

- **The site's own config only:** `integrations_live` in its `site_config.json` (`bench --site <site>
  set-config integrations_live 1`), never `common_site_config.json`, which every site of a bench shares. On only
  for 1, true, "1", "true", "yes" or "on" (any case); anything else, or nothing, is off.
- **Checked before every call out:** here every call to Przelewy24 (its client refuses one while it is off,
  whoever asks), and the shop reads the app's jobs would make through conduit (which checks it too).
- **While off,** the scheduled jobs and the hooks skip what would call out, logged once a run at warning level
  (`skipped`), and a person's button says why (`throw_unless_live`).

Tests mock the clients, and set the switch for themselves (`tests.fixtures.set_integrations_live`); the live
tests need it on, as the shared live workflow sets it.
"""

import logging

import frappe
from frappe import _

CONFIG_KEY = "integrations_live"
ON_VALUES = ("1", "true", "yes", "on")


def read_setting():
	"""
	`integrations_live` as the site's own config has it, or None
	"""
	try:
		return frappe.get_file_json(frappe.get_site_path("site_config.json")).get(CONFIG_KEY)
	except (OSError, ValueError):
		return None


def integrations_live() -> bool:
	"""
	Whether this site may call real services
	"""
	value = read_setting()
	if isinstance(value, bool):
		return value
	if isinstance(value, int):
		return value == 1
	if isinstance(value, str):
		return value.strip().lower() in ON_VALUES
	return False


def skip_unless_live(what: str) -> bool:
	"""
	For a scheduled job or a hook: whether to skip what would call out. When skipping, says so once a run (a job,
	a request) in the app's log, whatever the bench's log level.
	"""
	if integrations_live():
		return False
	skipped = frappe.flags.setdefault("polish_payments_skipped", set())
	if what not in skipped:
		skipped.add(what)
		logger = frappe.logger("polish_payments", allow_site=True)
		if logger.level > logging.WARNING:
			logger.setLevel(logging.WARNING)
		logger.warning(f"{what}: skipped, as {CONFIG_KEY} isn't on in the site's config")
	return True


def get_off_message(service: str) -> str:
	return _(
		"{0} isn't called from this site, as {1} isn't on in its site config: a restored or copied site never calls real services. The site that runs the shop has it on (bench --site … set-config {1} 1)."
	).format(service, CONFIG_KEY)


def throw_unless_live(service: str) -> None:
	"""
	For a person's button: a clear message when the site may not call the service
	"""
	if not integrations_live():
		frappe.throw(get_off_message(service), title=_("Real services are off"))
