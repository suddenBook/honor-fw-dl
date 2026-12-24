#!/usr/bin/env python3
"""
Honor official full firmware query, probe, download, and payload extraction tool.

Pure Python 3 standard library (no third-party pip packages required).
Uses system `curl` (Happy Eyeballs / SOCKS5) and `aria2c` (multi-connection
resumable downloads) when available, with automatic fallback to `urllib`.

Subcommands:
  extract-pki : Extract HnPKI certs (oeminfo IDs 2601 & 2603) from oeminfo.img or rooted ADB
  check       : Query Honor HnOUC (/blversion/v1/version/check) upgrade chains or full recovery sets
  probe       : Scan nearby CDN versionIds for full packages and read VERSION.mbn via HTTP Range
  inspect     : Inspect remote versionId or local ZIP metadata and payload.bin partition table
  download    : Resumable download with strict SHA-256 verification and manifest generation
  extract     : Extract partitions from Honor payload.bin (supports op=8 REPLACE_XZ) locally or via Range
"""

from __future__ import annotations

import argparse
import base64
import bz2
import concurrent.futures
import hashlib
import json
import lzma
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from typing import Any

# ==============================================================================
# Constants & Defaults
# ==============================================================================

CHECK_URL = "https://update.platform.hihonorcloud.com/blversion/v1/version/check"
CDN_HOST = "http://update.hihonorcdn.com"
CDN_PREFIX = "/TDS/data/bl/files"

DEFAULT_CDN_UA = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/144.0"
)
DEFAULT_TIMEOUT = 30

ENV_DEVICE_CERT = "HONOR_DEVICE_CERTIFICATE"
ENV_KEY_ATTESTATION = "HONOR_KEY_ATTESTATION"
ENV_DEVICE_ID = "HONOR_DEVICE_ID"

PACKAGE_TYPE_NAMES = {
    2: "base",
    3: "cust",
    4: "preload",
    5: "cota",
    13: "hotpatch",
    15: "para",
    17: "dcota",
}

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


# ==============================================================================
# Utilities
# ==============================================================================

def human_size(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


def sha256_file(path: str, chunk_size: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().upper()


def write_private_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def cdn_url(version_id: str | int, rel: str) -> str:
    return f"{CDN_HOST}{CDN_PREFIX}/v{version_id}/f1/{rel.lstrip('/')}"


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    proxy: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    user_agent: str | None = None,
    retries: int = 2,
) -> tuple[int, bytes]:
    """
    Perform an HTTP/HTTPS request.
    Note: Honor CDN origin signing only allows GET (HEAD returns 403 SignatureDoesNotMatch).
    Prefers `curl` when installed for Happy Eyeballs IPv4/IPv6 handling and SOCKS5 support.
    """
    hdrs = dict(headers or {})
    if user_agent:
        hdrs["User-Agent"] = user_agent

    if shutil.which("curl"):
        cmd = ["curl", "-sS", "--max-time", str(timeout), "-w", "\n%{http_code}"]
        if retries > 0:
            cmd += ["--retry", str(retries), "--retry-delay", "1", "--retry-connrefused"]
        if proxy:
            cmd += ["--proxy", proxy]
        if method != "GET":
            cmd += ["-X", method]
        for k, v in hdrs.items():
            cmd += ["-H", f"{k}: {v}"]
        if data is not None:
            cmd += ["--data-binary", "@-"]
        cmd.append(url)
        last_err = ""
        for attempt in range(max(1, retries + 1)):
            r = subprocess.run(
                cmd,
                input=data,
                capture_output=True,
                timeout=timeout * max(1, retries + 1) + 15,
            )
            if r.returncode == 0:
                raw = r.stdout
                nl = raw.rfind(b"\n")
                if nl >= 0:
                    return int(raw[nl + 1 :]), raw[:nl]
                last_err = "missing HTTP status trailer from curl"
            else:
                last_err = r.stderr.decode("utf-8", "replace").strip() or f"curl exit {r.returncode}"
            if attempt < retries:
                time.sleep(1.0)
        raise RuntimeError(f"HTTP request failed: {last_err} ({url})")

    # Fallback to urllib when curl is unavailable
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    handlers: list[Any] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    last_exc: Exception | None = None
    for attempt in range(max(1, retries + 1)):
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except Exception as e:
            last_exc = e
            if attempt < retries:
                time.sleep(1.0)
    raise RuntimeError(f"HTTP request failed: {last_exc} ({url})") from last_exc


def resolve_pki(args: argparse.Namespace) -> tuple[str, str, str]:
    """
    Resolve HnPKI certs and paired deviceId in priority order:
      1. Explicit CLI flags (--device-certificate / --key-attestation / --device-id)
      2. Environment variables (HONOR_DEVICE_CERTIFICATE / HONOR_KEY_ATTESTATION / HONOR_DEVICE_ID)
      3. Files in --pki-dir, ./pki/, or <script_dir>/pki/
    PKI and deviceId values are never echoed to stdout, Markdown, or JSON reports.
    """
    dev_cert_path = getattr(args, "device_certificate", "") or ""
    key_att_path = getattr(args, "key_attestation", "") or ""
    pki_dir = getattr(args, "pki_dir", "") or ""

    dev_cert = ""
    key_att = ""
    dev_id = getattr(args, "device_id", "") or ""

    if dev_cert_path:
        dev_cert = open(dev_cert_path, "r", encoding="utf-8").read().strip()
    elif os.environ.get(ENV_DEVICE_CERT):
        dev_cert = os.environ[ENV_DEVICE_CERT].strip()

    if key_att_path:
        key_att = open(key_att_path, "r", encoding="utf-8").read().strip()
    elif os.environ.get(ENV_KEY_ATTESTATION):
        key_att = os.environ[ENV_KEY_ATTESTATION].strip()

    if not dev_id and os.environ.get(ENV_DEVICE_ID):
        dev_id = os.environ[ENV_DEVICE_ID].strip()

    if not dev_cert or not key_att or not dev_id:
        search_dirs = []
        if pki_dir:
            search_dirs.append(pki_dir)
        search_dirs.extend([
            os.path.join(os.getcwd(), "pki"),
            os.path.join(SCRIPT_DIR, "pki"),
        ])
        for d in search_dirs:
            if not dev_cert:
                cand = os.path.join(d, "device_certificate.txt")
                if os.path.isfile(cand):
                    dev_cert = open(cand, "r", encoding="utf-8").read().strip()
            if not key_att:
                cand = os.path.join(d, "key_attestation.txt")
                if os.path.isfile(cand):
                    key_att = open(cand, "r", encoding="utf-8").read().strip()
            if not dev_id:
                cand = os.path.join(d, "device_id.txt")
                if os.path.isfile(cand):
                    dev_id = open(cand, "r", encoding="utf-8").read().strip()

    return dev_cert, key_att, dev_id


# ==============================================================================
# 1. HnPKI Extraction (oeminfo.img / Rooted ADB)
# ==============================================================================

OEMINFO_HDR_STRUCT = struct.Struct("<8sIIIIII")
PKI_RECORD_IDS = {
    2601: ("DEVICE_CERTIFICATE1", "device_certificate.txt"),
    2603: ("KEY_ATTESTATION", "key_attestation.txt"),
}


def parse_oeminfo_pki_bytes(blob: bytes) -> dict[int, tuple[int, str]]:
    """
    Parse Honor v8 oeminfo.img OEM_INFO blocks and extract the highest-age active
    records for ID 2601 (DEVICE_CERTIFICATE1) and ID 2603 (KEY_ATTESTATION).
    Returns {record_id: (age, base64_cert)}.
    """
    best: dict[int, tuple[int, str]] = {}
    pos = 0
    total = len(blob)

    while True:
        off = blob.find(b"OEM_INFO", pos)
        if off == -1 or off + 64 > total:
            break
        pos = off + 8
        magic, _ver, mid, _sub, dlen, age, _pad = OEMINFO_HDR_STRUCT.unpack(blob[off : off + 32])
        if magic != b"OEM_INFO" or mid not in PKI_RECORD_IDS:
            continue
        if dlen <= 0 or dlen > 65536:
            continue

        # Standard 0x1000-aligned blocks use a 512-byte header; reused blocks use a 64-byte header
        data_offsets = [512, 64] if (off % 0x1000 == 0 and off + 512 + dlen <= total) else [64, 512]
        extracted = ""
        for doff in data_offsets:
            if off + doff + dlen > total:
                continue
            raw = blob[off + doff : off + doff + dlen]
            text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
            # Format: 4-char uppercase hex length prefix (e.g. 0834 / 0624) + Java serialized cert Base64 (rO0AB...)
            if len(text) > 8 and re.fullmatch(r"[0-9A-Fa-f]{4}", text[:4]) and text[4:].startswith("rO0AB"):
                declared_len = int(text[:4], 16)
                extracted = text[4 : 4 + declared_len] if declared_len <= len(text) - 4 else text[4:]
                break
            if text.startswith("rO0AB"):
                extracted = text
                break

        if not extracted:
            continue
        try:
            decoded = base64.b64decode(extracted, validate=True)
            if not decoded.startswith(b"\xac\xed\x00\x05"):  # Java Object Serialization stream magic
                continue
        except Exception:
            continue

        prev = best.get(mid)
        if prev is None or age >= prev[0]:
            best[mid] = (age, extracted)

    return best


def cmd_extract_pki(args: argparse.Namespace) -> int:
    if args.from_adb:
        print("[*] Reading /dev/block/by-name/oeminfo via adb su ...")
        r = subprocess.run(
            ["adb", "exec-out", "su", "-c", "dd if=/dev/block/by-name/oeminfo bs=1048576 2>/dev/null"],
            capture_output=True,
            timeout=60,
        )
        if r.returncode != 0 or len(r.stdout) < 4096:
            print(f"[!] Failed to read oeminfo via ADB: {r.stderr.decode('utf-8', 'replace').strip()}", file=sys.stderr)
            return 1
        blob = r.stdout
        print(f"[*] Read oeminfo ({human_size(len(blob))})")
    else:
        if not args.oeminfo or not os.path.isfile(args.oeminfo):
            print("[!] Provide a valid oeminfo.img path or pass --from-adb", file=sys.stderr)
            return 2
        with open(args.oeminfo, "rb") as f:
            blob = f.read()

    found = parse_oeminfo_pki_bytes(blob)
    if not found:
        print("[!] No valid HnPKI records (ID 2601 / 2603) found in oeminfo", file=sys.stderr)
        return 1

    os.makedirs(args.out_dir, exist_ok=True)
    for rid, (name, fname) in PKI_RECORD_IDS.items():
        if rid not in found:
            print(f"[!] Missing record ID {rid} ({name})", file=sys.stderr)
            continue
        age, cert_b64 = found[rid]
        out_path = os.path.join(args.out_dir, fname)
        write_private_text(out_path, cert_b64 + "\n")
        print(f"[OK] ID {rid} ({name}, age={age}, {len(cert_b64)} B) -> {out_path}")

    if args.from_adb:
        serial = adb_getprop("ro.serialno")
        if serial:
            id_path = os.path.join(args.out_dir, "device_id.txt")
            write_private_text(id_path, serial + "\n")
            print(f"[OK] Serial (ro.serialno) -> {id_path}")

    return 0 if len(found) == 2 else 1


# ==============================================================================
# 2. HnOUC Cloud Query (/blversion/v1/version/check) & Upgrade Chain Walk
# ==============================================================================

def adb_getprop(name: str) -> str:
    r = subprocess.run(["adb", "shell", "getprop", name], capture_output=True, text=True, timeout=10)
    return r.stdout.strip() if r.returncode == 0 else ""


def adb_prop_prefer(*names: str) -> str:
    for n in names:
        v = adb_getprop(n)
        if v:
            return v
    return ""


def adb_shell(cmd: str, *, root: bool = False, timeout: int = 15) -> str:
    argv = ["adb", "exec-out", "su", "-c", cmd] if root else ["adb", "shell", cmd]
    r = subprocess.run(argv, capture_output=True, timeout=timeout)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def fill_args_from_adb(args: argparse.Namespace) -> None:
    args.model = args.model or adb_getprop("ro.product.model")
    args.cust = args.cust or adb_prop_prefer("ro.magic.cversion", "ro.product.CustCVersion")
    args.device_id = args.device_id or adb_getprop("ro.serialno")
    live_board = adb_getprop("ro.board.boardid")
    if live_board and not args.board_id:
        args.board_id = live_board
    args.fingerprint = args.fingerprint or adb_getprop("ro.build.fingerprint")

    base = adb_prop_prefer("ro.comp.hl.product_base_version.real", "ro.comp.hl.product_base_version")
    if base and not args.base:
        args.base = base
    custv = adb_prop_prefer("ro.comp.hl.product_cust_version.real", "ro.comp.hl.product_cust_version")
    if custv and not args.cust_ver:
        args.cust_ver = custv
    prev = adb_prop_prefer("ro.comp.hl.product_preload_version.real", "ro.comp.hl.product_preload_version")
    if prev and not args.preload_ver:
        args.preload_ver = prev

    cota = adb_getprop("msc.sys.defaultcotaversion")
    if cota and not args.cota_ver:
        args.cota_ver = cota
    plat = adb_getprop("ro.build.version.magic")
    if plat:
        args.software_platform = args.software_platform or plat
        if plat.startswith("MagicOS_") and not args.platform_version:
            args.platform_version = plat.split("_", 1)[1]
    args.gms_version = args.gms_version or adb_getprop("ro.com.google.gmsversion")
    rel = adb_getprop("ro.build.version.release")
    if rel and not args.os:
        args.os = f"Android {rel}"

    if not args.vendor_country:
        custom = ""
        out = adb_shell("head -n 1 /data/custom.bin", root=False).strip()
        if "/" in out:
            custom = out.splitlines()[0].strip()
        else:
            vc = adb_getprop("ro.boot.vendorcountry") or adb_getprop("ro.product.VendorCountry")
            if "/" in vc:
                custom = vc
        if "/" in custom:
            args.vendor_country = custom

    if not args.client_version:
        pkg_dump = adb_shell("dumpsys package com.hihonor.ouc")
        for line in pkg_dump.splitlines():
            s = line.strip()
            if s.startswith("versionCode="):
                args.client_version = s.split("=", 1)[1].split()[0]
                break


def normalize_vc(vendor_country: str) -> tuple[str, str, str]:
    """Split 'all/cn' or 'all_cn' into (vendor, country, vendor_country_underscore)."""
    vc = vendor_country.strip()
    if "/" in vc:
        v, c = vc.split("/", 1)
        return v, c, f"{v}_{c}"
    if "_" in vc:
        v, c = vc.split("_", 1)
        return v, c, vc
    return "def", vc or "spcseas", f"def_{vc or 'spcseas'}"


def build_check_body(
    *,
    model: str,
    cust: str,
    vendor_country: str,
    base_number: str,
    cust_number: str,
    preload_number: str,
    patch_version: str,
    cota_version: str,
    device_id: str,
    udid: str,
    board_id: str,
    fingerprint: str,
    action: str,
    client_version: str,
    client_name: str,
    software_platform: str,
    platform_version: str,
    gms_version: str,
    os_str: str,
    language: str,
    d_version: str,
    dev_cert: str,
    key_att: str,
) -> dict[str, Any]:
    vendor, country, vc_wire = normalize_vc(vendor_country)
    base_short = base_number.rsplit(" ", 1)[-1]
    fp = fingerprint or f"HONOR/{model}/HN{model.split('-')[0]}:16/HONOR{model}/{base_short}{cust}E1R1P1:user/release-keys"

    rules: list[dict[str, Any]] = [
        {"versionPackageType": 2, "versionNumber": base_number},
        {"versionPackageType": 3, "versionNumber": cust_number},
        {"versionPackageType": 4, "versionNumber": preload_number},
    ]
    if patch_version:
        rules.append({"versionPackageType": 13, "versionNumber": patch_version})
    if cota_version:
        rules.append({
            "versionPackageType": 5,
            "versionNumber": cota_version,
            "rules": {"appInfos": [], "cotaAppListVersion": "R0", "iconDpi": "480"},
        })

    sale_info = f"|{vendor}|{country}|N|{software_platform}|12 GB|512 GB|8_3.2GHz|Y||{client_name}|Y"
    body: dict[str, Any] = {
        "commonRules": {
            "platformVersion": platform_version,
            "gmsVersion": gms_version,
            "updateAction": action,
            "updateType": 1,
            "networkType": 2,
            "clientType": "hnouc",
            "clientVersion": client_version,
            "dVersion": d_version,
            "cVersion": cust,
            "currentTime": int(time.time() * 1000),
            "devModel": model,
            "fingerPrint": fp,
            "language": language,
            "os": os_str,
            "subGroup": "",
            "verGroup": "",
            "vnKey": ";",
            "saleInfo": sale_info,
            "vendorCountry": vc_wire,
            "boardID": board_id,
            "softwarePlatform": software_platform,
            "usageInfo": "error",
            "plmn": "0",
            "deviceType": "PHONE",
            "checkMode": "NORMAL",
            "verifyInfo": json.dumps(
                {"data": "Y", "hwInit": "Y", "hota": "Y|Y|Y", "payCenter": "Y", "verNum": "N"},
                separators=(",", ":"),
            ),
            "logOnly": False,
        },
        "versionPackageRules": rules,
        "deviceInfo": {"deviceId": device_id, "udid": udid},
        "cotaInfo": {"vendorCota": "", "country": "DEFAULT", "vendorExpiredTime": 0},
        "lastFailStatus": [],
    }
    if key_att:
        body["keyAttestation"] = key_att
    if dev_cert:
        body["deviceCertificate"] = dev_cert
    return body


def call_version_check(
    body: dict[str, Any],
    *,
    model: str,
    device_id: str,
    proxy: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, dict[str, Any]]:
    headers = {
        "Content-Type": "application/json; charset=UTF-8",
        "Accept-Encoding": "identity",
        "Connection": "keep-alive",
        "x-productId": "SmartPhone",
        "x-deviceDescId": device_id,
        "x-devModel": model,
        "x-requestId": str(uuid.uuid4()),
    }
    payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
    status, raw = http_request(
        CHECK_URL, method="POST", headers=headers, data=payload, proxy=proxy, timeout=timeout
    )
    try:
        return status, json.loads(raw.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        return status, {"_raw": raw.decode("utf-8", "replace")}


def summarize_check_response(resp: dict[str, Any]) -> list[dict[str, Any]]:
    hops = []
    for item in (resp.get("result") or {}).get("blVersionCheckResults") or []:
        if not isinstance(item, dict):
            continue
        info = item.get("blVersionInfo") or {}
        hops.append({
            "status": item.get("status"),
            "blVersionType": item.get("blVersionType"),
            "current": info.get("currentBlVersionNumber"),
            "target": info.get("targetBlVersionNumber"),
            "lane": info.get("laneName"),
            "updateAction": info.get("updateAction"),
            "descriptPackageId": item.get("descriptPackageId"),
            "components": item.get("targetBlComponents") or [],
            "updatePackages": item.get("updatePackages") or [],
        })
    return hops


def parse_filelist_xml(version_id: str | int, raw: bytes) -> dict[str, Any]:
    """Parse raw CDN filelist.xml bytes into a structured dictionary."""
    vid = str(version_id)
    url = cdn_url(vid, "full/filelist.xml")
    out: dict[str, Any] = {"versionId": vid, "url": url, "http": 200}
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        out["error"] = f"XML parse error: {e}"
        return out

    out["packageType"] = (root.findtext("packageType") or "").strip()
    out["packageSolution"] = (root.findtext("packageSolution") or "").strip()
    out["sdkVersion"] = (root.findtext("sdkVersion") or "").strip()
    out["securityPatch"] = (root.findtext("securityPatch") or "").strip()
    out["supportPKI"] = (root.findtext("supportPKI") or "").strip()

    vendor = root.find("vendorInfo")
    if vendor is not None:
        out["vendorName"] = vendor.attrib.get("name", "")
        out["vendorPackage"] = vendor.attrib.get("package", "")

    vab = root.find("VirtualAB")
    if vab is not None:
        out["virtualAb"] = {
            "support": (vab.findtext("support") or "").strip(),
            "supportCowCompress": (vab.findtext("supportCowCompress") or "").strip(),
            "forceCowCompress": (vab.findtext("ForceCowCompress") or "").strip(),
            "compressCowSize": (vab.findtext("compressCowSize") or "").strip(),
            "cowsize": (vab.findtext("cowsize") or "").strip(),
            "payloadOffset": (vab.findtext("payloadOffset") or "").strip(),
            "fileHash": (vab.findtext("fileHash") or "").strip(),
            "fileSize": (vab.findtext("fileSize") or "").strip(),
            "metadataHash": (vab.findtext("metadataHash") or "").strip(),
            "metadataSize": (vab.findtext("metadataSize") or "").strip(),
            "powerWash": (vab.findtext("powerWash") or "").strip(),
            "switchSlotOnReboot": (vab.findtext("switchSlotOnReboot") or "").strip(),
            "runPostInstall": (vab.findtext("runPostInstall") or "").strip(),
        }

    files = []
    for fnode in root.findall("files/file"):
        spath = (fnode.findtext("spath") or "").strip()
        if not spath:
            continue
        files.append({
            "name": spath,
            "size": int(fnode.findtext("size") or "0"),
            "sha256": (fnode.findtext("sha256") or "").strip().upper(),
            "download": cdn_url(vid, f"full/{spath}"),
        })
    out["files"] = files
    return out


def fetch_filelist(
    version_id: str | int,
    *,
    proxy: str | None = None,
    user_agent: str = DEFAULT_CDN_UA,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = 2,
) -> dict[str, Any]:
    """Fetch and parse CDN filelist.xml using GET (never HEAD)."""
    vid = str(version_id)
    url = cdn_url(vid, "full/filelist.xml")
    status, raw = http_request(
        url,
        method="GET",
        headers={"Accept-Encoding": "identity"},
        proxy=proxy,
        timeout=timeout,
        user_agent=user_agent,
        retries=retries,
    )
    if status != 200:
        return {
            "versionId": vid,
            "url": url,
            "http": status,
            "error": raw.decode("utf-8", "replace")[:200],
        }
    return parse_filelist_xml(vid, raw)


# ==============================================================================
# 3. Remote ZIP / ZIP64 Metadata Inspection via HTTP Range
# ==============================================================================

def remote_zip_list_entries(
    url: str,
    total_size: int,
    *,
    proxy: str | None = None,
    user_agent: str = DEFAULT_CDN_UA,
    timeout: int = DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """Read central directory of a remote ZIP/ZIP64 (>4 GiB) via HTTP GET Range."""
    def get_range(start: int, end: int) -> bytes:
        st, data = http_request(
            url,
            method="GET",
            headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"},
            proxy=proxy,
            timeout=timeout,
            user_agent=user_agent,
        )
        if st not in (200, 206):
            raise RuntimeError(f"HTTP Range failed with status {st} ({start}-{end})")
        return data

    tail_len = min(total_size, 65536)
    tail = get_range(total_size - tail_len, total_size - 1)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise RuntimeError("ZIP EOCD signature not found")
    cd_size, cd_off = struct.unpack("<II", tail[eocd + 12 : eocd + 20])

    if cd_off == 0xFFFFFFFF or cd_size == 0xFFFFFFFF:
        loc = tail.rfind(b"PK\x06\x07")
        if loc < 0:
            raise RuntimeError("ZIP64 EOCD locator missing")
        z64_off = struct.unpack("<Q", tail[loc + 8 : loc + 16])[0]
        z64 = get_range(z64_off, min(total_size - 1, z64_off + 127))
        if not z64.startswith(b"PK\x06\x06"):
            raise RuntimeError("Invalid ZIP64 EOCD signature")
        cd_size, cd_off = struct.unpack("<QQ", z64[40:56])

    cd = get_range(cd_off, cd_off + cd_size - 1)
    pos = 0
    entries = []
    while pos + 46 <= len(cd) and cd[pos : pos + 4] == b"PK\x01\x02":
        comp, _, _, _, comp_sz, uncomp_sz, nlen, xlen, clen, _, _, _, lhoff = struct.unpack(
            "<HHHIIIHHHHHII", cd[pos + 10 : pos + 46]
        )
        name = cd[pos + 46 : pos + 46 + nlen].decode("utf-8", errors="ignore")
        extra = cd[pos + 46 + nlen : pos + 46 + nlen + xlen]
        if lhoff == 0xFFFFFFFF or comp_sz == 0xFFFFFFFF or uncomp_sz == 0xFFFFFFFF:
            ep = 0
            while ep + 4 <= len(extra):
                eid, esz = struct.unpack("<HH", extra[ep : ep + 4])
                if eid == 1:
                    vals = list(struct.unpack("<" + "Q" * (esz // 8), extra[ep + 4 : ep + 4 + esz]))
                    vi = 0
                    if uncomp_sz == 0xFFFFFFFF and vi < len(vals):
                        uncomp_sz = vals[vi]; vi += 1
                    if comp_sz == 0xFFFFFFFF and vi < len(vals):
                        comp_sz = vals[vi]; vi += 1
                    if lhoff == 0xFFFFFFFF and vi < len(vals):
                        lhoff = vals[vi]; vi += 1
                    break
                ep += 4 + esz
        entries.append({
            "name": name,
            "comp": comp,
            "comp_size": comp_sz,
            "uncomp_size": uncomp_sz,
            "lh_offset": lhoff,
        })
        pos += 46 + nlen + xlen + clen
    return entries


def remote_zip_read_small_entry(
    url: str,
    entry: dict[str, Any],
    *,
    proxy: str | None = None,
    user_agent: str = DEFAULT_CDN_UA,
    timeout: int = DEFAULT_TIMEOUT,
) -> bytes:
    """Read a small entry (e.g. VERSION.mbn, payload_properties.txt) from a remote ZIP."""
    lhoff = entry["lh_offset"]
    csz = entry["comp_size"]
    end = lhoff + 30 + len(entry["name"].encode("utf-8")) + 512 + csz
    st, buf = http_request(
        url,
        method="GET",
        headers={"Range": f"bytes={lhoff}-{end}", "Accept-Encoding": "identity"},
        proxy=proxy,
        timeout=timeout,
        user_agent=user_agent,
    )
    if st not in (200, 206) or not buf.startswith(b"PK\x03\x04"):
        raise RuntimeError(f"Failed to read remote ZIP entry {entry['name']} (HTTP {st})")
    fnl, exl = struct.unpack("<HH", buf[26:30])
    raw = buf[30 + fnl + exl : 30 + fnl + exl + csz]
    if entry["comp"] == 0:
        return raw
    if entry["comp"] == 8:
        return zlib.decompress(raw, -15)
    raise RuntimeError(f"Unsupported ZIP compression method: {entry['comp']}")


def remote_zip_data_offset(
    url: str,
    entry: dict[str, Any],
    *,
    proxy: str | None = None,
    user_agent: str = DEFAULT_CDN_UA,
    timeout: int = DEFAULT_TIMEOUT,
) -> int:
    lhoff = entry["lh_offset"]
    st, buf = http_request(
        url,
        method="GET",
        headers={"Range": f"bytes={lhoff}-{lhoff + 63}", "Accept-Encoding": "identity"},
        proxy=proxy,
        timeout=timeout,
        user_agent=user_agent,
    )
    if st not in (200, 206) or not buf.startswith(b"PK\x03\x04"):
        raise RuntimeError(f"Failed to read local ZIP header (HTTP {st})")
    fnl, exl = struct.unpack("<HH", buf[26:30])
    return lhoff + 30 + fnl + exl


def inspect_remote_zip_meta(
    fl: dict[str, Any],
    *,
    proxy: str | None = None,
    user_agent: str = DEFAULT_CDN_UA,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, str]:
    """Read VERSION.mbn, SOFTWARE_VER.mbn, and payload_properties.txt via HTTP Range."""
    zip_file = next((f for f in fl.get("files") or [] if f["name"].endswith(".zip")), None)
    if not zip_file:
        return {}
    entries = remote_zip_list_entries(
        zip_file["download"], zip_file["size"], proxy=proxy, user_agent=user_agent, timeout=timeout
    )
    wanted = ("VERSION.mbn", "SOFTWARE_VER.mbn", "payload_properties.txt", "META-INF/com/android/metadata")
    out: dict[str, str] = {}
    for e in entries:
        if e["name"] in wanted and e["uncomp_size"] < 32768:
            try:
                raw = remote_zip_read_small_entry(
                    zip_file["download"], e, proxy=proxy, user_agent=user_agent, timeout=timeout
                )
                out[e["name"]] = raw.decode("utf-8", errors="ignore").strip()
            except Exception as exc:
                out[e["name"]] = f"<error: {exc}>"
    return out


# ==============================================================================
# 4. Honor payload.bin (CrAU + op=8 REPLACE_XZ) Wire Protobuf Parser
# ==============================================================================

def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _parse_pb(buf: bytes) -> dict[int, list[Any]]:
    pos = 0
    end = len(buf)
    out: dict[int, list[Any]] = {}
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, pos = _read_varint(buf, pos)
        elif wt == 1:
            v = buf[pos : pos + 8]
            pos += 8
        elif wt == 2:
            ln, pos = _read_varint(buf, pos)
            v = buf[pos : pos + ln]
            pos += ln
        elif wt == 5:
            v = buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unknown protobuf wire type: {wt}")
        out.setdefault(fn, []).append(v)
    return out


def parse_payload_manifest(header_and_manifest: bytes) -> dict[str, Any]:
    """Parse CrAU header and DeltaArchiveManifest."""
    if len(header_and_manifest) < 24 or header_and_manifest[:4] != b"CrAU":
        raise ValueError("Invalid payload.bin (missing CrAU magic)")
    ver, mlen, mslen = struct.unpack(">QQI", header_and_manifest[4:24])
    if len(header_and_manifest) < 24 + mlen:
        raise ValueError(f"Truncated manifest buffer: need {24 + mlen}, got {len(header_and_manifest)}")
    m = _parse_pb(header_and_manifest[24 : 24 + mlen])
    block_size = m.get(3, [4096])[0]
    data_offset = 24 + mlen + mslen

    dyn_names: set[str] = set()
    dyn_groups: list[dict[str, Any]] = []
    vabc: dict[str, Any] = {}
    if 15 in m:
        dpm = _parse_pb(m[15][0])
        vabc = {
            "snapshot_enabled": bool(dpm.get(2, [0])[0]),
            "vabc_enabled": bool(dpm.get(3, [0])[0]),
            "vabc_compression_param": dpm[4][0].decode("ascii", "ignore") if 4 in dpm else "",
            "cow_version": dpm.get(5, [0])[0],
            "compression_factor": dpm.get(7, [0])[0],
        }
        for gb in dpm.get(1, []):
            g = _parse_pb(gb)
            pnames = [p.decode("ascii", "ignore") for p in g.get(3, [])]
            dyn_names.update(pnames)
            dyn_groups.append({
                "name": g[1][0].decode("ascii", "ignore"),
                "max_size": g.get(2, [0])[0],
                "partitions": pnames,
            })

    partitions = []
    for pb in m.get(13, []):
        p = _parse_pb(pb)
        name = p[1][0].decode("ascii", "ignore")
        npi = _parse_pb(p[7][0]) if 7 in p else {}
        size = npi.get(1, [0])[0]
        sha = npi[2][0].hex() if 2 in npi else ""
        ops = []
        for ob in p.get(8, []):
            op = _parse_pb(ob)
            dst_extents = []
            for eb in op.get(6, []):
                ex = _parse_pb(eb)
                dst_extents.append((ex.get(1, [0])[0], ex.get(2, [0])[0]))
            ops.append({
                "type": op[1][0],
                "data_offset": op.get(2, [0])[0],
                "data_length": op.get(3, [0])[0],
                "dst_extents": dst_extents,
            })
        partitions.append({
            "name": name,
            "size": size,
            "sha256": sha,
            "dynamic": name in dyn_names,
            "ops": ops,
        })

    return {
        "version": ver,
        "block_size": block_size,
        "manifest_size": mlen,
        "metadata_signature_size": mslen,
        "data_offset": data_offset,
        "vabc": vabc,
        "dynamic_groups": dyn_groups,
        "partitions": partitions,
    }


def _decompress_honor_op(op_type: int, chunk: bytes) -> bytes:
    """
    Decode Honor payload.bin install operation data:
      0  = REPLACE (raw)
      1  = REPLACE_BZ (bzip2)
      8  = REPLACE_XZ (Honor proprietary; AOSP uses 8 for DISCARD)
      14 = REPLACE_ZSTD (optional in newer builds)
    """
    if op_type == 0:
        return chunk
    if op_type == 1:
        return bz2.decompress(chunk)
    if op_type == 8:
        return lzma.decompress(chunk)
    if op_type == 14:
        try:
            import zstandard  # type: ignore
            return zstandard.ZstdDecompressor().decompress(chunk)
        except ImportError:
            r = subprocess.run(["zstd", "-dc"], input=chunk, capture_output=True)
            if r.returncode != 0:
                raise RuntimeError("zstd binary or python zstandard package required for op=14")
            return r.stdout
    raise RuntimeError(f"Unsupported payload op type {op_type} (full OTA package required)")


# ==============================================================================
# 5. Subcommands: check / probe / inspect / download / extract
# ==============================================================================

def render_check_markdown(report: dict[str, Any]) -> str:
    """Render a concise Markdown report (suitable for GitHub Actions Job Summary)."""
    q = report["query"]
    lines = [
        f"## Honor Firmware Check: `{q['model']}` (`{q['cust']}` / `{q['vendorCountry']}`)",
        "",
        f"- **Action**: `{q['action']}`",
        f"- **Start**: `{q['startBase']}`",
        "",
    ]
    filelists = report.get("filelists") or {}
    any_results = False
    for step in report.get("hops") or []:
        results = step.get("results") or []
        if not results:
            continue
        any_results = True
        lines.append(f"### Hop {step['step'] + 1}")
        for h in results:
            btype = "System" if h.get("blVersionType") == 1 else ("Hotpatch" if h.get("blVersionType") == 3 else f"Type {h.get('blVersionType')}")
            lines.append(f"- **{btype}**: `{h.get('current') or step['from']['base']}` -> **`{h.get('target')}`** (`{h.get('lane')}`)")
            pkgs = h.get("updatePackages") or []
            if pkgs:
                lines.append("")
                lines.append("| Package | Version ID | Type | SDK / SPL | File | Size | SHA-256 | Download |")
                lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
                for p in pkgs:
                    vid = str(p.get("versionId") or "")
                    ptype_name = PACKAGE_TYPE_NAMES.get(p.get("versionPackageType"), str(p.get("versionPackageType")))
                    fl = filelists.get(vid) or {}
                    if fl.get("http") == 200 and fl.get("files"):
                        sdk_sp = f"{fl.get('sdkVersion') or '-'} / {fl.get('securityPatch') or '-'}"
                        for f in fl["files"]:
                            if not f["name"].endswith(".zip"):
                                continue
                            lines.append(
                                f"| {ptype_name} | `v{vid}` | `{fl.get('packageType') or '-'}` | `{sdk_sp}` "
                                f"| `{f['name']}` | {human_size(f['size'])} | `{f['sha256'][:16]}...` | [link]({f['download']}) |"
                            )
                    else:
                        lines.append(
                            f"| {ptype_name} | `v{vid}` | - | - | - | - | - | [filelist]({cdn_url(vid, 'full/filelist.xml')}) |"
                        )
                lines.append("")
    if not any_results:
        lines.append("_No available firmware updates returned._")
    return "\n".join(lines) + "\n"


def run_check_query(
    *,
    model: str,
    cust: str,
    vendor_country: str,
    base: str,
    cust_ver: str = "",
    preload_ver: str = "",
    patch: str = "patch00",
    cota_ver: str = "",
    board_id: str = "",
    fingerprint: str = "",
    action: str = "upgrade",
    walk: bool = False,
    max_hops: int = 12,
    fetch_filelists: bool = False,
    dev_cert: str = "",
    key_att: str = "",
    device_id: str = "",
    udid: str = "",
    client_version: str = "170033100",
    client_name: str = "17.0.33.100",
    software_platform: str = "MagicOS_10.0.0",
    platform_version: str = "10.0.0",
    gms_version: str = "",
    os_str: str = "Android 16",
    language: str = "en-us",
    d_version: str = "D000",
    proxy: str | None = None,
    user_agent: str = DEFAULT_CDN_UA,
    timeout: int = DEFAULT_TIMEOUT,
    verbose: bool = True,
) -> dict[str, Any]:
    """Execute one or more HnOUC version/check hops and return a structured report."""
    vc = vendor_country or ("all/cn" if cust.upper() == "C00" else "def/spcseas")
    cur_base = base
    cur_cust = cust_ver or f"{model}-CUST 10.0.0.1({cust})"
    cur_preload = preload_ver or f"{model}-PRELOAD 10.0.0.1({cust}R2)"
    cur_patch = patch
    cur_fp = fingerprint
    dev_id = device_id or "0000000000000000"

    report: dict[str, Any] = {
        "query": {
            "model": model,
            "cust": cust,
            "vendorCountry": vc,
            "boardID": board_id,
            "action": action,
            "startBase": cur_base,
            "startCust": cur_cust,
            "startPreload": cur_preload,
            "startPatch": cur_patch,
        },
        "hops": [],
        "filelists": {},
        "finalState": {
            "base": cur_base,
            "cust": cur_cust,
            "preload": cur_preload,
            "patch": cur_patch,
        },
    }

    seen_states: set[tuple[str, str, str, str]] = set()
    max_steps = max_hops if walk else 1

    for step_idx in range(max_steps):
        state_key = (cur_base, cur_cust, cur_preload, cur_patch)
        if state_key in seen_states:
            break
        seen_states.add(state_key)

        body = build_check_body(
            model=model,
            cust=cust,
            vendor_country=vc,
            base_number=cur_base,
            cust_number=cur_cust,
            preload_number=cur_preload,
            patch_version=cur_patch,
            cota_version=cota_ver,
            device_id=dev_id,
            udid=udid,
            board_id=board_id,
            fingerprint=cur_fp,
            action=action,
            client_version=client_version or "170033100",
            client_name=client_name,
            software_platform=software_platform,
            platform_version=platform_version,
            gms_version=gms_version,
            os_str=os_str,
            language=language,
            d_version=d_version,
            dev_cert=dev_cert,
            key_att=key_att,
        )
        http_code, resp = call_version_check(
            body, model=model, device_id=dev_id, proxy=proxy, timeout=timeout
        )
        hops = summarize_check_response(resp)
        valid_hops = [h for h in hops if h.get("status") in (0, "0") and h.get("target")]

        report["hops"].append({
            "step": step_idx,
            "from": {"base": cur_base, "cust": cur_cust, "preload": cur_preload, "patch": cur_patch},
            "http": http_code,
            "errCode": resp.get("errCode"),
            "errMsg": resp.get("errMsg"),
            "results": valid_hops,
            "rawCheck": resp,
        })

        if http_code != 200:
            if verbose:
                print(
                    f"[!] Hop {step_idx + 1} failed: HTTP {http_code} errCode={resp.get('errCode')} {resp.get('errMsg') or ''}",
                    file=sys.stderr,
                )
            break
        if not valid_hops:
            if verbose:
                if step_idx == 0:
                    print(f"[i] No updates available (status={resp.get('status')}, errCode={resp.get('errCode')})")
                else:
                    print(f"[i] Reached latest version in chain: {cur_base}")
            break

        if verbose:
            print(f"\n=== Hop {step_idx + 1} (action={action}) ===")
        next_type1_hop = None
        for h in valid_hops:
            btype = h.get("blVersionType")
            btype_str = "SYSTEM" if btype == 1 else ("HOTPATCH" if btype == 3 else f"TYPE={btype}")
            pkgs_str = ", ".join(
                f"{PACKAGE_TYPE_NAMES.get(p.get('versionPackageType'), p.get('versionPackageType'))}=v{p.get('versionId')}"
                for p in h.get("updatePackages") or []
            )
            if verbose:
                print(f"  [{btype_str}] {h.get('current') or cur_base}  -->  {h.get('target')}")
                print(f"    Lane: {h.get('lane')} | Packages: {pkgs_str}")
                for c in h.get("components") or []:
                    cname = PACKAGE_TYPE_NAMES.get(c.get("versionPackageType"), str(c.get("versionPackageType")))
                    print(f"      - {cname:8s}: {c.get('versionNumber')} (display: {c.get('displayVersionNumber')})")
            if btype == 1 and next_type1_hop is None:
                next_type1_hop = h

            if fetch_filelists:
                fl_timeout = min(timeout, 8)
                for p in h.get("updatePackages") or []:
                    vid = str(p.get("versionId") or "")
                    if vid and vid not in report["filelists"]:
                        try:
                            fl = fetch_filelist(
                                vid, proxy=proxy, user_agent=user_agent, timeout=fl_timeout, retries=1
                            )
                        except Exception as exc:
                            fl = {"versionId": vid, "url": cdn_url(vid, "full/filelist.xml"), "http": 0, "error": str(exc)}
                        report["filelists"][vid] = fl
                        if verbose:
                            if fl.get("http") == 200:
                                finfo = ", ".join(f"{x['name']} ({human_size(x['size'])})" for x in fl.get("files") or [])
                                print(
                                    f"      [CDN v{vid}] type={fl.get('packageType') or '-'} "
                                    f"sol={fl.get('packageSolution') or '-'} sdk={fl.get('sdkVersion') or '-'} "
                                    f"sp={fl.get('securityPatch') or '-'} | {finfo}"
                                )
                            else:
                                print(f"      [CDN v{vid}] HTTP {fl.get('http')}")

        if not walk or next_type1_hop is None:
            break

        comp_map = {c.get("versionPackageType"): c.get("versionNumber") for c in next_type1_hop.get("components") or []}
        new_base = comp_map.get(2) or ""
        if not new_base or new_base == cur_base:
            break
        old_ver_short = cur_base.rsplit(" ", 1)[-1]
        new_ver_short = new_base.rsplit(" ", 1)[-1]
        if cur_fp and old_ver_short in cur_fp:
            cur_fp = cur_fp.replace(old_ver_short, new_ver_short, 1)
        cur_base = new_base
        cur_cust = comp_map.get(3) or cur_cust
        cur_preload = comp_map.get(4) or cur_preload
        report["finalState"] = {
            "base": cur_base,
            "cust": cur_cust,
            "preload": cur_preload,
            "patch": cur_patch,
        }

    return report


def cmd_check(args: argparse.Namespace) -> int:
    if args.from_adb:
        fill_args_from_adb(args)

    missing = [k for k in ("model", "cust", "base") if not getattr(args, k)]
    if missing:
        print(f"[!] Missing required arguments: {', '.join(missing)} (pass flags or --from-adb)", file=sys.stderr)
        return 2

    dev_cert, key_att, dev_id = resolve_pki(args)
    if not dev_cert or not key_att:
        print(
            f"[!] Warning: HnPKI not provided (set {ENV_DEVICE_CERT}/{ENV_KEY_ATTESTATION}/{ENV_DEVICE_ID} "
            "or place files in ./pki/); server usually returns HTTP 401.",
            file=sys.stderr,
        )

    report = run_check_query(
        model=args.model,
        cust=args.cust,
        vendor_country=args.vendor_country,
        base=args.base,
        cust_ver=args.cust_ver,
        preload_ver=args.preload_ver,
        patch=args.patch,
        cota_ver=args.cota_ver,
        board_id=args.board_id,
        fingerprint=args.fingerprint,
        action=args.action,
        walk=args.walk,
        max_hops=args.max_hops,
        fetch_filelists=args.filelist,
        dev_cert=dev_cert,
        key_att=key_att,
        device_id=dev_id,
        udid=args.udid,
        client_version=args.client_version or "170033100",
        client_name=args.client_name,
        software_platform=args.software_platform,
        platform_version=args.platform_version,
        gms_version=args.gms_version,
        os_str=args.os,
        language=args.language,
        d_version=args.d_version,
        proxy=args.proxy or None,
        user_agent=args.user_agent,
        timeout=args.timeout,
        verbose=True,
    )

    if args.json_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.json_out)), exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        print(f"\n[OK] Saved JSON report: {args.json_out}")

    if args.markdown_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.markdown_out)), exist_ok=True)
        with open(args.markdown_out, "w", encoding="utf-8") as f:
            f.write(render_check_markdown(report))
        print(f"[OK] Saved Markdown summary: {args.markdown_out}")

    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    """Scan nearby CDN versionIds to locate full packages (packageType=full)."""
    center = int(args.version_id)
    start_id = max(1, center - args.radius)
    end_id = center + args.radius
    ids = list(range(start_id, end_id + 1))
    probe_to = args.probe_timeout

    print(
        f"[*] Probing CDN versionIds v{start_id}..v{end_id} "
        f"(total={len(ids)}, workers={args.workers}, timeout={probe_to}s, filter={args.filter}) ..."
    )

    def worker(vid: int) -> dict[str, Any] | None:
        try:
            # Non-existent IDs are silently dropped by EdgeOne; fail fast with retries=0
            fl = fetch_filelist(
                vid, proxy=args.proxy, user_agent=args.user_agent, timeout=probe_to, retries=0
            )
        except Exception:
            return None
        if fl.get("http") != 200:
            return None
        if args.filter == "full" and fl.get("packageType") != "full":
            return None
        if args.inspect_version:
            try:
                fl["zipMeta"] = inspect_remote_zip_meta(
                    fl, proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout
                )
            except Exception as e:
                fl["zipMeta"] = {"error": str(e)}
        return fl

    hits: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        for res in ex.map(worker, ids):
            if res is not None:
                hits.append(res)

    if not hits:
        print("[i] No matching packages found in range.")
        return 0

    print(f"\nFound {len(hits)} matching package(s):\n")
    for fl in hits:
        vid = fl["versionId"]
        ptype = fl.get("packageType") or "-"
        psol = fl.get("packageSolution") or "-"
        sdk = fl.get("sdkVersion") or "-"
        sp = fl.get("securityPatch") or "-"
        zips = [f for f in fl.get("files") or [] if f["name"].endswith(".zip")]
        zdesc = ", ".join(f"{z['name']} ({human_size(z['size'])})" for z in zips) or "(no zip)"
        ver_str = ""
        if fl.get("zipMeta") and "VERSION.mbn" in fl["zipMeta"]:
            ver_str = f" | VERSION.mbn: {fl['zipMeta']['VERSION.mbn']}"
        print(f"  v{vid}  [{ptype:9s}/{psol:7s}] sdk={sdk:2s} sp={sp:10s} | {zdesc}{ver_str}")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(hits, f, indent=2, ensure_ascii=False)
        print(f"\n[OK] Saved probe results: {args.json_out}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    """Inspect a remote versionId or local ZIP for metadata and payload.bin partitions."""
    target = args.target
    if os.path.isfile(target):
        print(f"=== Local ZIP: {target} ({human_size(os.path.getsize(target))}) ===")
        with zipfile.ZipFile(target, "r") as zf:
            for name in ("VERSION.mbn", "SOFTWARE_VER.mbn", "payload_properties.txt", "META-INF/com/android/metadata"):
                if name in zf.namelist():
                    txt = zf.read(name).decode("utf-8", "ignore").strip()
                    print(f"[{name}]\n{txt}\n")
            if "payload.bin" in zf.namelist():
                info = zf.getinfo("payload.bin")
                with open(target, "rb") as rf:
                    rf.seek(info.header_offset)
                    fnl, exl = struct.unpack("<HH", rf.read(30)[26:30])
                    poff = info.header_offset + 30 + fnl + exl
                print(f"[payload.bin] zip_offset={poff}, size={info.file_size} ({human_size(info.file_size)})")
                if args.partitions:
                    with zf.open(info, "r") as pf:
                        hdr = pf.read(24)
                        _, mlen, _ = struct.unpack(">QQI", hdr[4:24])
                        mbytes = pf.read(mlen)
                    _print_payload_manifest(parse_payload_manifest(hdr + mbytes))
        return 0

    vid = target.lstrip("vV")
    if not vid.isdigit():
        print(f"[!] Target must be a local file path or numeric versionId: {target}", file=sys.stderr)
        return 2

    fl = fetch_filelist(vid, proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout)
    if fl.get("http") != 200:
        print(f"[!] Failed to fetch v{vid} filelist.xml: HTTP {fl.get('http')} {fl.get('error', '')}", file=sys.stderr)
        return 1

    print(f"=== Remote Package: v{vid} ===")
    print(f"  packageType     : {fl.get('packageType')}")
    print(f"  packageSolution : {fl.get('packageSolution')}")
    print(f"  sdkVersion      : {fl.get('sdkVersion')}")
    print(f"  securityPatch   : {fl.get('securityPatch')}")
    vab = fl.get("virtualAb") or {}
    if vab:
        print(
            f"  ForceCowCompress: {vab.get('forceCowCompress')} | "
            f"cowsize={vab.get('cowsize')} | compressCowSize={vab.get('compressCowSize')}"
        )
        print(
            f"  payloadOffset   : {vab.get('payloadOffset')} | "
            f"fileSize={vab.get('fileSize')} | metadataSize={vab.get('metadataSize')}"
        )
        print(f"  fileHash        : {vab.get('fileHash')}")
        print(f"  metadataHash    : {vab.get('metadataHash')}")
    for f in fl.get("files") or []:
        print(f"  File: {f['name']} ({human_size(f['size'])}) SHA-256={f['sha256']}")
        print(f"    URL: {f['download']}")

    zmeta = inspect_remote_zip_meta(fl, proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout)
    for k in ("VERSION.mbn", "SOFTWARE_VER.mbn", "payload_properties.txt"):
        if k in zmeta:
            print(f"\n[{k}]\n{zmeta[k]}")

    if args.partitions:
        zip_file = next((f for f in fl.get("files") or [] if f["name"].endswith(".zip")), None)
        if zip_file:
            entries = remote_zip_list_entries(
                zip_file["download"], zip_file["size"], proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout
            )
            pe = next((e for e in entries if e["name"] == "payload.bin"), None)
            if pe:
                poff = remote_zip_data_offset(
                    zip_file["download"], pe, proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout
                )
                meta_sz = int(vab.get("metadataSize") or "524288")
                st, buf = http_request(
                    zip_file["download"],
                    method="GET",
                    headers={"Range": f"bytes={poff}-{poff + max(meta_sz, 262144) + 1024}"},
                    proxy=args.proxy,
                    timeout=args.timeout,
                    user_agent=args.user_agent,
                )
                if st in (200, 206):
                    _print_payload_manifest(parse_payload_manifest(buf))
    return 0


def _print_payload_manifest(pm: dict[str, Any]) -> None:
    print(f"\n[payload.bin partitions] block_size={pm['block_size']}, VABC={pm['vabc']}")
    dyn_sum = 0
    for p in pm["partitions"]:
        tag = "DYN " if p["dynamic"] else "PHYS"
        if p["dynamic"]:
            dyn_sum += p["size"]
        op_types = sorted({o["type"] for o in p["ops"]})
        print(f"  [{tag}] {p['name']:22s} {p['size']:13,d} B ({human_size(p['size']):>10s}) ops={op_types}")
    print(f"  Total: {len(pm['partitions'])} partitions | Dynamic sum: {dyn_sum:,d} B ({human_size(dyn_sum)})")


def download_single_file(
    url: str,
    out_path: str,
    expected_sha256: str,
    expected_size: int,
    *,
    proxy: str | None = None,
    user_agent: str = DEFAULT_CDN_UA,
    connections: int = 16,
    downloader: str = "auto",
) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    exp = expected_sha256.upper().strip()

    if os.path.isfile(out_path):
        cur_sz = os.path.getsize(out_path)
        if expected_size and cur_sz == expected_size:
            print(f"[*] Existing file matches size, verifying SHA-256: {os.path.basename(out_path)} ...")
            got = sha256_file(out_path)
            if not exp or got == exp:
                print(f"[SKIP-OK] Verified: {got}")
                return
            print(f"[!] Checksum mismatch (got={got} exp={exp}); re-downloading")
            os.remove(out_path)

    tool = downloader
    if tool == "auto":
        if shutil.which("aria2c") and not (proxy and proxy.startswith("socks")):
            tool = "aria2c"
        elif shutil.which("curl"):
            tool = "curl"
        else:
            tool = "python"

    print(f"[*] Downloading via {tool}: {os.path.basename(out_path)} ({human_size(expected_size)})")
    if tool == "aria2c":
        cmd = [
            "aria2c",
            "-c",
            "-x", str(connections),
            "-s", str(connections),
            "-k", "2M",
            "--file-allocation=none",
            "--max-tries=5",
            "--retry-wait=2",
            "--summary-interval=5",
            "-U", user_agent,
            "-d", os.path.dirname(os.path.abspath(out_path)),
            "-o", os.path.basename(out_path),
        ]
        if proxy:
            cmd += ["--all-proxy", proxy]
        cmd.append(url)
        r = subprocess.run(cmd)
        if r.returncode != 0:
            raise RuntimeError(f"aria2c failed (exit={r.returncode})")
    elif tool == "curl":
        cmd = [
            "curl", "-fL", "-C", "-",
            "-A", user_agent,
            "--retry", "5", "--retry-delay", "2",
            "-o", out_path,
        ]
        if proxy:
            cmd += ["--proxy", proxy]
        cmd.append(url)
        r = subprocess.run(cmd)
        if r.returncode != 0:
            raise RuntimeError(f"curl failed (exit={r.returncode})")
    else:
        existing = os.path.getsize(out_path) if os.path.isfile(out_path) else 0
        hdrs = {"User-Agent": user_agent}
        mode = "wb"
        if existing > 0:
            hdrs["Range"] = f"bytes={existing}-"
            mode = "ab"
        handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers=hdrs)
        with opener.open(req, timeout=60) as resp, open(out_path, mode) as outf:
            done = existing if resp.status == 206 else 0
            if resp.status == 200 and existing > 0:
                outf.seek(0)
                outf.truncate(0)
            last_t = time.time()
            while True:
                buf = resp.read(1024 * 1024)
                if not buf:
                    break
                outf.write(buf)
                done += len(buf)
                now = time.time()
                if now - last_t >= 2.0:
                    pct = (done * 100.0 / expected_size) if expected_size else 0.0
                    print(f"    Progress: {human_size(done)} / {human_size(expected_size)} ({pct:.1f}%)", flush=True)
                    last_t = now

    if exp:
        print(f"[*] Verifying SHA-256: {os.path.basename(out_path)} ...")
        got = sha256_file(out_path)
        if got != exp:
            raise RuntimeError(f"SHA-256 mismatch! got={got}, expected={exp}")
        print(f"[OK] Verified: {got}")


def cmd_download(args: argparse.Namespace) -> int:
    vids: list[str] = []
    if args.ids:
        vids.extend(x.strip().lstrip("vV") for x in args.ids.split(",") if x.strip())

    if args.from_check:
        with open(args.from_check, "r", encoding="utf-8") as f:
            saved = json.load(f)
        chosen_hop = None
        for step in saved.get("hops") or []:
            for h in step.get("results") or []:
                if h.get("blVersionType") != 1:
                    continue
                if args.target:
                    if args.target in str(h.get("target") or ""):
                        chosen_hop = h
                        break
                else:
                    chosen_hop = h
            if chosen_hop and args.target:
                break
        if not chosen_hop:
            print(f"[!] No matching system hop ({args.target or 'latest'}) found in {args.from_check}", file=sys.stderr)
            return 1
        print(f"[*] Selected target from check report: {chosen_hop.get('target')}")
        for p in chosen_hop.get("updatePackages") or []:
            vid = str(p.get("versionId") or "")
            if vid and vid not in vids:
                vids.append(vid)

    if not vids:
        print("[!] Specify packages via --ids 960931,951710,929730 or --from-check <check.json>", file=sys.stderr)
        return 2

    os.makedirs(args.out_dir, exist_ok=True)
    manifest: list[dict[str, Any]] = []

    for vid in vids:
        fl = fetch_filelist(vid, proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout)
        if fl.get("http") != 200:
            print(f"[!] Failed to fetch v{vid} filelist.xml: HTTP {fl.get('http')}", file=sys.stderr)
            return 1
        if args.only_full and fl.get("packageType") != "full":
            print(
                f"[!] v{vid} has packageType={fl.get('packageType')!r}, not 'full'. "
                f"Run `probe {vid} --filter full --inspect-version` to locate the matching full ID.",
                file=sys.stderr,
            )
            return 1

        pkg_entry = {
            "versionId": vid,
            "packageType": fl.get("packageType"),
            "packageSolution": fl.get("packageSolution"),
            "sdkVersion": fl.get("sdkVersion"),
            "securityPatch": fl.get("securityPatch"),
            "virtualAb": fl.get("virtualAb"),
            "files": [],
        }

        for fitem in fl.get("files") or []:
            if not args.include_changelog and not fitem["name"].endswith(".zip"):
                continue
            dst_name = f"v{vid}_{fitem['name']}" if args.prefix_vid else fitem["name"]
            dst_path = os.path.join(args.out_dir, dst_name)
            download_single_file(
                fitem["download"],
                dst_path,
                fitem["sha256"],
                fitem["size"],
                proxy=args.proxy,
                user_agent=args.user_agent,
                connections=args.connections,
                downloader=args.downloader,
            )
            file_rec = dict(fitem)
            file_rec["localPath"] = os.path.abspath(dst_path)
            if dst_path.endswith(".zip"):
                try:
                    with zipfile.ZipFile(dst_path, "r") as zf:
                        if "VERSION.mbn" in zf.namelist():
                            file_rec["versionMbn"] = zf.read("VERSION.mbn").decode("utf-8", "ignore").strip()
                        if "payload_properties.txt" in zf.namelist():
                            file_rec["payloadProperties"] = zf.read("payload_properties.txt").decode("utf-8", "ignore").strip()
                except Exception:
                    pass
            pkg_entry["files"].append(file_rec)
        manifest.append(pkg_entry)

    manifest_path = os.path.join(args.out_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    print(f"\n[OK] All downloads verified. Manifest written to: {manifest_path}")
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    """Extract partitions from local ZIP or remote versionId via HTTP Range (supports op=8 REPLACE_XZ)."""
    want = None if args.all else {x.strip() for x in args.parts.split(",") if x.strip()}
    if not args.all and not want:
        print("[!] Specify --parts boot,init_boot,vbmeta or --all", file=sys.stderr)
        return 2

    os.makedirs(args.out_dir, exist_ok=True)
    src = args.source

    if os.path.isfile(src):
        with zipfile.ZipFile(src, "r") as zf:
            info = zf.getinfo("payload.bin")
            with open(src, "rb") as rf:
                rf.seek(info.header_offset)
                fnl, exl = struct.unpack("<HH", rf.read(30)[26:30])
                poff = info.header_offset + 30 + fnl + exl
                rf.seek(poff)
                hdr = rf.read(24)
                _, mlen, _ = struct.unpack(">QQI", hdr[4:24])
                pm = parse_payload_manifest(hdr + rf.read(mlen))
                bs = pm["block_size"]
                dbase = poff + pm["data_offset"]

                for p in pm["partitions"]:
                    if want is not None and p["name"] not in want:
                        continue
                    out_p = os.path.join(args.out_dir, f"{p['name']}.img")
                    print(f"[*] Extracting {p['name']}.img ({human_size(p['size'])}) ...")
                    with open(out_p, "wb") as of:
                        of.truncate(p["size"])
                        for op in p["ops"]:
                            if op["type"] == 6:  # ZERO
                                continue
                            rf.seek(dbase + op["data_offset"])
                            dec = _decompress_honor_op(op["type"], rf.read(op["data_length"]))
                            cp = 0
                            for sb, nb in op["dst_extents"]:
                                of.seek(sb * bs)
                                of.write(dec[cp : cp + nb * bs])
                                cp += nb * bs
                    got = sha256_file(out_p).lower()
                    ok = (not p["sha256"]) or (got == p["sha256"].lower())
                    status = "SHA-256 OK" if ok else f"SHA-256 MISMATCH (got={got} exp={p['sha256']})"
                    print(f"    -> {out_p} [{status}]")
                    if not ok:
                        return 1
        return 0

    # Remote Range extraction for individual partitions without downloading full ZIP
    vid = src.lstrip("vV")
    if not vid.isdigit():
        print(f"[!] Source must be a local ZIP path or numeric versionId: {src}", file=sys.stderr)
        return 2
    if args.all:
        print("[!] Remote mode requires explicit --parts; download the ZIP locally to use --all.", file=sys.stderr)
        return 2

    fl = fetch_filelist(vid, proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout)
    zip_file = next((f for f in fl.get("files") or [] if f["name"].endswith(".zip")), None)
    if fl.get("http") != 200 or not zip_file:
        print(f"[!] Failed to resolve ZIP URL for v{vid}", file=sys.stderr)
        return 1
    url = zip_file["download"]
    entries = remote_zip_list_entries(url, zip_file["size"], proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout)
    pe = next((e for e in entries if e["name"] == "payload.bin"), None)
    if not pe:
        print("[!] Remote ZIP does not contain payload.bin", file=sys.stderr)
        return 1
    poff = remote_zip_data_offset(url, pe, proxy=args.proxy, user_agent=args.user_agent, timeout=args.timeout)
    meta_sz = int((fl.get("virtualAb") or {}).get("metadataSize") or "524288")
    st, mbuf = http_request(
        url,
        method="GET",
        headers={"Range": f"bytes={poff}-{poff + max(meta_sz, 262144) + 1024}"},
        proxy=args.proxy,
        timeout=args.timeout,
        user_agent=args.user_agent,
    )
    if st not in (200, 206):
        print(f"[!] Failed to fetch payload manifest (HTTP {st})", file=sys.stderr)
        return 1
    pm = parse_payload_manifest(mbuf)
    bs = pm["block_size"]
    dbase = poff + pm["data_offset"]

    for p in pm["partitions"]:
        if want is not None and p["name"] not in want:
            continue
        data_ops = [o for o in p["ops"] if o["type"] != 6]
        out_p = os.path.join(args.out_dir, f"{p['name']}.img")
        if not data_ops:
            with open(out_p, "wb") as of:
                of.truncate(p["size"])
            print(f"[OK] {p['name']}.img (all-zero image)")
            continue
        min_off = min(o["data_offset"] for o in data_ops)
        max_end = max(o["data_offset"] + o["data_length"] for o in data_ops)
        span = max_end - min_off
        print(f"[*] Fetching {p['name']} via Range ({human_size(span)} compressed -> {human_size(p['size'])} raw) ...")
        st, blob = http_request(
            url,
            method="GET",
            headers={"Range": f"bytes={dbase + min_off}-{dbase + max_end - 1}"},
            proxy=args.proxy,
            timeout=max(args.timeout, 120),
            user_agent=args.user_agent,
        )
        if st not in (200, 206):
            print(f"[!] Remote Range fetch failed for {p['name']} (HTTP {st})", file=sys.stderr)
            return 1
        with open(out_p, "wb") as of:
            of.truncate(p["size"])
            for op in data_ops:
                rel_off = op["data_offset"] - min_off
                dec = _decompress_honor_op(op["type"], blob[rel_off : rel_off + op["data_length"]])
                cp = 0
                for sb, nb in op["dst_extents"]:
                    of.seek(sb * bs)
                    of.write(dec[cp : cp + nb * bs])
                    cp += nb * bs
        got = sha256_file(out_p).lower()
        ok = (not p["sha256"]) or (got == p["sha256"].lower())
        status = "SHA-256 OK" if ok else f"SHA-256 MISMATCH (got={got} exp={p['sha256']})"
        print(f"    -> {out_p} [{status}]")
        if not ok:
            return 1
    return 0


# ==============================================================================
# CLI Entrypoint
# ==============================================================================

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="honor_fw_dl.py",
        description="Honor official full firmware query, probe, download, and payload extraction CLI.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--proxy",
        default=os.environ.get("HONOR_PROXY", ""),
        help="Optional proxy URL (or set HONOR_PROXY env), e.g. http://127.0.0.1:7890 or socks5://127.0.0.1:1080",
    )
    p.add_argument("--user-agent", default=DEFAULT_CDN_UA, help="User-Agent for CDN requests")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="HTTP request timeout in seconds (default: 30)")

    sub = p.add_subparsers(dest="command", required=True)

    # 1. extract-pki
    sp_pki = sub.add_parser("extract-pki", help="Extract HnPKI certs (IDs 2601/2603) from oeminfo.img or rooted ADB")
    sp_pki.add_argument("oeminfo", nargs="?", default="", help="Path to local oeminfo.img")
    sp_pki.add_argument("--from-adb", action="store_true", help="Read /dev/block/by-name/oeminfo directly via adb su")
    sp_pki.add_argument("-o", "--out-dir", default=os.path.join(SCRIPT_DIR, "pki"), help="Output directory (default: ./pki)")
    sp_pki.set_defaults(func=cmd_extract_pki)

    # 2. check
    sp_chk = sub.add_parser("check", help="Query HnOUC upgrade chain (--walk) or full recovery set (--action recovery)")
    sp_chk.add_argument("--from-adb", action="store_true", help="Populate model/version/serial from connected ADB device")
    sp_chk.add_argument("--model", default="", help="Device model, e.g. MTN-AN80 or MTN-N21")
    sp_chk.add_argument("--cust", default="", help="Region C-version, e.g. C00, C636, C185, C431")
    sp_chk.add_argument("--vendor-country", default="", help="Vendor/country pair, e.g. all/cn or def/spcseas")
    sp_chk.add_argument("--base", default="", help="Base version string, e.g. 'MTN-LGRP7-CHN 10.0.0.175'")
    sp_chk.add_argument("--cust-ver", default="", help="Cust version string, e.g. 'MTN-AN80-CUST 10.0.0.157(C00)'")
    sp_chk.add_argument("--preload-ver", default="", help="Preload version string, e.g. 'MTN-AN80-PRELOAD 9.0.0.1(C00R103)'")
    sp_chk.add_argument("--patch", default="patch00", help="Patch version (default: patch00)")
    sp_chk.add_argument("--cota-ver", default="", help="Optional COTA version")
    sp_chk.add_argument("--board-id", default="8907", help="Board ID (default: 8907)")
    sp_chk.add_argument("--device-id", default="", help="Device serial number (optional placeholder accepted)")
    sp_chk.add_argument("--udid", default="", help="Optional device UDID")
    sp_chk.add_argument("--fingerprint", default="", help="Optional ro.build.fingerprint")
    sp_chk.add_argument("--action", default="upgrade", choices=["upgrade", "recovery", "patchCheck"], help="Query mode (default: upgrade)")
    sp_chk.add_argument("--walk", action="store_true", help="Follow upgrade hops until the latest build")
    sp_chk.add_argument("--max-hops", type=int, default=12, help="Maximum hops for --walk (default: 12)")
    sp_chk.add_argument("--filelist", action="store_true", help="Fetch CDN filelist.xml for every returned versionId")
    sp_chk.add_argument("--pki-dir", default="", help="Directory containing device_certificate.txt and key_attestation.txt")
    sp_chk.add_argument("--device-certificate", default="", help="Path to device_certificate.txt (overrides env)")
    sp_chk.add_argument("--key-attestation", default="", help="Path to key_attestation.txt (overrides env)")
    sp_chk.add_argument("--client-version", default="170033100", help="HnOUC clientVersion (default: 170033100)")
    sp_chk.add_argument("--client-name", default="17.0.33.100", help="HnOUC clientName")
    sp_chk.add_argument("--software-platform", default="MagicOS_10.0.0")
    sp_chk.add_argument("--platform-version", default="10.0.0")
    sp_chk.add_argument("--gms-version", default="")
    sp_chk.add_argument("--os", default="Android 16")
    sp_chk.add_argument("--language", default="en-us")
    sp_chk.add_argument("--d-version", default="D000")
    sp_chk.add_argument("--json-out", default="", help="Write JSON report to file")
    sp_chk.add_argument("--markdown-out", default="", help="Write Markdown table report to file (for CI summaries)")
    sp_chk.set_defaults(func=cmd_check)

    # 3. probe
    sp_prb = sub.add_parser("probe", help="Scan nearby versionIds to find matching packageType=full packages")
    sp_prb.add_argument("version_id", type=int, help="Center versionId (e.g. an incremental hop versionId)")
    sp_prb.add_argument("--radius", type=int, default=15, help="Scan +/- radius around version_id (default: 15)")
    sp_prb.add_argument("--filter", choices=["full", "all"], default="full", help="Show only full packages or all (default: full)")
    sp_prb.add_argument("--inspect-version", action="store_true", help="Read VERSION.mbn from each matched remote ZIP via Range")
    sp_prb.add_argument("--workers", type=int, default=6, help="Concurrent worker threads (default: 6)")
    sp_prb.add_argument("--probe-timeout", type=int, default=4, help="Per-ID timeout in seconds (default: 4)")
    sp_prb.add_argument("--json-out", default="", help="Write JSON results to file")
    sp_prb.set_defaults(func=cmd_probe)

    # 4. inspect
    sp_ins = sub.add_parser("inspect", help="Inspect remote versionId or local ZIP metadata and payload.bin partitions")
    sp_ins.add_argument("target", help="Remote numeric versionId (e.g. 960931) or local ZIP path")
    sp_ins.add_argument("--partitions", action="store_true", help="Parse payload.bin and list all partitions & VABC config")
    sp_ins.set_defaults(func=cmd_inspect)

    # 5. download
    sp_dl = sub.add_parser("download", help="Resumable multi-connection download with SHA-256 verification")
    sp_dl.add_argument("--ids", default="", help="Comma-separated versionIds, e.g. 960931,951710,929730")
    sp_dl.add_argument("--from-check", default="", help="Read package IDs from a JSON file created by `check`")
    sp_dl.add_argument("--target", default="", help="Filter target version substring when using --from-check")
    sp_dl.add_argument("-o", "--out-dir", default="./downloads", help="Output directory (default: ./downloads)")
    sp_dl.add_argument("--only-full", action="store_true", help="Abort if any package is not packageType=full")
    sp_dl.add_argument("--prefix-vid", action="store_true", help="Prefix saved filenames with v<ID>_")
    sp_dl.add_argument("--include-changelog", action="store_true", help="Also download non-ZIP files such as changelog.xml")
    sp_dl.add_argument("-x", "--connections", type=int, default=16, help="aria2c parallel connections (default: 16)")
    sp_dl.add_argument("--downloader", choices=["auto", "aria2c", "curl", "python"], default="auto", help="Download backend (default: auto)")
    sp_dl.set_defaults(func=cmd_download)

    # 6. extract
    sp_ext = sub.add_parser("extract", help="Extract partitions from local ZIP or remote versionId (supports op=8 REPLACE_XZ)")
    sp_ext.add_argument("source", help="Local update_full_*.zip path or remote numeric versionId")
    sp_ext.add_argument("--parts", default="", help="Comma-separated partition names, e.g. boot,init_boot,vbmeta,modem")
    sp_ext.add_argument("--all", action="store_true", help="Extract all partitions (local ZIP only)")
    sp_ext.add_argument("-o", "--out-dir", default="./extracted", help="Output directory (default: ./extracted)")
    sp_ext.set_defaults(func=cmd_extract)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n[!] Interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[!] Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
