"""Constants for the LG RESU RMD integration."""

DOMAIN = "lg_resu_rmd"

CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 300  # seconds
MIN_SCAN_INTERVAL = 30
MAX_SCAN_INTERVAL = 3600

DEFAULT_NAME = "LG RESU16H"
# The RMD web UI's accounts are user, installer and admin; installer can read
# every page this integration uses.
DEFAULT_USERNAME = "installer"
MANUFACTURER = "LG Energy Solution"

# One retry after a failed poll, then the entities go unavailable.
RETRY_DELAY = 5  # seconds

# Link to the inverter whose battery-SoC sensor tracks this pack (any brand).
# With auto-detect on and no link set, it is learned from SoC over time.
CONF_LINKED_ENTITY = "linked_soc_entity"
CONF_AUTO_DETECT = "auto_detect"


def linked_entity(entry) -> str | None:
    """The battery-SoC entity this pack is linked to, if any."""
    return entry.options.get(CONF_LINKED_ENTITY) or None


def auto_detect(entry) -> bool:
    return bool(entry.options.get(CONF_AUTO_DETECT, True))
