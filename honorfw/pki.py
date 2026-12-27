"""Device credentials for the update server: where they are kept and how a phone's copy is read."""

import base64
import binascii
import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

_FILES = ("device_certificate.txt", "key_attestation.txt", "device_id.txt")
_VARIABLES = ("HONOR_DEVICE_CERTIFICATE", "HONOR_KEY_ATTESTATION", "HONOR_DEVICE_ID")

# An oeminfo record: magic, version, record id, sub id, data length, age.
_HEADER = struct.Struct("<8sIIIII")
_RECORDS = {2601: "device_certificate.txt", 2603: "key_attestation.txt"}
_LARGEST_RECORD = 65536
_JAVA_OBJECT = b"\xac\xed\x00\x05"


@dataclass(frozen=True)
class Credentials:
    """What one phone uses to identify itself. The three values only work together."""

    device_certificate: str = field(repr=False)
    key_attestation: str = field(repr=False)
    device_id: str = field(repr=False)


def load() -> Credentials | None:
    """Read a complete set from the environment, or else from ./pki."""
    for source in _from_environment, _from_files:
        if all(values := source()):
            return Credentials(*values)
    return None


def extract(oeminfo: bytes) -> dict[str, str]:
    """Find the current certificate and attestation in an oeminfo image: file name -> content."""
    newest: dict[str, tuple[int, str]] = {}
    for magic in re.finditer(b"OEM_INFO", oeminfo):
        start = magic.start()
        if start + _HEADER.size > len(oeminfo):
            break
        _, _, record, _, length, age = _HEADER.unpack_from(oeminfo, start)
        name = _RECORDS.get(record)
        if not name or not 0 < length <= _LARGEST_RECORD:
            continue
        certificate = _record_text(oeminfo, start, length)
        if certificate and age >= newest.get(name, (0, ""))[0]:
            newest[name] = (age, certificate + "\n")
    return {name: content for name, (_, content) in newest.items()}


def _from_environment() -> list[str]:
    return [os.environ.get(name, "").strip() for name in _VARIABLES]


def _from_files() -> list[str]:
    paths = [Path("pki", name) for name in _FILES]
    return [path.read_text("utf-8").strip() if path.is_file() else "" for path in paths]


def _record_text(oeminfo: bytes, start: int, length: int) -> str | None:
    """Records in a block of their own have a 512 byte header, those in a shared block 64 bytes."""
    offsets = (512, 64) if start % 4096 == 0 else (64, 512)
    for offset in offsets:
        data = oeminfo[start + offset : start + offset + length]
        if len(data) == length and (text := _certificate(data)):
            return text
    return None


def _certificate(data: bytes) -> str | None:
    """A certificate is a Java object in Base64, usually after its length as four hex digits."""
    text = data.split(b"\0", 1)[0].strip()
    if re.match(rb"[0-9A-Fa-f]{4}rO0AB", text):
        text = text[4 : 4 + int(text[:4], 16)]
    try:
        is_certificate = base64.b64decode(text, validate=True).startswith(_JAVA_OBJECT)
    except binascii.Error:
        return None
    return text.decode("ascii") if is_certificate else None
