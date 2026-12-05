"""Paid renewal eligibility, calendar dates and a per-account operation lock."""
from contextlib import contextmanager
from datetime import datetime, timezone
import os

from services.finance import FinanceError, invoice_view


def expiry_date(value):
    if not isinstance(value, str) or not value.strip():
        raise FinanceError("This profile has no expiry date. An unlimited profile cannot be extended.", 409)
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise FinanceError("The profile expiry date is invalid. Correct it before renewing.", 409) from exc


def canonical_expiry(value):
    return expiry_date(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def next_expiry(value, years=1):
    previous = expiry_date(value)
    if type(years) is not int or years < 1 or previous.year + years > 9999:
        raise FinanceError("The profile expiry cannot be extended further.", 409)
    try:
        renewed = previous.replace(year=previous.year + years)
    except ValueError:
        # A calendar anniversary on February 29 becomes February 28 only when
        # the target year is not a leap year.
        renewed = previous.replace(year=previous.year + years, day=28)
    return renewed.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def renewal_eligibility(invoice, user_id, owned_devices):
    """One positive Renewal entry is one annual subscription for its vehicle.

    Account expiry is shared: all billed vehicles must have equal coverage.
    Keep every entry ID so repeated vehicles represent auditable years, rather
    than silently discarding paid subscriptions or adding years across a fleet.
    """
    renewals = [entry for entry in invoice["entries"] if entry["category"] == "renewal"]
    if invoice["customer"].get("traccar_user_id") != user_id or not renewals:
        return [], None
    if invoice["status"] != "issued":
        return [], "The Renewal invoice must be finalized and not cancelled."
    view = invoice_view(invoice)
    if view["payment_status"] != "paid" or view["paid_minor"] <= 0:
        return [], "Record full payment for this invoice before extending the profile."
    owned = {device["id"] for device in owned_devices}
    devices, entry_ids = {}, set()
    for entry in renewals:
        device = entry.get("device")
        if entry["total_minor"] <= 0:
            return [], "Every Renewal subscription must have a positive amount."
        if not device or device["id"] not in owned:
            return [], "Every Renewal vehicle must be linked and still belong to this customer."
        if not entry.get("id") or entry["id"] in entry_ids:
            return [], "Renewal entries have missing or repeated audit IDs. Review this invoice."
        entry_ids.add(entry["id"])
        coverage = devices.setdefault(device["id"], {**device, "entry_ids": [], "renewal_years": 0})
        coverage["entry_ids"].append(entry["id"])
        coverage["renewal_years"] += 1
    if len({device["renewal_years"] for device in devices.values()}) != 1:
        return [], ("Renewal vehicles have different numbers of annual subscriptions. "
                    "This profile has one shared expiry; each billed vehicle must have the same number of years. Review the invoice.")
    return list(devices.values()), None


def eligible_devices(invoice, user_id, owned_devices):
    return renewal_eligibility(invoice, user_id, owned_devices)[0]


@contextmanager
def account_lock(directory, user_id):
    # Separate from the ledger lock: unrelated finance operations remain available
    # during remote I/O. Nonblocking OS locks also serialize multiple workers.
    directory = directory / "renewal-locks"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{user_id}.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        try:
            acquire()
        except OSError as exc:
            raise FinanceError("An account update is already running for this profile. Reload shortly.", 409) from exc
        try:
            yield
        finally:
            release()
