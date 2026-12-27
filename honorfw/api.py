"""HONOR's update server: which full firmware it offers to a phone with given versions."""

import json
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any

from honorfw import versions
from honorfw.http import Client, Unanswered
from honorfw.pki import Credentials
from honorfw.versions import Base, Cust, Preload

URL = "https://update.platform.hihonorcloud.com/blversion/v1/version/check"
_BASE, _CUST, _PRELOAD = _ROLES = (2, 3, 4)  # the server's numbers for the package roles
_SYSTEM = 1  # its number for a verdict about the system, as opposed to a hot patch


@dataclass(frozen=True)
class State:
    """The three package versions a phone reports."""

    base: str
    cust: str
    preload: str


@dataclass(frozen=True)
class Offer:
    """A firmware: the state it installs, the ids of its packages and the server's build name.

    The server may leave out a package that the phone has already. Its id is None then.
    """

    state: State
    ids: tuple[int | None, int | None, int | None]
    build: str


class Refusal(Enum):
    """Why the server has no complete firmware for a state. The values are its own."""

    UNREGISTERED = -1  # the three versions were never released together for the model
    PARTIAL = 0  # the firmware on offer is not complete
    NO_PATH = 1  # the state is registered, but no firmware is open to it


class KeysRefused(Exception):
    """The server rejects the credentials. No other question will fare better until they are new."""


class UpdateServer:
    """Asks as one phone. The server answers for any model as long as the credentials are real.

    It takes a client of its own, with a rate of at most two questions per second.
    """

    def __init__(self, client: Client, credentials: Credentials) -> None:
        self._client = client
        self._credentials = credentials

    def recovery(self, model: str, vendor_country: str, state: State) -> Offer | Refusal:
        """Ask for the next full firmware. A phone on the newest release is offered that again."""
        headers = {"Content-Type": "application/json", "x-requestId": str(uuid.uuid4())}
        question = json.dumps(self._question(model, vendor_country, state)).encode()
        reply = self._client.post(URL, question, headers)
        if reply.status == 401:
            raise KeysRefused("the update server does not accept the device credentials")
        if reply.status != 200:
            raise Unanswered(f"update server: HTTP {reply.status}")
        try:
            return _verdict(json.loads(reply.body))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            problem = type(error).__name__  # its text could quote the reply
            raise Unanswered(f"update server: unexpected answer, {problem}") from None

    def _question(self, model: str, vendor_country: str, state: State) -> dict[str, Any]:
        versions = zip(_ROLES, (state.base, state.cust, state.preload))
        return {
            "commonRules": {
                "updateAction": "recovery",
                "devModel": model,
                "vendorCountry": vendor_country.replace("/", "_"),
                "plmn": "0",  # without a value here nothing is looked up
            },
            "cotaInfo": {},  # without this section most regions outside China are not found
            "versionPackageRules": [
                {"versionPackageType": role, "versionNumber": text} for role, text in versions
            ],
            "deviceInfo": {"deviceId": self._credentials.device_id},
            "deviceCertificate": self._credentials.device_certificate,
            "keyAttestation": self._credentials.key_attestation,
        }


def _verdict(answer: dict[str, Any]) -> Offer | Refusal:
    """Read the verdict about the system. A failed lookup reports the same error code as an
    unregistered state but no verdict, so the error code alone says nothing about the state."""
    results = (answer.get("result") or {}).get("blVersionCheckResults") or []
    system = next((result for result in results if result["blVersionType"] == _SYSTEM), None)
    if system is None:
        raise Unanswered(f"update server: no verdict, error {answer.get('errCode')}")
    if system["status"] != 0:
        return Refusal(system["status"])
    names = _by_role(system["targetBlComponents"], "versionNumber")
    ids = _by_role(system["updatePackages"], "versionId")
    if not names.keys() >= set(_ROLES):
        return Refusal.PARTIAL
    base, cust, preload = (int(ids[role]) if role in ids else None for role in _ROLES)
    offer = Offer(
        State(names[_BASE], names[_CUST], names[_PRELOAD]),
        (base, cust, preload),
        str(system["blVersionInfo"]["targetBlVersionNumber"]),
    )
    if not _is_readable(offer):
        raise Unanswered(f"update server: unreadable offer {offer.build!r}, {offer.state}")
    return offer


def _by_role(packages: list[dict[str, Any]], key: str) -> dict[int, str]:
    return {package["versionPackageType"]: str(package[key]) for package in packages}


def _is_readable(offer: Offer) -> bool:
    """Whether the build and all three versions have names of the usual form."""
    names = (offer.state.base, Base), (offer.state.cust, Cust), (offer.state.preload, Preload)
    try:
        versions.split_build(offer.build)
    except ValueError:
        return False
    return all(isinstance(versions.parse(name), kind) for name, kind in names)
