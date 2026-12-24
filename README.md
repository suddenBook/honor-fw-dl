# honor-fw-dl

CLI tool and automated static catalog (GitHub Pages) to query, probe, inspect, download, and extract official Honor full firmware packages.

- Pure Python 3 standard library + vanilla HTML/CSS/JS (zero build or pip dependencies)
- Auto-detects `curl` and `aria2c` for fast resumable downloads and SOCKS5 proxies
- Native support for Honor `payload.bin` (`op=8 REPLACE_XZ`) and ZIP64 HTTP Range inspection
- Hybrid catalog pipeline: `KHwang9883/MobileModels` name enrichment + self-advancing HnOUC seed tracker + PKI-free incremental CDN discovery + Auto-Seed Promotion

## Repository Layout

| Path | Purpose |
| :--- | :--- |
| `honor_fw_dl.py` | Standalone CLI (`extract-pki`, `check`, `probe`, `inspect`, `download`, `extract`) |
| `catalog_builder.py` | Weekly hybrid catalog generator (`docs/data/catalog.json` + `CATALOG.md`) |
| `data/seeds.json` | Curated and auto-promoted device/region seeds for HnOUC checks |
| `data/state.json` | Persistent incremental CDN watermark (`lastCdnId`) |
| `data/cdn_staging.json` | Internal CDN staging cache for incomplete packages (hidden until matched into a full 3-package trio) |
| `docs/` | Zero-build static GitHub Pages frontend (`index.html`, `styles.css`, `app.js`, `data/catalog.json`) |
| `.github/workflows/update-catalog.yml` | Weekly scheduled + manual catalog refresh workflow |
| `.github/workflows/check-firmware.yml` | On-demand single-model query workflow (`workflow_dispatch`) |

## PKI Setup

Honor's `version/check` API requires HnPKI (`deviceCertificate` and `keyAttestation`, oeminfo record IDs `2601` and `2603`) paired with that device's serial number (`deviceId`). One valid device PKI can query any Honor model/region.

Extract locally from an `oeminfo.img` dump or rooted ADB device:

```bash
python3 honor_fw_dl.py extract-pki /path/to/oeminfo.img -o ./pki
# or (also saves ./pki/device_id.txt):
python3 honor_fw_dl.py extract-pki --from-adb -o ./pki
```

Or pass via environment variables (used by GitHub Actions):

```bash
export HONOR_DEVICE_CERTIFICATE="..."
export HONOR_KEY_ATTESTATION="..."
export HONOR_DEVICE_ID="<DEVICE_SERIAL>"
```

Never commit `pki/` to git (already listed in `.gitignore`).

## CLI Usage

### 1. Query latest full recovery bundle (`base` + `cust` + `preload`)

```bash
python3 honor_fw_dl.py check \
  --action recovery --filelist \
  --model MTN-AN80 --cust C00 --vendor-country all/cn \
  --base "MTN-LGRP7-CHN 10.0.0.175" \
  --cust-ver "MTN-AN80-CUST 10.0.0.157(C00)" \
  --preload-ver "MTN-AN80-PRELOAD 9.0.0.1(C00R103)" \
  --json-out recovery.local.json

# Or auto-fill from connected ADB device:
python3 honor_fw_dl.py check --from-adb --action recovery --filelist
```

### 2. Walk upgrade chain (including cross-region / cross-model lookups)

```bash
python3 honor_fw_dl.py check \
  --walk --filelist \
  --model MTN-N21 --cust C636 --vendor-country def/spcseas \
  --base "MTN-LGRP8-OVS 9.0.0.145" \
  --cust-ver "MTN-N21-CUST 9.0.0.1(C636)" \
  --preload-ver "MTN-N21-PRELOAD 9.0.0.2(C636R2)"
```

### 3. Locate `full` packages near an incremental `versionId`

Reads remote `VERSION.mbn` via HTTP Range without downloading the archive:

```bash
python3 honor_fw_dl.py probe 946452 --radius 15 --filter full --inspect-version
```

### 4. Inspect metadata and `payload.bin` partitions

```bash
python3 honor_fw_dl.py inspect 960931 --partitions
python3 honor_fw_dl.py inspect ./downloads/update_full_base.zip --partitions
```

### 5. Download and verify SHA-256

```bash
python3 honor_fw_dl.py download --ids 960931,951710,929730 --only-full -o ./downloads
python3 honor_fw_dl.py download --from-check recovery.local.json --only-full -o ./downloads
```

### 6. Extract partitions (`op=8 REPLACE_XZ` supported)

```bash
# Remote HTTP Range extraction (no full ZIP download required)
python3 honor_fw_dl.py extract 960931 --parts boot,init_boot,vbmeta -o ./extracted

# Local ZIP extraction
python3 honor_fw_dl.py extract ./downloads/update_full_base.zip --all -o ./extracted
```

### 7. Run hybrid catalog builder locally

```bash
python3 catalog_builder.py --cdn-max-ids 200
# Preview GitHub Pages locally:
python3 -m http.server -d docs 8080
```

## GitHub Actions & GitHub Pages Setup

1. Add repository secrets under **Settings -> Secrets and variables -> Actions**:
   - `HONOR_DEVICE_CERTIFICATE`
   - `HONOR_KEY_ATTESTATION`
   - `HONOR_DEVICE_ID`
   - `TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET`, `TS_EXIT_NODE` *(optional: route CDN queries through a Tailscale exit node via `tag:ci`)*
   - `HONOR_PROXY` *(optional: HTTP/SOCKS5 proxy alternative if not using Tailscale)*
2. Enable GitHub Pages under **Settings -> Pages**:
   - **Source**: `Deploy from a branch`
   - **Branch**: `main`, folder: `/docs`
3. Trigger **Actions -> Update Honor Firmware Catalog -> Run workflow** to run immediately (thereafter runs automatically every Monday at `03:00 UTC`).

Visitors browse static CDN links on GitHub Pages without needing PKI. Community PRs can add new model seeds directly to `data/seeds.json`.

## Region Codes

| CUST | Region | Provider | Typical `--vendor-country` |
| :--- | :--- | :--- | :--- |
| `C00` | China | Open Market | `all/cn` |
| `C02` | Europe | Vodafone | - |
| `C10` | Russia | Open Market | `def/ru` |
| `C21` | Europe / LatAm | Telefonica / O2 | - |
| `C40` | Czech Republic | Telefonica / O2 | - |
| `C55` | Italy | TIM | - |
| `C86` | Spain | Yoigo | - |
| `C112` | Latin America | Open Market | `def/la` |
| `C121` | Türkiye | Open Market | - |
| `C123` | Switzerland | Open Market | - |
| `C150` | Europe | Telekom | - |
| `C151` | India | Open Market | - |
| `C185` | Middle East / Africa | Open Market | `def/meafnaf` |
| `C209` | Asia (Pacific) | Open Market | - |
| `C249` | Serbia | Telekom | - |
| `C430` / `C431` / `C432` | Europe | Open Market / EEA | `def/eea` |
| `C470` | Asia (Pacific) | Open Market | - |
| `C605` | Colombia / Latin America | Open Market | `def/la` |
| `C636` | Asia (Pacific) | Open Market | `def/spcseas` |
| `C637` | Spain | Open Market | - |
| `C675` | India | Open Market | - |
| `C900` | Global | General Free International | - |
| `C901` | Global (Consolidated) | Open Market | *(see note below)* |

> **Global Region Consolidation (`C901`)**: To increase the speed of update distribution and reduce software maintenance costs, Honor has consolidated almost all global regions—excluding Europe (`C430`/`C431`/`C432`) and China (`C00`)—under the `C901` designation (including `C185` Middle East/Africa, `C636` Asia-Pacific, `C601`/`C605` Latin America, and `C170`/`C433`). The device's hardware-based original region identifier is not deleted: after updating, a **Custom Version** entry under **Settings → About Phone** still shows the original region code (e.g., `C185` or `C636`).

## Notes

- Global flags (`--proxy`, `--user-agent`, `--timeout`) go before the subcommand.
- Honor CDN rejects HTTP `HEAD` (`403 SignatureDoesNotMatch`); all requests use `GET` / `GET + Range`.
- Invalid CDN IDs are silently dropped by EdgeOne; `probe` and `catalog_builder.py` use short timeouts + circuit-breaking to fail fast.
