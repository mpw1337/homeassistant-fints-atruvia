"""Data update coordinator for fints_atruvia."""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from homeassistant.components.persistent_notification import (
    async_create as pn_async_create,
)
from homeassistant.components.persistent_notification import (
    async_dismiss as pn_async_dismiss,
)
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import (
    CONF_BLZ,
    CONF_CREDENTIAL_ID,
    CONF_EXPOSE_FULL_DATA,
    CONF_PRODUCT_ID,
    CONF_SELECTED_ACCOUNTS,
    CONF_URL,
    DOMAIN,
    EVENT_NEW_TRANSACTION,
    STATS_WINDOW_DAYS,
)
from .api import (
    AuthRejectedError,
    FinTsAtruviaClient,
    InvalidUrlError,
    TanRequiredError,
    describe_exception_chain,
)
from .storage import (
    CredentialStoreError,
    FintsCredentialStore,
    FintsStateStore,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_STORAGE_VERSION = 1
# 1.2: hashes written by 1.1 carry _LEGACY_HASH_PREFIX, see _SeenTransactionsStore.
_STORAGE_MINOR_VERSION = 2
_STORAGE_KEY_FMT = "fints_atruvia_seen_transactions_{entry_id}"
_LEGACY_HASH_PREFIX = "legacy:"

# An IBAN shorter than country code + last four has nothing left to mask.
_IBAN_MIN_MASKABLE_LEN = 8
_IBAN_LAST4_LEN = 4

# Messages for the exceptions raised below. Named constants because ruff's
# TRY003 wants long texts out of the raise site, and the exception types here
# come from Home Assistant, so the text cannot move into the class.
_MSG_NO_CREDENTIAL_ID = "Credential reference missing — please re-authenticate."
_MSG_CREDENTIALS_UNAVAILABLE = (
    "Credentials could not be loaded — please re-authenticate."
)
_MSG_CLIENT_NOT_INITIALISED = "FinTS client not initialised"
_MSG_AUTH_REJECTED = "Bank rejected the stored credentials — please re-authenticate."
_MSG_UPDATE_FAILED = "Error communicating with bank"


def _mask_iban_for_event(iban: str) -> str:
    """Return a masked IBAN suitable for event payloads."""
    clean = iban.replace(" ", "")
    if len(clean) < _IBAN_MIN_MASKABLE_LEN:
        return clean
    masked = "*" * (len(clean) - _IBAN_MIN_MASKABLE_LEN)
    return f"{clean[:4]}{masked}{clean[-4:]}"


def _transaction_hash(txn: dict) -> str:
    """Build a stable identifier for a transaction.

    FinTS / MT940 does not give us a unique transaction id, so we hash the
    fields that together are practically unique within the polled window:
    date, signed amount, purpose text, counterparty name.
    """
    payload = "|".join(
        str(txn.get(field, "")) for field in ("date", "amount", "purpose", "creditor")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _legacy_transaction_hashes(txn: dict) -> set[str]:
    """Return the hashes releases up to 0.6.3 may have stored for *txn*.

    They lost the purpose of every structured ``:86:`` field and hashed an
    empty string in its place. With mt-940 5.x the counterparty's account was
    also prepended to its name; with 4.x it was not. Unstructured bookings
    were hashed as they are today.
    """
    without_purpose = {**txn, "purpose": ""}
    legacy_creditor = txn.get("legacy_creditor", txn.get("creditor", ""))
    return {
        _transaction_hash(txn),
        _transaction_hash(without_purpose),
        _transaction_hash({**without_purpose, "creditor": legacy_creditor}),
    }


def _is_seen(txn: dict, txn_hash: str, seen: set[str]) -> bool:
    """Tell whether *txn* is in an IBAN's seen-set, migrated hashes included."""
    return txn_hash in seen or any(
        f"{_LEGACY_HASH_PREFIX}{legacy}" in seen
        for legacy in _legacy_transaction_hashes(txn)
    )


class _SeenTransactionsStore(Store):
    """Seen-hash store that marks hashes from releases without a purpose.

    The new hashes cannot be computed here, that takes the bookings. The
    prefix lets the next poll of each IBAN match them leniently once; that
    poll then replaces the IBAN's set with current, unprefixed hashes.
    """

    async def _async_migrate_func(
        self,
        old_major_version: int,  # noqa: ARG002 - only 1.1 precedes 1.2
        old_minor_version: int,  # noqa: ARG002 - see above
        old_data: dict[str, list[str]],
    ) -> dict[str, list[str]]:
        return {
            iban: [f"{_LEGACY_HASH_PREFIX}{txn_hash}" for txn_hash in hashes]
            for iban, hashes in old_data.items()
        }


def _compute_stats(transactions: list[dict]) -> dict:
    """Aggregate income / expense / count over a transaction list."""
    income = Decimal(0)
    expense = Decimal(0)
    for txn in transactions:
        amount = txn.get("amount")
        if amount is None:
            continue
        try:
            value = Decimal(amount)
        except InvalidOperation, TypeError, ValueError:
            # Deliberately not logged: the value in scope is a bank
            # transaction amount, which is exactly the kind of data this
            # integration exists to keep out of the log.
            continue
        if value > 0:
            income += value
        elif value < 0:
            expense += -value
    return {
        "income_30d": income,
        "expense_30d": expense,
        "count_30d": len(transactions),
    }


class FintsBankingCoordinator(DataUpdateCoordinator[dict]):
    """Polls the bank every 6 hours and handles the 90-day re-auth lifecycle."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            logger=_LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(hours=6),
        )
        data = config_entry.data
        credential_id = data.get(CONF_CREDENTIAL_ID)
        if not credential_id:
            # Cannot recover automatically: the migration must have failed
            # or the entry was created by an older code path. Raising here
            # surfaces to async_setup_entry and triggers a reauth prompt.
            raise ConfigEntryAuthFailed(_MSG_NO_CREDENTIAL_ID)
        self._credential_id: str = credential_id
        self._credential_store = FintsCredentialStore(hass, credential_id)
        self._state_store = FintsStateStore(hass, credential_id)
        self._client: FinTsAtruviaClient | None = None
        self._selected_accounts: list[str] = data.get(CONF_SELECTED_ACCOUNTS, [])
        self._tan_response = None
        self.is_2fa_pending: bool = False
        # Persisted set of transaction hashes per IBAN, prevents event flood
        # across restarts. ``_seen_initialised`` distinguishes a fresh install
        # (first update should seed the set without firing events) from a
        # later run.
        self._seen_hashes: dict[str, set[str]] = {}
        self._seen_initialised: bool = False
        self._store: Store = _SeenTransactionsStore(
            hass,
            _STORAGE_VERSION,
            _STORAGE_KEY_FMT.format(entry_id=config_entry.entry_id),
            private=True,
            minor_version=_STORAGE_MINOR_VERSION,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_init(self) -> None:
        """Decrypt credentials and build the FinTS client.

        Raises ConfigEntryAuthFailed on credential errors so HA opens a
        reauth flow instead of looping update failures.
        """
        data = self.config_entry.data
        try:
            creds = await self._credential_store.load()
        except CredentialStoreError as exc:
            raise ConfigEntryAuthFailed(_MSG_CREDENTIALS_UNAVAILABLE) from exc

        # PIN is held in this coordinator instance for the lifetime of the
        # config entry. python-fints captures it internally when the dialog
        # opens, so there is no way to drop it earlier without rebuilding
        # the client on every poll — which for a bank without SCA exemption
        # means a SecureGo+ prompt per poll.
        # The pin_provider indirection keeps the PIN out of FinTsAtruviaClient
        # construction args (which show up in tracebacks) and lets us wipe
        # ``_pin`` on unload.
        self._pin: str | None = creds["pin"]

        fints_state = await self._state_store.load()

        try:
            self._client = FinTsAtruviaClient(
                blz=data[CONF_BLZ],
                login=creds["username"],
                pin_provider=lambda: self._pin or "",
                url=data[CONF_URL],
                product_id=data.get(CONF_PRODUCT_ID) or None,
                fints_state=fints_state,
            )
        except InvalidUrlError as exc:
            msg = f"Bank URL is invalid: {exc}"
            raise ConfigEntryAuthFailed(msg) from exc

    async def async_shutdown(self) -> None:
        """
        Cancel scheduled refreshes, then wipe the in-memory PIN.

        Called from async_unload_entry.
        """
        await super().async_shutdown()
        self._pin = None
        if self._client is not None:
            # close() sends HKEND for a standing dialog left open by a
            # pending challenge — blocking network I/O, never on the loop.
            await self.hass.async_add_executor_job(self._client.close)
            self._client = None

    # ------------------------------------------------------------------
    # Seen-transactions persistence
    # ------------------------------------------------------------------

    async def async_load_seen(self) -> None:
        """Load the persisted set of seen transaction hashes once at setup."""
        stored = await self._store.async_load()
        if stored is None:
            self._seen_initialised = False
            self._seen_hashes = {}
        else:
            self._seen_initialised = True
            self._seen_hashes = {iban: set(hashes) for iban, hashes in stored.items()}

    async def _async_save_seen(self) -> None:
        """Persist the current seen-hashes snapshot to .storage."""
        await self._store.async_save(
            {iban: sorted(hashes) for iban, hashes in self._seen_hashes.items()}
        )

    def _detect_new_transactions(
        self, iban: str, transactions: list[dict]
    ) -> tuple[list[dict], set[str]]:
        """Compare current transactions against last seen and return event payloads.

        Also returns the current snapshot of hashes for *iban* so callers can
        commit it to ``self._seen_hashes`` once the whole update has
        succeeded — hashes that fall out of the 30-day window are pruned at
        that point. This method itself does not mutate ``self._seen_hashes``,
        so a later account failing mid-update cannot cause events detected
        here to be silently dropped on the next poll.
        """
        current_by_hash: dict[str, dict] = {
            _transaction_hash(t): t for t in transactions
        }
        if self._seen_initialised and iban in self._seen_hashes:
            seen = self._seen_hashes[iban]
            events = [
                self._build_event_payload(iban, txn, txn_hash)
                for txn_hash, txn in current_by_hash.items()
                if not _is_seen(txn, txn_hash, seen)
            ]
        else:
            # First ever run, or an IBAN polled for the first time (account
            # added through the reauth flow): seed without firing any events,
            # otherwise the whole 30-day history would replay as a flood of
            # ``fints_atruvia_new_transaction`` events.
            events = []

        return events, set(current_by_hash.keys())

    @property
    def expose_full_data(self) -> bool:
        """Whether bank-controlled transaction texts are exposed.

        Covers ``purpose`` and the counterparty name. Default off — automations
        only see masked IBAN + amount + date + hash. Toggled via the per-entry
        Options-Flow.
        """
        return bool(self.config_entry.options.get(CONF_EXPOSE_FULL_DATA, False))

    def _build_event_payload(self, iban: str, txn: dict, txn_hash: str) -> dict:
        amount = txn.get("amount")
        # IBAN is masked in the event payload — automations can still
        # distinguish accounts via integration_id + iban_last4, and the
        # full IBAN never leaves the integration in plaintext.
        clean = iban.replace(" ", "")
        payload: dict = {
            "integration_id": self.config_entry.entry_id,
            "iban_masked": _mask_iban_for_event(iban),
            "iban_last4": clean[-4:] if len(clean) >= _IBAN_LAST4_LEN else clean,
            "date": txn.get("date"),
            "amount": float(amount) if amount is not None else None,
            "currency": txn.get("currency"),
            "transaction_hash": txn_hash,
        }
        if self.expose_full_data:
            payload["purpose"] = txn.get("purpose")
            payload["applicant_name"] = txn.get("creditor")
        return payload

    @staticmethod
    def _open_dialog(client: FinTsAtruviaClient) -> None:
        """Open the poll's standing dialog (blocking; run in the executor).

        Raises ``TanRequiredError`` when the bank demands SCA at dialog
        initialisation, so the challenge takes the same path as one raised
        by a job: notification, ``is_2fa_pending``, re-auth button. The
        dialog stays open for ``complete_tan``.
        """
        challenge = client.open_dialog()
        if challenge is not None:
            raise TanRequiredError(challenge)

    def _pending_challenge_result(self, challenge: object) -> dict:
        """Record an unanswered SCA challenge and return what the poll reports.

        Used both by the ``TanRequiredError`` handler and by the short circuit
        that keeps a later poll away from the bank while the same challenge is
        pending *and* its dialog is still held. Creating the notification is
        idempotent — Home Assistant replaces one with the same id.
        """
        self._tan_response = challenge
        self.is_2fa_pending = True
        pn_async_create(
            self.hass,
            title="FinTS Atruvia",
            message=(
                "Sparda-Bank fordert Re-Authentifizierung. "
                "Bitte den Re-Auth-Button in der Integration drücken."
            ),
            notification_id="fints_atruvia_reauth",
        )
        if self.data is None:
            # First poll (fresh setup or restart) and the bank wants SCA
            # first: expose the entities anyway so the re-auth button is
            # there to press. Sensors report unknown with 2fa_pending
            # until the confirmation went through. Raising
            # ConfigEntryAuthFailed here would loop: the reauth flow's
            # own TAN reloads the entry, whose first poll asks again.
            return {}
        # Intentionally return last known complete data rather than a
        # partial result. Fresh data for already-processed IBANs is
        # discarded to avoid partial state.
        return self.data

    async def _async_update_data(self) -> dict:  # noqa: PLR0915 - one poll = open, fetch, close, four error mappings
        """Fetch data for all selected accounts, compute stats, emit events."""
        result: dict = {}
        new_events: list[dict] = []
        pending_seen: dict[str, set[str]] = {}
        if self._client is None:
            raise ConfigEntryAuthFailed(_MSG_CLIENT_NOT_INITIALISED)
        client = self._client

        if self.is_2fa_pending and self._tan_response is not None:
            if client.has_open_dialog:
                # The dialog this challenge belongs to is open but not
                # authenticated. Opening nothing and fetching nothing is the
                # only safe move: python-fints would reuse that dialog,
                # Atruvia would refuse the jobs (9340) and python-fints would
                # read the refusal as a wrong PIN — taking the re-auth button
                # away while the notification still asks the user to press it.
                return self._pending_challenge_result(self._tan_response)
            # Pending state without a dialog: the challenge died with it (a
            # bank-side timeout, a failed HKTAN, any drift) and can no longer
            # be answered. Drop it and poll normally instead of parking the
            # entry forever. The notification stays for now — this poll either
            # succeeds and dismisses it, or raises a fresh challenge and
            # creates it again.
            self._tan_response = None
            self.is_2fa_pending = False

        try:
            # One standing dialog per poll. Without it python-fints opens a
            # dialog per call, and a bank that demands SCA at dialog init
            # (3955) gets its challenge ignored and its jobs refused (9340).
            await self.hass.async_add_executor_job(self._open_dialog, client)
            accounts = await self.hass.async_add_executor_job(client.get_accounts)
            for iban in self._selected_accounts:
                account = next((a for a in accounts if a.iban == iban), None)
                if account is None:
                    # Masked: this fires at WARNING (default log level) for a
                    # perfectly ordinary cause — a closed or renumbered
                    # account — so the full IBAN must not land in the log.
                    _LOGGER.warning(
                        "Account %s not found at bank, skipping",
                        _mask_iban_for_event(iban),
                    )
                    continue

                balance_data = await self.hass.async_add_executor_job(
                    client.get_balance, account
                )
                transactions = await self.hass.async_add_executor_job(
                    client.get_transactions, account, STATS_WINDOW_DAYS
                )

                stats = _compute_stats(transactions)
                events, seen_snapshot = self._detect_new_transactions(
                    iban, transactions
                )
                new_events.extend(events)
                pending_seen[iban] = seen_snapshot

                result[iban] = {
                    "iban": iban,
                    "balance": balance_data["balance"],
                    "currency": balance_data["currency"],
                    "available_balance": balance_data["available_balance"],
                    "balance_pending": balance_data["balance_pending"],
                    "pending_amount": balance_data["pending_amount"],
                    "booking_date": balance_data["booking_date"],
                    "transactions": transactions,
                    "stats": stats,
                }
            # One HKEND per poll; also ends the dialog complete_tan left open.
            await self.hass.async_add_executor_job(client.close_dialog)
        except TanRequiredError as err:
            # Dialog stays open: complete_tan continues it after the user
            # confirmed in the app and pressed the button.
            return self._pending_challenge_result(err.response)
        except AuthRejectedError as err:
            # Wrong or changed PIN: never retry — Atruvia locks the access
            # after a few failed logins. The wrapper already dropped the
            # python-fints client (blocked PIN object); hand over to HA's
            # reauth flow for new credentials.
            await self.hass.async_add_executor_job(client.close)
            self.is_2fa_pending = False
            self._tan_response = None
            # The button went unavailable with the pending state; the
            # notification asking the user to press it must go too.
            pn_async_dismiss(self.hass, "fints_atruvia_reauth")
            _LOGGER.error(  # noqa: TRY400 - log hygiene: bare response codes only, no bank text (SECURITY.md §10)
                "FinTS login rejected by bank (codes: %s)",
                ",".join(err.codes) or "none",
            )
            raise ConfigEntryAuthFailed(_MSG_AUTH_REJECTED) from err
        except CredentialStoreError as err:
            # Decryption failed — typically because master key file was lost.
            # Surface via reauth so the user can re-enter the PIN.
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception as err:
            # Drop the python-fints client: after a mid-dialog rejection its
            # PIN object may be blocked and the dialog is dead either way. The
            # next poll rebuilds it from the stored FinTS state. Log only the
            # exception type chain (bank text may hide in messages); the
            # original exception is still chained via ``raise from``.
            await self.hass.async_add_executor_job(client.close)
            self.is_2fa_pending = False
            self._tan_response = None
            pn_async_dismiss(self.hass, "fints_atruvia_reauth")
            _LOGGER.error(  # noqa: TRY400 - log hygiene: no python-fints traceback (SECURITY.md §10)
                "FinTS update failed: %s", describe_exception_chain(err)
            )
            raise UpdateFailed(_MSG_UPDATE_FAILED) from err

        # Update succeeded for all accounts: mark seen-set as initialised, fire
        # events, and persist. Persistence happens after firing so the receiving
        # automations have observed the events when state is checkpointed.
        # ``pending_seen`` is only merged into ``self._seen_hashes`` here, once
        # every account in this update round has succeeded — an earlier
        # failure (TanRequiredError / UpdateFailed) must not advance the
        # seen-set for accounts that were already processed, or their events
        # would be lost forever on the next poll.
        was_uninitialised = not self._seen_initialised
        self._seen_initialised = True
        if not was_uninitialised:
            for payload in new_events:
                self.hass.bus.async_fire(EVENT_NEW_TRANSACTION, payload)
        self._seen_hashes.update(pending_seen)
        await self._async_save_seen()

        # Persist updated FinTS state (system_id, BPD/UPD) so future dialogs
        # don't need to re-sync — important for avoiding unnecessary SCA.
        await self._persist_fints_state()

        # Clear any pending 2FA state.
        self.is_2fa_pending = False
        self._tan_response = None
        pn_async_dismiss(self.hass, "fints_atruvia_reauth")
        return result

    async def _persist_fints_state(self) -> None:
        if self._client is None:
            return
        blob = await self.hass.async_add_executor_job(self._client.deconstruct)
        if blob is not None:
            await self._state_store.save(blob)

    async def async_complete_reauth(self, tan: str = "") -> bool:
        """Complete pending re-authentication after the user confirms SecureGo+.

        Returns ``False`` if the bank still waits for the app confirmation
        (``complete_tan`` handed back a follow-up challenge); the 2FA state
        then stays pending and the button can be pressed again. On success
        the refresh runs immediately, inside the dialog the user just
        authenticated — a debounced request could outlive it.

        Raises ``ConfigEntryAuthFailed`` if the bank rejects the login: the
        wrapper has dropped the client with its blocked PIN object, so the
        pending state is meaningless and only new credentials can help.
        """
        if self._tan_response is None or self._client is None:
            return False
        try:
            follow_up = await self.hass.async_add_executor_job(
                self._client.complete_tan, self._tan_response, tan
            )
        except AuthRejectedError as err:
            # Same exit as a rejected poll — but this path runs from the
            # button, which would otherwise turn it into a plain toast and
            # leave the entry retrying against a blocked PIN.
            self._tan_response = None
            self.is_2fa_pending = False
            pn_async_dismiss(self.hass, "fints_atruvia_reauth")
            _LOGGER.error(  # noqa: TRY400 - log hygiene: bare response codes only (SECURITY.md §10)
                "FinTS login rejected by bank (codes: %s)",
                ",".join(err.codes) or "none",
            )
            self.config_entry.async_start_reauth(self.hass)
            raise ConfigEntryAuthFailed(_MSG_AUTH_REJECTED) from err
        except Exception:
            # The dialog went with the failed HKTAN (complete_tan ends it on
            # every error path), so the challenge is unanswerable now. Clear
            # the pending state so the next poll starts a fresh dialog instead
            # of short-circuiting on a challenge that is already dead. The
            # button turns the re-raise into a toast.
            self._tan_response = None
            self.is_2fa_pending = False
            pn_async_dismiss(self.hass, "fints_atruvia_reauth")
            raise
        if follow_up is not None:
            self._tan_response = follow_up
            return False
        self._tan_response = None
        self.is_2fa_pending = False
        pn_async_dismiss(self.hass, "fints_atruvia_reauth")
        await self.async_refresh()
        return True
