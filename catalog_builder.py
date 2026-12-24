#!/usr/bin/env python3
"""
Hybrid Honor Full Firmware Catalog Builder.

Combines three sources into a single static catalog for GitHub Pages and Markdown:
  1. KHwang9883/MobileModels (honor_cn.md + honor_global_en.md) for CN/EN marketing names
  2. Curated & self-advancing seeds (data/seeds.json) queried via Honor HnOUC API (requires HnPKI)
  3. Polite, checkpointed PKI-free CDN incremental scan (update.hihonorcdn.com) with Range VERSION.mbn
  4. Auto-Seed Promotion: promotes newly discovered complete CDN (base + cust + preload) trios
     into data/seeds.json after validating against HnOUC API.

Pure Python 3 standard library. Imports network/parsing primitives from honor_fw_dl.py.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import random
import re
import sys
import time
from typing import Any

import honor_fw_dl as h

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))

MOBILE_MODELS_CN_URL = (
    "https://raw.githubusercontent.com/KHwang9883/MobileModels/master/brands/honor_cn.md"
)
MOBILE_MODELS_GLOBAL_URL = (
    "https://raw.githubusercontent.com/KHwang9883/MobileModels/master/brands/honor_global_en.md"
)

# Headings in honor_cn.md that correspond to non-phone/non-tablet accessories
CN_SKIP_HEADING_KEYWORDS = (
    "笔记本",
    "智慧屏",
    "穿戴",
    "手表",
    "手环",
    "耳机",
    "音箱",
    "路由",
    "配件",
    "电视",
)

# Human-readable CUST region labels (C00 China, C430/C431/C432 Europe, C901 consolidated global, etc.)
REGION_LABELS: dict[str, str] = {
    "C00": "China",
    "C02": "Europe (Vodafone)",
    "C10": "Russia",
    "C21": "Telefonica / O2",
    "C40": "Czech Republic (Telefonica / O2)",
    "C55": "Italy (TIM)",
    "C86": "Spain (Yoigo)",
    "C112": "Latin America",
    "C121": "Türkiye",
    "C123": "Switzerland",
    "C150": "Telekom",
    "C151": "India",
    "C170": "Global (CIS)",
    "C185": "Middle East / Africa",
    "C209": "Asia (Pacific)",
    "C249": "Serbia (Telekom)",
    "C430": "Europe",
    "C431": "Europe",
    "C432": "Europe",
    "C433": "Global",
    "C470": "Asia (Pacific)",
    "C601": "Latin America",
    "C605": "Colombia / Latin America",
    "C636": "Asia (Pacific)",
    "C637": "Spain",
    "C675": "India",
    "C900": "Global (Free International)",
    "C901": "Global (Consolidated)",
}

NON_CONSOLIDATED_REGIONS = {"C00", "C430", "C431", "C432"}


def format_region_label(code: str) -> str:
    c = (code or "").upper().strip()
    if not c:
        return "-"
    name = REGION_LABELS.get(c)
    return f"{name} ({c})" if name else c


# Regex patterns for parsing VERSION.mbn and zip filenames
RE_BASE_MBN = re.compile(r"^([A-Z0-9]{3,5})-LGRP\d+-(CHN|OVS)\s+(.+)$")
RE_CUST_MBN = re.compile(r"^([A-Z0-9]{3,5}-[A-Z0-9]+)-CUST\s+([^(]+)\((C\d+)\)$")
RE_PRELOAD_MBN = re.compile(r"^([A-Z0-9]{3,5}-[A-Z0-9]+)-PRELOAD\s+([^(]+)\((C\d+)R\d+\)$")
RE_ZIP_MODEL_VC = re.compile(
    r"^update_full_(?:cust|preload)_([A-Z0-9]{3,5}-[A-Z0-9]+)_([a-z0-9]+)_([a-z0-9]+)(?:_R\d+)?\.zip$",
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: str, default: Any) -> Any:
    if not os.path.isfile(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")


# ==============================================================================
# Stage 1: KHwang9883/MobileModels Name Dictionary
# ==============================================================================

def parse_mobile_models_markdown(text: str, lang: str) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    """
    Parse MobileModels honor_cn.md or honor_global_en.md into:
      - exact_map: {model_code: {"names": [...], "codename": str}}
      - prefix_map: {3_letter_prefix: [marketing_names...]}
    """
    exact_map: dict[str, dict[str, Any]] = {}
    prefix_map: dict[str, list[str]] = {}

    skip_section = False
    current_codename = ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("## "):
            heading = line[3:].strip()
            if lang == "cn":
                skip_section = any(k in heading for k in CN_SKIP_HEADING_KEYWORDS)
            else:
                # Skip legacy Huawei-era sub-brand section if needed? Keep all Honor phones, skip non-phone if any
                skip_section = False
            current_codename = ""
            continue

        if skip_section:
            continue

        # Bold family heading with optional codename, e.g. **HONOR X9d (`Martin`):**
        m_fam = re.match(r"^\*\*(.+?)\*\*:?$", line)
        if m_fam:
            m_cn = re.search(r"\(`([^`]+)`\)", m_fam.group(1))
            current_codename = m_cn.group(1).strip() if m_cn else ""
            continue

        # Model line: one or more backticked codes followed by ": Name"
        if line.startswith("`") and ":" in line:
            left, right = line.split(":", 1)
            codes = re.findall(r"`([A-Za-z0-9]{3,6}-[A-Za-z0-9]{2,8})`", left)
            name = right.strip()
            if not codes or not name:
                continue
            for code in codes:
                ucode = code.upper()
                entry = exact_map.setdefault(ucode, {"names": [], "codename": current_codename})
                if name not in entry["names"]:
                    entry["names"].append(name)
                if current_codename and not entry["codename"]:
                    entry["codename"] = current_codename

                prefix = ucode.split("-", 1)[0]
                if len(prefix) == 3 and prefix.isalpha():
                    # Store clean base marketing name (strip storage variant suffix like "(12GB+512GB)")
                    clean_name = re.sub(r"\s*\(\d+GB\+\d+(?:GB|TB)\)$", "", name).strip()
                    plist = prefix_map.setdefault(prefix, [])
                    if clean_name and clean_name not in plist:
                        plist.append(clean_name)

    return exact_map, prefix_map


def fetch_mobile_models(
    cache_path: str,
    *,
    proxy: str | None = None,
    timeout: int = 20,
    offline: bool = False,
) -> dict[str, Any]:
    """Fetch and parse MobileModels CN + Global lists, with cache fallback."""
    if offline and os.path.isfile(cache_path):
        return load_json(cache_path, {"exact": {}, "prefix": {}})

    cn_text = ""
    en_text = ""
    fetched_ok = True
    try:
        st_cn, raw_cn = h.http_request(MOBILE_MODELS_CN_URL, proxy=proxy, timeout=timeout, retries=2)
        st_en, raw_en = h.http_request(MOBILE_MODELS_GLOBAL_URL, proxy=proxy, timeout=timeout, retries=2)
        if st_cn == 200 and st_en == 200:
            cn_text = raw_cn.decode("utf-8", errors="ignore")
            en_text = raw_en.decode("utf-8", errors="ignore")
        else:
            fetched_ok = False
    except Exception as exc:
        print(f"[!] Warning: failed to fetch MobileModels ({exc}); using cache if present", file=sys.stderr)
        fetched_ok = False

    if not fetched_ok:
        if os.path.isfile(cache_path):
            return load_json(cache_path, {"exact": {}, "prefix": {}})
        return {"exact": {}, "prefix": {}, "fetchedAt": ""}

    cn_exact, cn_prefix = parse_mobile_models_markdown(cn_text, "cn")
    en_exact, en_prefix = parse_mobile_models_markdown(en_text, "en")

    merged_exact: dict[str, dict[str, Any]] = {}
    for code in sorted(set(cn_exact) | set(en_exact)):
        ce = cn_exact.get(code) or {}
        ee = en_exact.get(code) or {}
        merged_exact[code] = {
            "cn": ce.get("names") or [],
            "en": ee.get("names") or [],
            "codename": ce.get("codename") or ee.get("codename") or "",
        }

    merged_prefix: dict[str, dict[str, list[str]]] = {}
    for pref in sorted(set(cn_prefix) | set(en_prefix)):
        merged_prefix[pref] = {
            "cn": cn_prefix.get(pref) or [],
            "en": en_prefix.get(pref) or [],
        }

    db = {
        "fetchedAt": utc_now_iso(),
        "exactCount": len(merged_exact),
        "prefixCount": len(merged_prefix),
        "exact": merged_exact,
        "prefix": merged_prefix,
    }
    save_json(cache_path, db)
    print(f"[OK] MobileModels dictionary loaded: {len(merged_exact)} exact models, {len(merged_prefix)} 3-letter prefixes")
    return db


def lookup_device_names(models_db: dict[str, Any], model_code: str = "", prefix: str = "") -> dict[str, Any]:
    """Resolve CN & EN marketing names + codename from exact model code or 3-letter prefix."""
    exact = models_db.get("exact") or {}
    pref_map = models_db.get("prefix") or {}

    ucode = model_code.upper().strip()
    upref = (prefix or (ucode.split("-", 1)[0] if "-" in ucode else "")).upper().strip()

    cn_names: list[str] = []
    en_names: list[str] = []
    codename = ""

    if ucode and ucode in exact:
        cn_names.extend(exact[ucode].get("cn") or [])
        en_names.extend(exact[ucode].get("en") or [])
        codename = exact[ucode].get("codename") or ""

    if upref and upref in pref_map:
        for n in pref_map[upref].get("cn") or []:
            if n not in cn_names:
                cn_names.append(n)
        for n in pref_map[upref].get("en") or []:
            if n not in en_names:
                en_names.append(n)

    return {
        "cn": cn_names[:4],
        "en": en_names[:4],
        "codename": codename,
    }


# ==============================================================================
# Stage 2: Authoritative Seeded HnOUC Tracker (with Self-Advancing Seeds)
# ==============================================================================

def is_complete_trio(bundle: dict[str, Any]) -> bool:
    """Return True iff the bundle has a complete 3-package full set (base + cust + preload)."""
    pkgs = bundle.get("packages") or []
    valid_roles = {
        p.get("role")
        for p in pkgs
        if p.get("url") and str(p.get("fileName") or "").endswith(".zip")
    }
    return {"base", "cust", "preload"}.issubset(valid_roles)


def _build_bundle_from_hop(
    seed: dict[str, Any],
    hop: dict[str, Any],
    filelists: dict[str, dict[str, Any]],
    models_db: dict[str, Any],
) -> dict[str, Any] | None:
    target = str(hop.get("target") or "").strip()
    if not target:
        return None
    model = seed["model"]
    prefix = model.split("-", 1)[0].upper()
    region = seed["cust"].upper()
    vc = seed["vendorCountry"]

    comp_by_type = {c.get("versionPackageType"): c for c in hop.get("components") or []}
    packages = []
    sdk_version = ""
    security_patch = ""

    for pkg in hop.get("updatePackages") or []:
        vid = str(pkg.get("versionId") or "")
        ptype_id = pkg.get("versionPackageType")
        role = h.PACKAGE_TYPE_NAMES.get(ptype_id, str(ptype_id))
        if role not in ("base", "cust", "preload"):
            continue
        fl = filelists.get(vid) or {}
        if fl.get("packageType") and fl.get("packageType") != "full":
            return None
        comp = comp_by_type.get(ptype_id) or {}
        if fl.get("sdkVersion") and not sdk_version:
            sdk_version = fl["sdkVersion"]
        if fl.get("securityPatch") and not security_patch:
            security_patch = fl["securityPatch"]

        zip_f = next((f for f in fl.get("files") or [] if f["name"].endswith(".zip")), None)
        if not zip_f:
            return None
        packages.append({
            "role": role,
            "versionId": vid,
            "versionNumber": comp.get("versionNumber") or "",
            "fileName": zip_f["name"],
            "size": zip_f["size"],
            "sha256": zip_f["sha256"],
            "url": zip_f["download"],
        })

    role_order = {"base": 0, "cust": 1, "preload": 2}
    packages.sort(key=lambda p: (role_order.get(p.get("role", ""), 9), str(p.get("versionId", ""))))

    bundle = {
        "id": f"{model}|{region}|{target}",
        "model": model,
        "prefix": prefix,
        "names": lookup_device_names(models_db, model, prefix),
        "region": region,
        "vendorCountry": vc,
        "version": target,
        "sdkVersion": sdk_version,
        "securityPatch": security_patch,
        "updatedAt": utc_now_iso(),
        "packages": packages,
    }
    return bundle if is_complete_trio(bundle) else None


def _seed_key(seed: dict[str, Any]) -> tuple[str, str, str]:
    return (seed["model"].upper(), seed["cust"].upper(), seed["vendorCountry"].lower())


def sync_seeded_models(
    seeds: list[dict[str, Any]],
    existing_bundles: dict[str, dict[str, Any]],
    models_db: dict[str, Any],
    *,
    dev_cert: str,
    key_att: str,
    device_id: str,
    proxy: str | None = None,
    timeout: int = 30,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, int]]:
    """Query all configured seeds via HnOUC (recovery + upgrade walk) and advance seeds."""
    stats = {"seedsChecked": 0, "bundlesAddedOrUpdated": 0, "seedsAdvanced": 0, "cdnBlocked": 0, "errors": 0}
    if not dev_cert or not key_att or not device_id:
        print("[i] Skipping Stage 2 (seeded HnOUC check): HnPKI credentials not configured.")
        return seeds, existing_bundles, stats

    def _count_cdn_blocks(filelists: dict[str, dict[str, Any]]) -> None:
        for fl in (filelists or {}).values():
            if fl.get("http") in (403, 429, 514, 567):
                stats["cdnBlocked"] += 1

    updated_seeds: list[dict[str, Any]] = []
    for seed in seeds:
        s = dict(seed)
        stats["seedsChecked"] += 1
        label = f"{s['model']} ({s['cust']} / {s['vendorCountry']})"
        print(f"\n[*] Checking seed: {label} from {s['base']}")

        # 1) Full recovery query from seed
        try:
            rec_rep = h.run_check_query(
                model=s["model"],
                cust=s["cust"],
                vendor_country=s["vendorCountry"],
                base=s["base"],
                cust_ver=s["custVer"],
                preload_ver=s["preloadVer"],
                patch=s.get("patch") or "patch00",
                board_id=s.get("boardId") or "",
                action="recovery",
                walk=False,
                fetch_filelists=True,
                dev_cert=dev_cert,
                key_att=key_att,
                device_id=device_id,
                client_version=s.get("clientVersion") or "170033100",
                proxy=proxy,
                timeout=timeout,
                verbose=False,
            )
            _count_cdn_blocks(rec_rep.get("filelists") or {})
            for step in rec_rep.get("hops") or []:
                if step.get("http") != 200:
                    stats["errors"] += 1
                    print(f"    [!] recovery HTTP {step.get('http')} err={step.get('errCode')}")
                for hop in step.get("results") or []:
                    bundle = _build_bundle_from_hop(s, hop, rec_rep["filelists"], models_db)
                    if bundle:
                        existing_bundles[bundle["id"]] = bundle
                        stats["bundlesAddedOrUpdated"] += 1
                        print(f"    [recovery] {bundle['version']} ({len(bundle['packages'])} pkgs)")
        except Exception as exc:
            stats["errors"] += 1
            print(f"    [!] recovery failed: {exc}", file=sys.stderr)

        # 2) Upgrade walk to discover latest version + hotpatches + advance seed
        try:
            walk_rep = h.run_check_query(
                model=s["model"],
                cust=s["cust"],
                vendor_country=s["vendorCountry"],
                base=s["base"],
                cust_ver=s["custVer"],
                preload_ver=s["preloadVer"],
                patch=s.get("patch") or "patch00",
                board_id=s.get("boardId") or "",
                action="upgrade",
                walk=True,
                max_hops=10,
                fetch_filelists=True,
                dev_cert=dev_cert,
                key_att=key_att,
                device_id=device_id,
                client_version=s.get("clientVersion") or "170033100",
                proxy=proxy,
                timeout=timeout,
                verbose=False,
            )
            _count_cdn_blocks(walk_rep.get("filelists") or {})
            last_prev_state = None
            for step in walk_rep.get("hops") or []:
                for hop in step.get("results") or []:
                    # Record full firmware bundles only (skip small incremental deltas and hotpatches)
                    fls = walk_rep["filelists"]
                    pkg_types = [
                        (fls.get(str(p.get("versionId") or "")) or {}).get("packageType")
                        for p in hop.get("updatePackages") or []
                    ]
                    is_full_bundle = (
                        hop.get("blVersionType") == 1
                        and bool(pkg_types)
                        and all(t == "full" for t in pkg_types)
                    )
                    if is_full_bundle:
                        bundle = _build_bundle_from_hop(s, hop, fls, models_db)
                        if bundle:
                            existing_bundles[bundle["id"]] = bundle
                            stats["bundlesAddedOrUpdated"] += 1
                    if hop.get("blVersionType") == 1:
                        last_prev_state = step["from"]

            # Keep seed at the penultimate hop (or current) so recovery always returns the latest full bundle!
            # Advancing to the very latest build causes recovery/upgrade to return "no update" until a newer build ships.
            final_state = walk_rep.get("finalState") or {}
            if last_prev_state and last_prev_state.get("base") and last_prev_state["base"] != s["base"]:
                s["base"] = last_prev_state["base"]
                s["custVer"] = last_prev_state["cust"]
                s["preloadVer"] = last_prev_state["preload"]
                s["latestKnown"] = final_state.get("base") or s["base"]
                stats["seedsAdvanced"] += 1
                print(f"    [seed advanced] base -> {s['base']} (latest known: {s['latestKnown']})")
            elif final_state.get("base") and final_state["base"] != s["base"]:
                s["latestKnown"] = final_state["base"]
                print(f"    [latest known] {s['latestKnown']}")

            # Also try recovery from the advanced state if different, to catch newer recovery packages
            if final_state.get("base") and final_state["base"] != seed["base"]:
                rec2 = h.run_check_query(
                    model=s["model"],
                    cust=s["cust"],
                    vendor_country=s["vendorCountry"],
                    base=s["base"],
                    cust_ver=s["custVer"],
                    preload_ver=s["preloadVer"],
                    patch=s.get("patch") or "patch00",
                    board_id=s.get("boardId") or "",
                    action="recovery",
                    walk=False,
                    fetch_filelists=True,
                    dev_cert=dev_cert,
                    key_att=key_att,
                    device_id=device_id,
                    client_version=s.get("clientVersion") or "170033100",
                    proxy=proxy,
                    timeout=timeout,
                    verbose=False,
                )
                _count_cdn_blocks(rec2.get("filelists") or {})
                for step in rec2.get("hops") or []:
                    for hop in step.get("results") or []:
                        bundle = _build_bundle_from_hop(s, hop, rec2["filelists"], models_db)
                        if bundle:
                            existing_bundles[bundle["id"]] = bundle
                            stats["bundlesAddedOrUpdated"] += 1
                            print(f"    [recovery@advanced] {bundle['version']} ({len(bundle['packages'])} pkgs)")

        except Exception as exc:
            stats["errors"] += 1
            print(f"    [!] upgrade walk failed: {exc}", file=sys.stderr)

        s["lastCheckedAt"] = utc_now_iso()
        updated_seeds.append(s)

    return updated_seeds, existing_bundles, stats


# ==============================================================================
# Stage 3: Polite PKI-Free Incremental CDN Scanner
# ==============================================================================

def parse_cdn_package_metadata(
    fl: dict[str, Any],
    zmeta: dict[str, str],
    models_db: dict[str, Any],
) -> dict[str, Any] | None:
    """Turn a full CDN filelist + Range VERSION.mbn into a normalized catalog package record."""
    zip_f = next((f for f in fl.get("files") or [] if f["name"].endswith(".zip")), None)
    if not zip_f:
        return None

    version_mbn = (zmeta.get("VERSION.mbn") or "").splitlines()[0].strip() if zmeta.get("VERSION.mbn") else ""
    sw_ver_mbn = (zmeta.get("SOFTWARE_VER.mbn") or "").splitlines()[0].strip() if zmeta.get("SOFTWARE_VER.mbn") else ""
    fname = zip_f["name"]
    role = fl.get("packageSolution") or ""

    prefix = ""
    model_code = ""
    region_tag = ""
    vendor_country = ""

    m_base = RE_BASE_MBN.match(version_mbn)
    m_cust = RE_CUST_MBN.match(version_mbn)
    m_pre = RE_PRELOAD_MBN.match(version_mbn)
    m_fn = RE_ZIP_MODEL_VC.match(fname)

    if m_base:
        prefix = m_base.group(1)
        region_tag = m_base.group(2)  # CHN or OVS
        role = role or "base"
    elif m_cust:
        model_code = m_cust.group(1)
        prefix = model_code.split("-", 1)[0]
        region_tag = m_cust.group(3)  # e.g. C00 / C636 / C901
        role = role or "cust"
    elif m_pre:
        model_code = m_pre.group(1)
        prefix = model_code.split("-", 1)[0]
        region_tag = m_pre.group(3)
        role = role or "preload"
    elif version_mbn:
        # Generic fallback: extract leading 3-letter prefix if present
        m_p = re.match(r"^([A-Z0-9]{3,5})[-_]", version_mbn)
        if m_p:
            prefix = m_p.group(1)

    if m_fn:
        model_code = model_code or m_fn.group(1).upper()
        prefix = prefix or model_code.split("-", 1)[0]
        vendor_country = f"{m_fn.group(2).lower()}/{m_fn.group(3).lower()}"

    vab = fl.get("virtualAb") or {}
    return {
        "versionId": str(fl["versionId"]),
        "prefix": prefix,
        "model": model_code,
        "names": lookup_device_names(models_db, model_code, prefix),
        "role": role or "unknown",
        "packageType": fl.get("packageType") or "full",
        "versionMbn": version_mbn,
        "softwareVerMbn": sw_ver_mbn,
        "regionTag": region_tag,
        "vendorCountry": vendor_country,
        "sdkVersion": fl.get("sdkVersion") or "",
        "securityPatch": fl.get("securityPatch") or "",
        "forceCowCompress": vab.get("forceCowCompress") == "1",
        "fileName": fname,
        "size": zip_f["size"],
        "sha256": zip_f["sha256"],
        "url": zip_f["download"],
        "discoveredAt": utc_now_iso(),
    }


def scan_cdn_incremental(
    state: dict[str, Any],
    existing_cdn: dict[str, dict[str, Any]],
    models_db: dict[str, Any],
    *,
    start_override: int | None = None,
    max_ids: int = 1200,
    workers: int = 4,
    probe_timeout: int = 4,
    proxy: str | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, int]]:
    """
    Politely scan CDN versionIds in batches with jitter and WAF circuit-breaker.
    Only advances state['lastCdnId'] safely up to the highest confirmed hit + small margin,
    so temporary WAF blocks or empty future ranges never skip real releases.
    """
    stats = {"scanned": 0, "http200": 0, "fullAdded": 0, "wafBlocks": 0, "circuitBroken": 0}
    start_id = start_override if start_override is not None else int(state.get("lastCdnId") or 964500) + 1
    end_id = start_id + max_ids - 1

    print(f"\n[*] Stage 3 CDN incremental scan: v{start_id}..v{end_id} (max={max_ids}, workers={workers}, timeout={probe_timeout}s)")

    batch_size = max(workers * 3, 12)
    highest_hit = int(state.get("lastHitId") or 0)
    last_safe_scanned = start_id - 1
    consecutive_empty_batches = 0
    consecutive_waf = 0

    def fetch_one(vid: int) -> tuple[int, dict[str, Any] | None, str]:
        time.sleep(random.uniform(0.12, 0.30))
        try:
            fl = h.fetch_filelist(vid, proxy=proxy, timeout=probe_timeout, retries=0)
            st = fl.get("http")
            if st == 200:
                return vid, fl, "ok"
            if st in (403, 429, 514, 567):
                return vid, None, f"waf_{st}"
            return vid, None, f"http_{st}"
        except Exception:
            return vid, None, "timeout"

    for b_start in range(start_id, end_id + 1, batch_size):
        b_end = min(end_id, b_start + batch_size - 1)
        batch_ids = list(range(b_start, b_end + 1))

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(fetch_one, batch_ids))

        batch_hits = 0
        batch_waf = 0
        for vid, fl, status in results:
            stats["scanned"] += 1
            if status.startswith("waf_"):
                batch_waf += 1
                stats["wafBlocks"] += 1
                continue
            if fl is None:
                continue
            batch_hits += 1
            stats["http200"] += 1
            if vid > highest_hit:
                highest_hit = vid

            if fl.get("packageType") == "full":
                try:
                    zmeta = h.inspect_remote_zip_meta(fl, proxy=proxy, timeout=15)
                except Exception as exc:
                    zmeta = {}
                    print(f"    [!] Range inspect failed for v{vid}: {exc}", file=sys.stderr)
                rec = parse_cdn_package_metadata(fl, zmeta, models_db)
                if rec:
                    is_new = rec["versionId"] not in existing_cdn
                    existing_cdn[rec["versionId"]] = rec
                    if is_new:
                        stats["fullAdded"] += 1
                    print(
                        f"    [FULL v{vid}] {rec['role']:7s} | {rec['versionMbn'] or rec['fileName']} "
                        f"({h.human_size(rec['size'])})"
                    )

        if batch_waf >= max(2, len(batch_ids) // 2):
            consecutive_waf += 1
            print(f"    [!] EdgeOne WAF responses detected ({batch_waf}/{len(batch_ids)}); backing off...")
            if consecutive_waf >= 2:
                stats["circuitBroken"] = 1
                print("    [!] Circuit breaker tripped on WAF; stopping CDN scan cleanly.")
                break
            time.sleep(5.0)
            continue
        else:
            consecutive_waf = 0

        last_safe_scanned = b_end
        if batch_hits == 0:
            consecutive_empty_batches += 1
            # Stop after 12 consecutive empty batches (~144 IDs) when past the live CDN tip
            if consecutive_empty_batches >= 12 and start_override is None:
                print(f"    [i] Reached empty CDN frontier after v{highest_hit}; stopping cleanly.")
                break
        else:
            consecutive_empty_batches = 0

    # Only advance persistent cursor when not doing a historical manual override and no WAF blocks occurred
    if start_override is None:
        if stats["wafBlocks"] > 0:
            print(
                f"    [!] Preserving CDN watermark v{state.get('lastCdnId')} because "
                f"{stats['wafBlocks']} EdgeOne WAF responses occurred during this scan."
            )
        elif highest_hit > int(state.get("lastHitId") or 0):
            state["lastHitId"] = highest_hit
            state["lastCdnId"] = highest_hit
        elif stats["circuitBroken"] == 0 and last_safe_scanned > int(state.get("lastCdnId") or 0):
            # Never overshoot more than 50 IDs past lastHitId so future releases aren't skipped
            cap = int(state.get("lastHitId") or 0) + 50 if state.get("lastHitId") else last_safe_scanned
            state["lastCdnId"] = min(last_safe_scanned, cap)
        state["lastCdnScanAt"] = utc_now_iso()

    return state, existing_cdn, stats


# ==============================================================================
# Stage 3b: Auto-Seed Promotion from CDN Discoveries
# ==============================================================================

def _extract_major_ver(version_mbn: str) -> str:
    m = re.search(r"\b(\d+)\.\d+\.\d+", version_mbn or "")
    return m.group(1) if m else ""


def synthesize_candidate_seeds(
    cdn_packages: dict[str, dict[str, Any]],
    existing_seeds: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Find complete same-generation (base + cust + preload) trios in internal CDN staging
    whose (model, cust, vc) is not yet tracked in existing_seeds.
    """
    existing_keys = {_seed_key(s) for s in existing_seeds}

    bases_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    custs_by_model_reg: dict[tuple[str, str], list[dict[str, Any]]] = {}
    c901_custs_by_prefix: dict[str, list[dict[str, Any]]] = {}
    preloads_by_model_reg: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for rec in cdn_packages.values():
        role = rec.get("role")
        pref = rec.get("prefix") or ""
        reg = rec.get("regionTag") or ""
        model = rec.get("model") or ""
        if role == "base" and pref and reg in ("CHN", "OVS") and rec.get("versionMbn"):
            bases_by_key.setdefault((pref, reg), []).append(rec)
        elif role == "cust" and model and reg.startswith("C") and rec.get("versionMbn"):
            custs_by_model_reg.setdefault((model, reg), []).append(rec)
            if reg == "C901" and pref:
                c901_custs_by_prefix.setdefault(pref, []).append(rec)
        elif role == "preload" and model and reg.startswith("C") and rec.get("versionMbn"):
            preloads_by_model_reg.setdefault((model, reg), []).append(rec)

    candidates: list[dict[str, Any]] = []
    seen_cands: set[tuple[str, str, str]] = set()

    for (model, cver), pre_list in preloads_by_model_reg.items():
        pref = model.split("-", 1)[0]
        base_reg = "CHN" if cver == "C00" else "OVS"
        base_list = bases_by_key.get((pref, base_reg)) or []
        if not base_list:
            continue

        exact_custs = sorted(custs_by_model_reg.get((model, cver)) or [], key=lambda x: int(x["versionId"]), reverse=True)
        c901_custs = (
            sorted(
                c901_custs_by_prefix.get(pref) or [],
                # Prefer exact model over wildcard (e.g. MTN-N21 before MTN-NXX), then newest versionId
                key=lambda x: (1 if (x.get("model") or "").upper() == model.upper() else 0, int(x["versionId"])),
                reverse=True,
            )
            if cver not in NON_CONSOLIDATED_REGIONS
            else []
        )
        if not exact_custs and not c901_custs:
            continue

        # Sort newest versionId first and match same major OS version across the trio:
        # 1) Exact (model, region) cust with matching major version
        # 2) Consolidated C901 cust with matching major version (non-CN / non-Europe only)
        # 3) Fallback to newest exact cust, then newest C901 cust
        base_sorted = sorted(base_list, key=lambda x: int(x["versionId"]), reverse=True)
        pre_sorted = sorted(pre_list, key=lambda x: int(x["versionId"]), reverse=True)

        base_rec = base_sorted[0]
        major = _extract_major_ver(base_rec.get("versionMbn", ""))
        pre_rec = next((p for p in pre_sorted if _extract_major_ver(p.get("versionMbn", "")) == major), pre_sorted[0])

        cust_rec = (
            next((c for c in exact_custs if _extract_major_ver(c.get("versionMbn", "")) == major), None)
            or next((c for c in c901_custs if _extract_major_ver(c.get("versionMbn", "")) == major), None)
            or (exact_custs[0] if exact_custs else c901_custs[0])
        )

        vc = pre_rec.get("vendorCountry") or cust_rec.get("vendorCountry") or ("all/cn" if cver == "C00" else "")
        if not vc:
            continue

        key = (model.upper(), cver.upper(), vc.lower())
        if key in existing_keys or key in seen_cands:
            continue
        seen_cands.add(key)

        candidates.append({
            "model": model,
            "cust": cver,
            "vendorCountry": vc,
            "base": base_rec["versionMbn"],
            "custVer": cust_rec["versionMbn"],
            "preloadVer": pre_rec["versionMbn"],
            "patch": "patch00",
            "boardId": "",
            "source": "auto_promoted",
        })

    return candidates


def promote_cdn_seeds(
    cdn_packages: dict[str, dict[str, Any]],
    seeds: list[dict[str, Any]],
    existing_bundles: dict[str, dict[str, Any]],
    models_db: dict[str, Any],
    *,
    dev_cert: str,
    key_att: str,
    device_id: str,
    proxy: str | None = None,
    timeout: int = 30,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], int]:
    """Validate synthesized CDN candidate seeds against HnOUC and promote valid ones."""
    if not dev_cert or not key_att or not device_id:
        return seeds, existing_bundles, 0

    candidates = synthesize_candidate_seeds(cdn_packages, seeds)
    if not candidates:
        return seeds, existing_bundles, 0

    print(f"\n[*] Stage 3b Auto-Seed Promotion: testing {len(candidates)} candidate(s) from CDN discoveries...")
    promoted = 0
    for cand in candidates:
        label = f"{cand['model']} ({cand['cust']} / {cand['vendorCountry']})"
        for action in ("recovery", "upgrade"):
            try:
                rep = h.run_check_query(
                    model=cand["model"],
                    cust=cand["cust"],
                    vendor_country=cand["vendorCountry"],
                    base=cand["base"],
                    cust_ver=cand["custVer"],
                    preload_ver=cand["preloadVer"],
                    action=action,
                    walk=False,
                    fetch_filelists=True,
                    dev_cert=dev_cert,
                    key_att=key_att,
                    device_id=device_id,
                    proxy=proxy,
                    timeout=timeout,
                    verbose=False,
                )
                valid_results = [
                    hop
                    for step in rep.get("hops") or []
                    if step.get("http") == 200
                    for hop in step.get("results") or []
                ]
                if valid_results:
                    cand["promotedAt"] = utc_now_iso()
                    seeds.append(cand)
                    promoted += 1
                    print(f"    [PROMOTED] {label} via action={action} ({cand['base']})")
                    for hop in valid_results:
                        bundle = _build_bundle_from_hop(cand, hop, rep["filelists"], models_db)
                        if bundle:
                            existing_bundles[bundle["id"]] = bundle
                    break
            except Exception as exc:
                print(f"    [!] Candidate probe failed for {label}: {exc}", file=sys.stderr)

    return seeds, existing_bundles, promoted


# ==============================================================================
# Stage 4: Write catalog.json & CATALOG.md
# ==============================================================================

def render_catalog_markdown(catalog: dict[str, Any]) -> str:
    st = catalog["stats"]
    lines = [
        "# Honor Full Firmware Catalog",
        "",
        f"Last updated: `{catalog['generatedAt']}` | Complete 3-package bundles: **{st['bundleCount']}**",
        "",
        "| Device | Model | Region | Version | Files |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for b in catalog["bundles"]:
        names = " / ".join((b["names"].get("en") or [])[:1] + (b["names"].get("cn") or [])[:1]) or "-"
        pkg_links = "<br>".join(
            f"[{p['fileName']}]({p['url']}) ({h.human_size(p['size'])})"
            for p in b["packages"]
        )
        reg_text = b.get("regionLabel") or format_region_label(b.get("region", ""))
        lines.append(
            f"| {names} | `{b['model']}` | {reg_text} | `{b['version']}` | {pkg_links} |"
        )
    lines.extend([
        "",
        "> **Region Note (`C901`)**: To speed up updates, Honor consolidated most global regions outside Europe (`C430`/`C431`/`C432`) and China (`C00`) under `C901` (including `C185`, `C636`, `C601`/`C605`, `C170`/`C433`). The original hardware region remains visible under **Settings → About Phone → Custom Version**.",
        "",
    ])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="catalog_builder.py",
        description="Build Honor full firmware catalog (complete 3-package bundles only).",
    )
    p.add_argument("--seeds", default=os.path.join(REPO_ROOT, "data", "seeds.json"), help="Path to seeds.json")
    p.add_argument("--state", default=os.path.join(REPO_ROOT, "data", "state.json"), help="Path to state.json")
    p.add_argument(
        "--cdn-staging",
        default=os.path.join(REPO_ROOT, "data", "cdn_staging.json"),
        help="Internal CDN staging cache for incomplete packages (never shown publicly)",
    )
    p.add_argument("--models-cache", default=os.path.join(REPO_ROOT, "data", "mobile_models_cache.json"), help="Cache for parsed MobileModels")
    p.add_argument("--catalog-out", default=os.path.join(REPO_ROOT, "docs", "data", "catalog.json"), help="Output catalog.json path")
    p.add_argument("--markdown-out", default=os.path.join(REPO_ROOT, "CATALOG.md"), help="Output CATALOG.md path")
    p.add_argument("--skip-seeds", action="store_true", help="Skip Stage 2 (HnOUC seeded check)")
    p.add_argument("--skip-cdn", action="store_true", help="Skip Stage 3 (internal CDN scan)")
    p.add_argument("--skip-promote", action="store_true", help="Skip Stage 3b (auto-seed promotion)")
    p.add_argument("--offline-models", action="store_true", help="Use cached MobileModels dictionary instead of fetching GitHub")
    p.add_argument("--cdn-start", type=int, default=None, help="Manual CDN start versionId override (does not advance watermark)")
    p.add_argument("--cdn-max-ids", type=int, default=1200, help="Max CDN versionIds to scan per run (default: 1200)")
    p.add_argument("--cdn-workers", type=int, default=4, help="CDN scan concurrency (default: 4)")
    p.add_argument("--cdn-timeout", type=int, default=4, help="Per-ID CDN timeout in seconds (default: 4)")
    p.add_argument("--proxy", default=os.environ.get("HONOR_PROXY", ""), help="Optional proxy URL (or set HONOR_PROXY env)")
    p.add_argument("--timeout", type=int, default=30, help="API request timeout in seconds (default: 30)")
    p.add_argument("--summary-out", default="", help="Optional short Markdown summary path (for $GITHUB_STEP_SUMMARY)")
    return p


def main() -> int:
    args = build_parser().parse_args()
    proxy = args.proxy or None

    # Load existing persistent files
    seeds: list[dict[str, Any]] = load_json(args.seeds, [])
    state: dict[str, Any] = load_json(args.state, {"lastCdnId": 964500, "lastHitId": 964500})
    existing_catalog: dict[str, Any] = load_json(args.catalog_out, {})
    staging_raw: Any = load_json(args.cdn_staging, [])

    existing_bundles: dict[str, dict[str, Any]] = {
        b["id"]: b
        for b in existing_catalog.get("bundles") or []
        if isinstance(b, dict) and b.get("id") and is_complete_trio(b)
    }
    staging_list = staging_raw.get("packages", []) if isinstance(staging_raw, dict) else (staging_raw or [])
    existing_cdn: dict[str, dict[str, Any]] = {
        str(p["versionId"]): p for p in staging_list if isinstance(p, dict) and p.get("versionId")
    }

    # Stage 1: MobileModels name dictionary
    models_db = fetch_mobile_models(
        args.models_cache, proxy=proxy, timeout=args.timeout, offline=args.offline_models
    )

    # Refresh names on existing records in case MobileModels added new phones
    for b in existing_bundles.values():
        b["names"] = lookup_device_names(models_db, b.get("model", ""), b.get("prefix", ""))
    for rec in existing_cdn.values():
        rec["names"] = lookup_device_names(models_db, rec.get("model", ""), rec.get("prefix", ""))

    # Resolve HnPKI from env or ./pki
    dev_cert, key_att, device_id = h.resolve_pki(argparse.Namespace())

    seed_stats = {"seedsChecked": 0, "bundlesAddedOrUpdated": 0, "seedsAdvanced": 0, "cdnBlocked": 0, "errors": 0}
    if not args.skip_seeds:
        seeds, existing_bundles, seed_stats = sync_seeded_models(
            seeds,
            existing_bundles,
            models_db,
            dev_cert=dev_cert,
            key_att=key_att,
            device_id=device_id,
            proxy=proxy,
            timeout=args.timeout,
        )

    cdn_stats = {"scanned": 0, "http200": 0, "fullAdded": 0, "wafBlocks": 0, "circuitBroken": 0}
    if not args.skip_cdn:
        state, existing_cdn, cdn_stats = scan_cdn_incremental(
            state,
            existing_cdn,
            models_db,
            start_override=args.cdn_start,
            max_ids=args.cdn_max_ids,
            workers=args.cdn_workers,
            probe_timeout=args.cdn_timeout,
            proxy=proxy,
        )

    promoted_count = 0
    if not args.skip_promote:
        seeds, existing_bundles, promoted_count = promote_cdn_seeds(
            existing_cdn,
            seeds,
            existing_bundles,
            models_db,
            dev_cert=dev_cert,
            key_att=key_att,
            device_id=device_id,
            proxy=proxy,
            timeout=args.timeout,
        )

    # Publish ONLY complete 3-package same-version bundles (base + cust + preload)
    def _bundle_max_vid(b: dict[str, Any]) -> int:
        vids = [int(p["versionId"]) for p in b.get("packages") or [] if str(p.get("versionId") or "").isdigit()]
        return max(vids) if vids else 0

    public_bundles = []
    for b in existing_bundles.values():
        if not is_complete_trio(b):
            continue
        public_bundles.append({
            "id": b["id"],
            "model": b["model"],
            "prefix": b.get("prefix", ""),
            "names": b.get("names", {"cn": [], "en": [], "codename": ""}),
            "region": b.get("region", ""),
            "regionLabel": format_region_label(b.get("region", "")),
            "vendorCountry": b.get("vendorCountry", ""),
            "version": b["version"],
            "sdkVersion": b.get("sdkVersion", ""),
            "securityPatch": b.get("securityPatch", ""),
            "updatedAt": b.get("updatedAt", ""),
            "packages": [
                {
                    "role": p["role"],
                    "versionId": p["versionId"],
                    "versionNumber": p.get("versionNumber", ""),
                    "fileName": p["fileName"],
                    "size": p.get("size", 0),
                    "sha256": p.get("sha256", ""),
                    "url": p["url"],
                }
                for p in b["packages"]
            ],
        })

    sorted_bundles = sorted(
        public_bundles,
        key=lambda b: (_bundle_max_vid(b), b.get("securityPatch") or "", b.get("model") or "", b.get("region") or ""),
        reverse=True,
    )
    sorted_staging = sorted(
        existing_cdn.values(),
        key=lambda p: int(p["versionId"]),
        reverse=True,
    )

    now = utc_now_iso()
    state["lastRunAt"] = now

    catalog = {
        "schemaVersion": 1,
        "generatedAt": now,
        "stats": {
            "bundleCount": len(sorted_bundles),
        },
        "bundles": sorted_bundles,
    }

    save_json(args.seeds, seeds)
    save_json(args.state, state)
    save_json(args.cdn_staging, {"updatedAt": now, "packages": sorted_staging})
    save_json(args.catalog_out, catalog)

    md_text = render_catalog_markdown(catalog)
    os.makedirs(os.path.dirname(os.path.abspath(args.markdown_out)), exist_ok=True)
    with open(args.markdown_out, "w", encoding="utf-8") as f:
        f.write(md_text)

    summary_lines = [
        "## Honor Firmware Catalog Update Summary",
        "",
        f"- **Generated At**: `{now}`",
        f"- **Seeds Checked**: {seed_stats['seedsChecked']} (advanced: {seed_stats['seedsAdvanced']}, promoted from CDN: {promoted_count}, errors: {seed_stats['errors']})",
        f"- **Published 3-Package Bundles**: {len(sorted_bundles)} (updated this run: {seed_stats['bundlesAddedOrUpdated']})",
        f"- **Internal CDN Staging**: scanned {cdn_stats['scanned']} IDs, new full pkgs staged: {cdn_stats['fullAdded']}, total staged: {len(sorted_staging)}, WAF blocks: {cdn_stats['wafBlocks']}, watermark: `v{state.get('lastCdnId')}`",
    ]
    if seed_stats.get("cdnBlocked", 0) > 0 or cdn_stats.get("wafBlocks", 0) > 0:
        summary_lines.append(
            f"- **CDN Notice**: `update.hihonorcdn.com` returned WAF/rate-limit responses "
            f"(seed filelists: {seed_stats.get('cdnBlocked', 0)}, scan: {cdn_stats.get('wafBlocks', 0)}) from this IP; "
            "existing catalog entries were preserved. Configure optional `HONOR_PROXY` secret or run from a residential IP for full CDN metadata refreshes."
        )
    summary_text = "\n".join(summary_lines) + "\n"
    print("\n" + summary_text)

    if args.summary_out:
        with open(args.summary_out, "a", encoding="utf-8") as f:
            f.write(summary_text)

    return 0


if __name__ == "__main__":
    sys.exit(main())
