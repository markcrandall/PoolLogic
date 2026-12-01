class BackendUnavailable(Exception):
    """Raised when the pool link is down (real or simulated)."""


class PanelRejected(Exception):
    """The panel answered, but refused the request (ScreenLogic BAD_PARAMETER
    or INVALID_REQUEST). Distinct from BackendUnavailable on purpose: a refused
    schedule write is not the pool link going down, and reporting it as
    pool_unreachable would send the family to check the wifi."""
