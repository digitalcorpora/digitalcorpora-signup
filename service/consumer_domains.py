# Retrieves the public list of consumer mailbox domains for the request form.
# Both browser validation and the submission handler use the same snapshot.
# Cache verified data for five minutes per process and bound download size.
# A missing or invalid feed makes validation temporarily unavailable.
# Only the fixed feed URL is sent upstream, never an applicant address.
from threading import Lock
from time import monotonic
from urllib.request import urlopen

SOURCE = "https://raw.githubusercontent.com/Validemailchecker/free-email-provider-domains/main/data/domains.txt"
MAX_BYTES = 2_000_000
_lock = Lock()
_domains = frozenset()
_expires = 0.0


class Unavailable(Exception):
    pass


class InstitutionalAddressRequired(Exception):
    pass


def domains():
    global _domains, _expires
    with _lock:
        if monotonic() >= _expires:
            try:
                with urlopen(SOURCE, timeout=4) as response:
                    raw = response.read(MAX_BYTES + 1)
                entries = frozenset(raw.decode("ascii").lower().splitlines())
                if len(raw) > MAX_BYTES or not {"gmail.com", "outlook.com", "yahoo.com"} <= entries:
                    raise ValueError("Invalid provider list")
            except (OSError, ValueError) as exc:
                _domains = frozenset()
                _expires = monotonic() + 10
                raise Unavailable from exc
            _domains = entries
            _expires = monotonic() + 300
        if not _domains:
            raise Unavailable
        return _domains
