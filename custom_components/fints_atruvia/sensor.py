"""Sensor platform for fints_atruvia."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN, iban_unique_id
from .coordinator import FintsBankingCoordinator

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

# An IBAN shorter than country code + last four has nothing left to mask.
_IBAN_MIN_MASKABLE_LEN = 8


def _mask_iban(iban: str) -> str:
    """Return an IBAN with the middle digits masked.

    Example: ``GB33BUKB20201555555555`` -> ``GB33 **** **** **** **** 5555``.
    Sensor attributes are recorded in the HA SQLite history and visible to
    anyone with state read access. Masking by default keeps the full account
    number out of that recorded history and out of the ``state_changed`` events
    carrying these attributes. It does not cover the legacy ``unique_id`` that
    HA's own entity-registry migration event carries — see ``SECURITY.md`` §5.
    """
    if not iban or len(iban) < _IBAN_MIN_MASKABLE_LEN:
        return iban
    clean = iban.replace(" ", "")
    head = clean[:4]
    tail = clean[-4:]
    middle = "**** " * ((len(clean) - 8 + 3) // 4)
    return f"{head} {middle.strip()} {tail}".strip()


def _to_float(value: Any) -> float | None:
    """Convert Decimal/int/float to float, or return None."""
    if value is None:
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _date_iso(value: Any) -> str | None:
    """Return an ISO date string for date/datetime, else the value as str or None."""
    if value is None:
        return None
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    return str(value)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up fints_atruvia sensor entities from a config entry."""
    coordinator: FintsBankingCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    selected_ibans: list[str] = config_entry.data.get("selected_accounts", [])

    entities: list[SensorEntity] = []
    for iban in selected_ibans:
        entities.append(FintsBankingSensor(coordinator, iban))
        entities.append(FintsIncomeSensor(coordinator, iban))
        entities.append(FintsExpenseSensor(coordinator, iban))
    async_add_entities(entities)


class FintsBankingSensor(CoordinatorEntity[FintsBankingCoordinator], SensorEntity):
    """Sensor entity representing a single bank account balance."""

    def __init__(self, coordinator: FintsBankingCoordinator, iban: str) -> None:
        """Initialise the sensor for the given IBAN."""
        super().__init__(coordinator)
        self._iban = iban
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = f"{entry_id}_{iban_unique_id(entry_id, iban)}"
        self._attr_name = f"Konto {iban[-4:]}"
        self._attr_icon = "mdi:bank"
        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self) -> float | None:
        """Return the current account balance."""
        if not self.coordinator.data:
            return None
        balance = self.coordinator.data.get(self._iban, {}).get("balance")
        return _to_float(balance)

    @property
    def native_unit_of_measurement(self) -> str:
        """Return the currency of the account."""
        return self.coordinator.data.get(self._iban, {}).get("currency", "EUR")

    @property
    def extra_state_attributes(self) -> dict:
        """Return additional state attributes.

        ``transactions`` is opt-in via the Options-Flow. By default it is
        omitted so bank-controlled purpose/counterparty text never enters
        the recorder or the state API. The Lovelace card detects the
        missing attribute and falls back to a balance-only view.
        """
        if self.coordinator.data is None:
            return {}
        account_data = self.coordinator.data.get(self._iban, {})
        attrs: dict = {
            "iban": _mask_iban(self._iban),
            "available_balance": _to_float(account_data.get("available_balance")),
            "balance_pending": _to_float(account_data.get("balance_pending")),
            "pending_amount": _to_float(account_data.get("pending_amount")),
            "booking_date": _date_iso(account_data.get("booking_date")),
            "2fa_pending": self.coordinator.is_2fa_pending,
        }
        if self.coordinator.expose_full_data:
            transactions = account_data.get("transactions", [])
            attrs["transactions"] = [
                {
                    key: float(value)
                    if key == "amount" and value is not None
                    else value
                    for key, value in txn.items()
                    # Unmasked IBAN, internal to the coordinator.
                    if key != "counterparty_account"
                }
                for txn in transactions[-10:]
            ]
        return attrs


class _FintsStatsSensor(CoordinatorEntity[FintsBankingCoordinator], SensorEntity):
    """Base class for the rolling 30-day income / expense statistics sensors.

    Uses TOTAL because HA does not accept MEASUREMENT in combination with the
    MONETARY device class. TOTAL without ``last_reset`` records the value as a
    point-in-time total at each update — fine for rolling window sums, which
    HA's long-term statistics engine treats as a current snapshot.
    """

    _stats_key: str = ""
    _name_suffix: str = ""
    _icon: str = "mdi:cash"

    def __init__(self, coordinator: FintsBankingCoordinator, iban: str) -> None:
        super().__init__(coordinator)
        self._iban = iban
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = (
            f"{entry_id}_{iban_unique_id(entry_id, iban)}_{self._stats_key}"
        )
        self._attr_name = f"Konto {iban[-4:]} {self._name_suffix}"
        self._attr_icon = self._icon
        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return None
        stats = self.coordinator.data.get(self._iban, {}).get("stats", {})
        return _to_float(stats.get(self._stats_key))

    @property
    def native_unit_of_measurement(self) -> str:
        return self.coordinator.data.get(self._iban, {}).get("currency", "EUR")

    @property
    def extra_state_attributes(self) -> dict:
        if self.coordinator.data is None:
            return {}
        stats = self.coordinator.data.get(self._iban, {}).get("stats", {})
        return {
            "iban": _mask_iban(self._iban),
            "count_30d": stats.get("count_30d"),
        }


class FintsIncomeSensor(_FintsStatsSensor):
    """Sum of all positive transactions in the last 30 days."""

    _stats_key = "income_30d"
    _name_suffix = "Einnahmen 30T"
    _icon = "mdi:cash-plus"


class FintsExpenseSensor(_FintsStatsSensor):
    """Sum of all negative transactions in the last 30 days (absolute value)."""

    _stats_key = "expense_30d"
    _name_suffix = "Ausgaben 30T"
    _icon = "mdi:cash-minus"
