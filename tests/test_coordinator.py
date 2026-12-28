"""Tests for the coordinator's reauth, event-loss, and shutdown behaviour."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications,
)
from homeassistant.components.persistent_notification import (
    async_create as pn_async_create,
)
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.fints_atruvia import (
    CONF_BLZ,
    CONF_CREDENTIAL_ID,
    CONF_PRODUCT_ID,
    CONF_SELECTED_ACCOUNTS,
    CONF_URL,
    DOMAIN,
    EVENT_NEW_TRANSACTION,
)
from custom_components.fints_atruvia.api import AuthRejectedError, TanRequiredError
from custom_components.fints_atruvia.coordinator import (
    FintsBankingCoordinator,
    _transaction_hash,
)

_REAUTH_NOTIFICATION = "fints_atruvia_reauth"

_IBAN1 = "DE11500105175407324931"
_IBAN2 = "DE02500105170137075030"


def _make_entry(selected_accounts: list[str]) -> MockConfigEntry:
    """Build a config entry shaped like the one FintsBankingCoordinator expects."""
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_BLZ: "12345678",
            CONF_URL: "https://example.test/fints",
            CONF_PRODUCT_ID: None,
            CONF_SELECTED_ACCOUNTS: selected_accounts,
            CONF_CREDENTIAL_ID: "test-cred-id",
        },
        options={},
    )


def _make_coordinator(hass, selected_accounts: list[str]) -> FintsBankingCoordinator:
    """Build a real coordinator with a mocked FinTS client, skipping async_init."""
    entry = _make_entry(selected_accounts)
    entry.add_to_hass(hass)
    coordinator = FintsBankingCoordinator(hass, entry)
    coordinator._client = MagicMock()
    # Avoid persisting a MagicMock as the FinTS state blob on a successful update.
    coordinator._client.deconstruct.return_value = None
    # A MagicMock return value is truthy and would read as an SCA challenge.
    coordinator._client.open_dialog.return_value = None
    return coordinator


def _raise_reauth_notification(hass) -> None:
    """Put the re-auth notification up, as a pending challenge would have."""
    pn_async_create(hass, "x", "y", notification_id=_REAUTH_NOTIFICATION)
    assert _REAUTH_NOTIFICATION in _async_get_or_create_notifications(hass)


def _account(iban: str) -> SimpleNamespace:
    return SimpleNamespace(iban=iban)


def _balance() -> dict:
    return {
        "balance": Decimal("100.00"),
        "currency": "EUR",
        "available_balance": Decimal("100.00"),
        "balance_pending": Decimal(0),
        "pending_amount": Decimal(0),
        "booking_date": "2026-08-01",
    }


async def test_tan_required_before_first_success_returns_empty_data(hass):
    """First poll with an SCA challenge: expose the entities, keep 2FA pending.

    Raising ConfigEntryAuthFailed here would send the user through the reauth
    flow, whose own TAN completion reloads the entry — and the first poll would
    demand SCA again for a bank without exemption (endless loop). With ``{}``
    the sensors exist (unknown, ``2fa_pending``), the button is available and
    the confirmation completes in the dialog that is still open.
    """
    coordinator = _make_coordinator(hass, [_IBAN1])
    challenge = SimpleNamespace(name="init challenge")
    coordinator._client.open_dialog.return_value = challenge

    result = await coordinator._async_update_data()

    assert result == {}
    assert coordinator.is_2fa_pending is True
    assert coordinator._tan_response is challenge
    coordinator._client.get_accounts.assert_not_called()
    coordinator._client.close_dialog.assert_not_called()
    coordinator._client.close.assert_not_called()


async def test_tan_required_with_existing_data_returns_last_good(hass):
    """Fix 1 regression: once data exists, a TAN request must return last-known-good."""
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator.data = {"stale": "data"}
    coordinator._client.get_accounts.side_effect = TanRequiredError(SimpleNamespace())

    result = await coordinator._async_update_data()

    assert result is coordinator.data
    assert coordinator.is_2fa_pending is True


async def test_poll_with_unanswered_challenge_leaves_the_bank_alone(hass):
    """Second poll before the button was pressed: do not touch the bank at all.

    The dialog the challenge belongs to is still open and unauthenticated.
    Sending jobs into it earns a 9340, which python-fints reads as a wrong
    PIN — it would take the re-auth button away while the notification still
    asks the user to press it.
    """
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator.data = {"prior": "state"}
    challenge = SimpleNamespace(name="pending challenge")
    coordinator.is_2fa_pending = True
    coordinator._tan_response = challenge
    coordinator._client.has_open_dialog = True

    result = await coordinator._async_update_data()

    assert result is coordinator.data
    assert coordinator.is_2fa_pending is True
    assert coordinator._tan_response is challenge
    assert _REAUTH_NOTIFICATION in _async_get_or_create_notifications(hass)
    coordinator._client.open_dialog.assert_not_called()
    coordinator._client.get_accounts.assert_not_called()
    coordinator._client.close_dialog.assert_not_called()
    coordinator._client.close.assert_not_called()


async def test_poll_with_unanswered_challenge_returns_empty_without_data(hass):
    """Same short circuit on a restart: no data yet, so the entities need ``{}``."""
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator.is_2fa_pending = True
    coordinator._tan_response = SimpleNamespace(name="pending challenge")
    coordinator._client.has_open_dialog = True

    assert await coordinator._async_update_data() == {}

    coordinator._client.open_dialog.assert_not_called()


async def test_pending_state_without_a_dialog_is_stale_and_polls_normally(hass):
    """A challenge whose dialog is gone must not park the entry forever.

    ``complete_tan`` closes the dialog on any failure, and the bank drops a
    held dialog on its own after a while. Short-circuiting on the pending
    flags alone would then skip every later poll.
    """
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator._seen_initialised = True
    coordinator.is_2fa_pending = True
    coordinator._tan_response = SimpleNamespace(name="stale challenge")
    coordinator._client.has_open_dialog = False
    coordinator._client.get_accounts.return_value = [_account(_IBAN1)]
    coordinator._client.get_balance.return_value = _balance()
    coordinator._client.get_transactions.return_value = []
    observed: dict = {}

    def open_dialog():
        # Prove the stale state was dropped before the bank was contacted,
        # not just by the success tail.
        observed["pending"] = coordinator.is_2fa_pending
        observed["challenge"] = coordinator._tan_response
        # side_effect returning None falls back to the mock's return_value,
        # which _make_coordinator already set to None (no challenge).

    coordinator._client.open_dialog.side_effect = open_dialog

    result = await coordinator._async_update_data()

    assert _IBAN1 in result
    coordinator._client.open_dialog.assert_called_once()
    assert observed == {"pending": False, "challenge": None}


async def test_successful_poll_opens_one_dialog_and_closes_it_after_the_fetch(hass):
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator._seen_initialised = True
    coordinator._client.get_accounts.return_value = [_account(_IBAN1)]
    coordinator._client.get_balance.return_value = _balance()
    coordinator._client.get_transactions.return_value = []
    manager = MagicMock()
    manager.attach_mock(coordinator._client.open_dialog, "open_dialog")
    manager.attach_mock(coordinator._client.get_accounts, "get_accounts")
    manager.attach_mock(coordinator._client.close_dialog, "close_dialog")

    result = await coordinator._async_update_data()

    assert _IBAN1 in result
    names = [c[0] for c in manager.mock_calls]
    assert names == ["open_dialog", "get_accounts", "close_dialog"]
    coordinator._client.close.assert_not_called()


async def test_job_level_tan_request_keeps_dialog_open(hass):
    """A challenge from get_balance must not close the dialog complete_tan needs."""
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator.data = {"prior": "state"}
    coordinator._client.get_accounts.return_value = [_account(_IBAN1)]
    coordinator._client.get_balance.side_effect = TanRequiredError(SimpleNamespace())

    result = await coordinator._async_update_data()

    assert result is coordinator.data
    assert coordinator.is_2fa_pending is True
    coordinator._client.close_dialog.assert_not_called()
    coordinator._client.close.assert_not_called()


async def test_rejected_login_raises_auth_failed_and_drops_client(hass, caplog):
    """Wrong PIN: no retry loop (the bank locks after a few attempts)."""
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator.data = {"prior": "state"}
    # A stored challenge would short-circuit the poll before it reaches the
    # bank (see test_poll_with_unanswered_challenge_leaves_the_bank_alone);
    # what has to hold here is that the failure force-clears the flag.
    coordinator.is_2fa_pending = True
    coordinator._tan_response = None
    coordinator._client.open_dialog.side_effect = AuthRejectedError(codes=("9942",))
    _raise_reauth_notification(hass)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

    coordinator._client.close.assert_called_once()
    assert "9942" in caplog.text
    assert coordinator.is_2fa_pending is False
    assert coordinator._tan_response is None
    # The button is gone with the client, so the notification asking the user
    # to press it must go too.
    assert _REAUTH_NOTIFICATION not in _async_get_or_create_notifications(hass)


async def test_generic_failure_drops_client_and_logs_exception_chain(hass, caplog):
    """python-fints' blocked-PIN Exception must not survive into the next poll."""
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator.is_2fa_pending = True
    coordinator._tan_response = None
    blocked = Exception("Refusing to use PIN after block")
    blocked.__cause__ = RuntimeError("PIN wrong?")
    coordinator._client.get_accounts.side_effect = blocked
    _raise_reauth_notification(hass)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    coordinator._client.close.assert_called_once()
    coordinator._client.close_dialog.assert_not_called()
    assert "FinTS update failed: Exception <- RuntimeError" in caplog.text
    assert "Refusing" not in caplog.text
    assert coordinator.is_2fa_pending is False
    assert coordinator._tan_response is None
    assert _REAUTH_NOTIFICATION not in _async_get_or_create_notifications(hass)


async def test_no_lost_events_when_later_account_fails(hass):
    """Fix 2: seen-hashes must not advance for accounts whose update never completed."""
    coordinator = _make_coordinator(hass, [_IBAN1, _IBAN2])
    coordinator._seen_initialised = True
    # Both IBANs are already tracked (empty window so far) — an IBAN missing
    # from the seen-set entirely would seed silently instead of firing.
    coordinator._seen_hashes = {_IBAN1: set(), _IBAN2: set()}
    coordinator.data = {"prior": "state"}  # simulate a previously successful update

    new_txn = {
        "date": "2026-08-01",
        "amount": Decimal("42.00"),
        "purpose": "Miete",
        "creditor": "Foo GmbH",
        "currency": "EUR",
    }
    iban2_should_fail = True

    def get_accounts():
        return [_account(_IBAN1), _account(_IBAN2)]

    def get_balance(account):
        if account.iban == _IBAN2 and iban2_should_fail:
            raise TanRequiredError(SimpleNamespace())
        return _balance()

    def get_transactions(account, _days):
        return [new_txn] if account.iban == _IBAN1 else []

    coordinator._client.get_accounts.side_effect = get_accounts
    coordinator._client.get_balance.side_effect = get_balance
    coordinator._client.get_transactions.side_effect = get_transactions

    events = async_capture_events(hass, EVENT_NEW_TRANSACTION)

    # First poll: IBAN1 is processed fine, but IBAN2 aborts with a TanRequiredError.
    result = await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert result is coordinator.data
    assert coordinator.is_2fa_pending is True
    assert _transaction_hash(new_txn) not in coordinator._seen_hashes.get(_IBAN1, set())
    assert events == []

    # Second poll: both accounts succeed now. The transaction discarded above
    # must still be reported as new — it must not have been silently marked seen.
    # The user answered the challenge in between; clearing the pending state is
    # what async_complete_reauth does before it refreshes.
    coordinator.is_2fa_pending = False
    coordinator._tan_response = None
    iban2_should_fail = False
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["transaction_hash"] == _transaction_hash(new_txn)


async def test_newly_added_account_seeds_silently_without_event_flood(hass):
    """A newly tracked IBAN on an existing entry must not replay its history.

    Verification finding 2 (2026-08-11): once ``_seen_initialised`` is set,
    an IBAN without a seen-set entry (added via the reauth flow) had every
    historical booking counted as new — 6 events at once in the repro.
    """
    coordinator = _make_coordinator(hass, [_IBAN1, _IBAN2])
    old_txn = {
        "date": "2026-07-15",
        "amount": Decimal("-10.00"),
        "purpose": "Bekannt",
        "creditor": "Alt GmbH",
        "currency": "EUR",
    }
    backfill = [
        {
            "date": f"2026-07-{day:02d}",
            "amount": Decimal("-5.00"),
            "purpose": f"Historisch {day}",
            "creditor": "Laden",
            "currency": "EUR",
        }
        for day in (20, 21, 22)
    ]
    # Entry already initialised, but only IBAN1 has ever been polled.
    coordinator._seen_initialised = True
    coordinator._seen_hashes = {_IBAN1: {_transaction_hash(old_txn)}}

    iban2_txns = list(backfill)
    coordinator._client.get_accounts.return_value = [
        _account(_IBAN1),
        _account(_IBAN2),
    ]
    coordinator._client.get_balance.return_value = _balance()
    coordinator._client.get_transactions.side_effect = lambda account, _days: (
        [old_txn] if account.iban == _IBAN1 else iban2_txns
    )

    events = async_capture_events(hass, EVENT_NEW_TRANSACTION)

    # First poll with the new account: seed silently, no event flood.
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert events == []
    assert coordinator._seen_hashes[_IBAN2] == {_transaction_hash(t) for t in backfill}

    # A genuinely new booking on the new account afterwards must still fire.
    new_txn = {
        "date": "2026-08-11",
        "amount": Decimal("-13.37"),
        "purpose": "Wirklich neu",
        "creditor": "Neu GmbH",
        "currency": "EUR",
    }
    iban2_txns.append(new_txn)
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["iban_last4"] == _IBAN2[-4:]
    assert events[0].data["transaction_hash"] == _transaction_hash(new_txn)


async def test_missing_account_warning_masks_the_iban(hass, caplog):
    """A selected IBAN missing at the bank is logged at WARNING — masked only."""
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator._seen_initialised = True
    coordinator._client.get_accounts.return_value = []

    result = await coordinator._async_update_data()

    assert result == {}
    assert "not found at bank" in caplog.text
    # Full IBAN must not appear anywhere in the log record.
    assert _IBAN1 not in caplog.text
    assert "5010517540732" not in caplog.text
    # ...but the operator still has to be able to tell which account it was.
    assert _IBAN1[-4:] in caplog.text


async def test_async_shutdown_wipes_pin_closes_client_and_calls_super(hass):
    """Fix 3: async_shutdown must wipe the PIN, close the client, and call super()."""
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator._pin = "1234"
    mock_client = coordinator._client

    await coordinator.async_shutdown()

    assert coordinator._pin is None
    assert coordinator._client is None
    mock_client.close.assert_called_once()
    # DataUpdateCoordinator.async_shutdown() sets this — proves super() ran.
    assert coordinator._shutdown_requested is True


async def test_config_entry_is_set_via_super_init(hass):
    """Fix 4: config_entry must go through super().__init__(), not an ad hoc set."""
    entry = _make_entry([_IBAN1])
    entry.add_to_hass(hass)

    coordinator = FintsBankingCoordinator(hass, entry)

    assert coordinator.config_entry is entry


async def test_complete_reauth_keeps_pending_when_bank_still_waits(hass):
    """complete_tan returning a challenge (3956) must not clear the 2FA state."""
    coordinator = _make_coordinator(hass, [_IBAN1])
    first = MagicMock(name="first challenge")
    pending = MagicMock(name="still pending")
    coordinator._tan_response = first
    coordinator.is_2fa_pending = True
    coordinator._client.complete_tan.return_value = pending
    coordinator.async_refresh = AsyncMock()

    assert await coordinator.async_complete_reauth() is False

    coordinator._client.complete_tan.assert_called_once_with(first, "")
    assert coordinator.is_2fa_pending is True
    assert coordinator._tan_response is pending
    coordinator.async_refresh.assert_not_awaited()


async def test_complete_reauth_clears_pending_and_refreshes_on_success(hass):
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator._tan_response = MagicMock(name="challenge")
    coordinator.is_2fa_pending = True
    coordinator._client.complete_tan.return_value = None
    coordinator.async_refresh = AsyncMock()

    assert await coordinator.async_complete_reauth() is True

    assert coordinator.is_2fa_pending is False
    assert coordinator._tan_response is None
    coordinator.async_refresh.assert_awaited_once()


async def test_complete_reauth_rejected_login_starts_the_reauth_flow(hass, caplog):
    """A rejected TAN completion must reach HA's reauth flow, not just a toast.

    ``complete_tan`` dropped the client with the blocked PIN object, so the
    pending 2FA state is meaningless; retrying the poll would only earn
    another rejection (Atruvia locks the access after a few).
    """
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator._tan_response = MagicMock(name="challenge")
    coordinator.is_2fa_pending = True
    coordinator._client.complete_tan.side_effect = AuthRejectedError(codes=("9942",))
    coordinator.async_refresh = AsyncMock()
    # MockConfigEntry.async_start_reauth really schedules a flow; the mock
    # keeps this test to the coordinator.
    coordinator.config_entry.async_start_reauth = MagicMock()
    _raise_reauth_notification(hass)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator.async_complete_reauth()

    assert coordinator.is_2fa_pending is False
    assert coordinator._tan_response is None
    assert _REAUTH_NOTIFICATION not in _async_get_or_create_notifications(hass)
    coordinator.config_entry.async_start_reauth.assert_called_once_with(hass)
    coordinator.async_refresh.assert_not_awaited()
    assert "9942" in caplog.text


async def test_complete_reauth_clears_pending_when_the_tan_fails_generically(hass):
    """Any complete_tan failure closes the dialog, so the pending state must go.

    Otherwise the challenge stays stored with no dialog behind it: the next
    poll would short-circuit on it and the button would replay it into a
    client that has nothing open.
    """
    coordinator = _make_coordinator(hass, [_IBAN1])
    coordinator._tan_response = MagicMock(name="challenge")
    coordinator.is_2fa_pending = True
    coordinator._client.complete_tan.side_effect = RuntimeError("dialog timed out")
    coordinator.async_refresh = AsyncMock()
    _raise_reauth_notification(hass)

    with pytest.raises(RuntimeError):
        await coordinator.async_complete_reauth()

    assert coordinator.is_2fa_pending is False
    assert coordinator._tan_response is None
    assert _REAUTH_NOTIFICATION not in _async_get_or_create_notifications(hass)
    coordinator.async_refresh.assert_not_awaited()


# ---------------------------------------------------------------------------
# Seen-hash migration (issue #1: hashes up to 0.6.3 had an empty purpose)
# ---------------------------------------------------------------------------


def _txn(purpose: str, *, day: int = 1, creditor: str = "Stadtwerke") -> dict:
    return {
        "date": f"2026-12-{day:02d}",
        "amount": Decimal("-10.00"),
        "purpose": purpose,
        "creditor": creditor,
        "currency": "EUR",
    }


async def _coordinator_after_update(
    hass, hass_storage, seen: dict[str, list[dict]], bank: dict[str, list[dict]]
) -> FintsBankingCoordinator:
    """Coordinator that finds a store written by 0.6.3 and polls *bank*.

    *bank* stays live: IBANs and bookings added later appear in the next poll.
    """
    coordinator = _make_coordinator(hass, [_IBAN1, _IBAN2])
    key = f"fints_atruvia_seen_transactions_{coordinator.config_entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {
            iban: [_transaction_hash(txn) for txn in txns]
            for iban, txns in seen.items()
        },
    }
    client = coordinator._client
    client.get_accounts.side_effect = lambda: [_account(iban) for iban in bank]
    client.get_balance.return_value = _balance()
    client.get_transactions.side_effect = lambda account, _days: bank[account.iban]
    await coordinator.async_load_seen()
    return coordinator


async def _poll(hass, coordinator: FintsBankingCoordinator) -> None:
    await coordinator._async_update_data()
    await hass.async_block_till_done()


async def test_update_does_not_replay_known_bookings(hass, hass_storage):
    """Bookings stored without purpose are recognised; a new one still fires."""
    known = [_txn("Rechnung 1", day=1), _txn("Rechnung 2", day=2)]
    unstructured = _txn("Freitext", day=3, creditor="")
    new = _txn("Rechnung 3", day=4)
    coordinator = await _coordinator_after_update(
        hass,
        hass_storage,
        seen={_IBAN1: [_txn("", day=1), _txn("", day=2), unstructured]},
        bank={_IBAN1: [*known, unstructured, new]},
    )
    events = async_capture_events(hass, EVENT_NEW_TRANSACTION)

    await _poll(hass, coordinator)
    await _poll(hass, coordinator)

    assert [e.data["transaction_hash"] for e in events] == [_transaction_hash(new)]
    assert coordinator._seen_hashes[_IBAN1] == {
        _transaction_hash(t) for t in (*known, unstructured, new)
    }


async def test_update_recognises_names_stored_with_the_counterparty_account(
    hass, hass_storage
):
    """0.6.3 on mt-940 5.x stored account + name, on 4.x the bare name."""
    account = "DE89370400440532013000"
    bookings = [
        {**_txn(f"Rechnung {day}", day=day), "legacy_creditor": f"{account} Stadtwerke"}
        for day in (1, 2)
    ]
    coordinator = await _coordinator_after_update(
        hass,
        hass_storage,
        seen={
            _IBAN1: [
                _txn("", day=1, creditor=f"{account} Stadtwerke"),
                _txn("", day=2),
            ]
        },
        bank={_IBAN1: bookings},
    )
    events = async_capture_events(hass, EVENT_NEW_TRANSACTION)

    await _poll(hass, coordinator)

    assert events == []


async def test_update_survives_an_account_missing_from_the_first_poll(
    hass, hass_storage
):
    """The migration is per IBAN, also across a restart in between."""
    bank = {_IBAN1: []}
    coordinator = await _coordinator_after_update(
        hass, hass_storage, seen={_IBAN1: [], _IBAN2: [_txn("")]}, bank=bank
    )
    events = async_capture_events(hass, EVENT_NEW_TRANSACTION)
    await _poll(hass, coordinator)

    await coordinator.async_load_seen()
    new = _txn("Neu", day=9)
    bank[_IBAN2] = [_txn("Rechnung 1"), new]
    await _poll(hass, coordinator)

    # Exactly one: known booking recognised, and the history was not dropped
    # (an IBAN without history would seed silently and swallow the new one).
    assert [e.data["transaction_hash"] for e in events] == [_transaction_hash(new)]


async def test_lenient_match_ends_after_the_first_poll(hass, hass_storage):
    """Afterwards a booking differing only by its purpose is new."""
    bank = {_IBAN1: [_txn("")]}
    coordinator = await _coordinator_after_update(
        hass, hass_storage, seen={_IBAN1: [_txn("")]}, bank=bank
    )
    events = async_capture_events(hass, EVENT_NEW_TRANSACTION)
    await _poll(hass, coordinator)
    assert events == []

    bank[_IBAN1] = [_txn(""), _txn("Rechnung 1")]
    await _poll(hass, coordinator)

    assert [e.data["transaction_hash"] for e in events] == [
        _transaction_hash(_txn("Rechnung 1"))
    ]
