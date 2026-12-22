"""Tests for the vendored python-fints (see ``_vendor/README.md``)."""

from __future__ import annotations

import json
import re
from importlib.metadata import requires
from pathlib import Path

from packaging.requirements import Requirement

import custom_components.fints_atruvia as integration
from custom_components.fints_atruvia._vendor.fints import client, connection
from custom_components.fints_atruvia._vendor.fints.segments import auth
from custom_components.fints_atruvia.api import _ExtendedFinTSClient

_ROOT = Path(integration.__file__).parent
_VENDORED = _ROOT / "_vendor" / "fints"


def test_wrapper_uses_the_vendored_library():
    """Core's own FinTS integration may have fints 3.1.0 loaded in the process."""
    assert issubclass(_ExtendedFinTSClient, client.FinTS3PinTanClient)
    assert client.__name__ == "custom_components.fints_atruvia._vendor.fints.client"


def test_integration_never_imports_an_installed_fints():
    """One absolute import would mix the installed 3.1.0 into the vendored 5.x."""
    absolute = re.compile(r"^\s*(?:from|import)\s+fints\b", re.MULTILINE)
    files = list(_ROOT.rglob("*.py"))
    assert _VENDORED / "client.py" in files
    assert [str(f) for f in files if absolute.search(f.read_text("utf-8"))] == []


def test_vendored_loggers_keep_their_upstream_names():
    """Debug logging for the integration must not dump raw HBCI messages.

    A ``__name__`` logger would sit below ``custom_components.fints_atruvia``
    and inherit its level.
    """
    assert client.logger.name == "fints.client"
    assert connection.logger.name == "fints.connection"
    for file in _VENDORED.rglob("*.py"):
        assert "getLogger(__name__)" not in file.read_text("utf-8"), file


def test_vendored_library_supports_decoupled_tan():
    """The reason for vendoring: SecureGo+ needs HKTAN7, absent from 3.1.0."""
    assert auth.HKTAN7.VERSION == 7


def test_manifest_lists_no_core_requirement():
    """Hassfest rejects requirements Home Assistant itself depends on."""
    manifest = json.loads((_ROOT / "manifest.json").read_text("utf-8"))
    core = {Requirement(r).name.lower() for r in requires("homeassistant") or []}
    ours = {Requirement(r).name.lower() for r in manifest["requirements"]}
    assert "cryptography" in core
    assert ours.isdisjoint(core)
    assert "fints" not in ours
