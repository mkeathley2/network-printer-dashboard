#!/usr/bin/env python3
"""
Network Printer Dashboard — Remote Agent
Version: v0.0.34

Standalone script deployed at remote sites. Scans local subnets via SNMP,
collects toner/status data, and reports to the central dashboard.

Dependencies: pysnmp>=6.2, requests
Install:  pip install pysnmp requests

Usage:
  python printer_agent.py                  # service mode (loop forever)
  python printer_agent.py --once           # single scan then exit
  python printer_agent.py --setup \
      --url https://printers.co.com \
      --key ABC123 \
      --subnet 192.168.10.0/24 \
      --location "Station 12"              # non-interactive setup
  python printer_agent.py --setup          # interactive setup wizard
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import pathlib
import platform
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Optional

try:
    import requests
except ImportError:
    print("ERROR: 'requests' is not installed. Run: pip install requests", file=sys.stderr)
    sys.exit(1)

try:
    from pysnmp.hlapi.asyncio import (
        CommunityData,
        ContextData,
        ObjectIdentity,
        ObjectType,
        SnmpEngine,
        UdpTransportTarget,
        get_cmd,
        walk_cmd,
    )
except ImportError:
    print("ERROR: 'pysnmp' is not installed. Run: pip install pysnmp", file=sys.stderr)
    sys.exit(1)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("printer_agent")

# When PyInstaller bundles the agent into a single .exe, sys.frozen is True
# and the "script" path lives inside a temp extraction folder.  Use the path
# to the running .exe instead for everything (config, log, self-update target).
IS_FROZEN = getattr(sys, "frozen", False)
if IS_FROZEN:
    _SELF_PATH = pathlib.Path(sys.executable).resolve()
    _SCRIPT_DIR = _SELF_PATH.parent
else:
    _SELF_PATH = pathlib.Path(__file__).resolve()
    _SCRIPT_DIR = _SELF_PATH.parent

_CONFIG_PATH = _SCRIPT_DIR / "agent_config.json"
_LOG_PATH = _SCRIPT_DIR / "agent.log"

# GitHub Releases URL where every release's PyInstaller-built .exe lives.
# Used by self_update() when running in frozen mode.  Always pulls the latest
# tagged release.
_EXE_RELEASE_URL = (
    "https://github.com/mkeathley2/network-printer-dashboard"
    "/releases/latest/download/printer_agent.exe"
)

# ---------------------------------------------------------------------------
# Log size cap
# ---------------------------------------------------------------------------
# agent.log used to grow forever (plain FileHandler, no rotation) and filled
# the disk on at least one station PC.  It is now capped: whenever the file is
# larger than _LOG_MAX_BYTES it is trimmed IN PLACE down to its newest
# _LOG_KEEP_BYTES.  The trim runs at startup (which also cleans up oversized
# logs left by older agent versions) and after every scan cycle.
#
# In-place (read tail -> rewrite -> truncate) rather than rename-rotation on
# purpose: on the Pi, systemd also appends stdout to this same file, and an
# append-mode writer keeps working correctly across an in-place truncate.
_LOG_MAX_BYTES = 2 * 1024 * 1024    # trim when the log exceeds 2 MB ...
_LOG_KEEP_BYTES = 1 * 1024 * 1024   # ... keeping the newest 1 MB

_file_handler: Optional[logging.Handler] = None


def _trim_log_file() -> None:
    """Trim agent.log to its newest _LOG_KEEP_BYTES if it exceeds the cap. Never raises."""
    try:
        if not _LOG_PATH.exists() or _LOG_PATH.stat().st_size <= _LOG_MAX_BYTES:
            return
        old_size = _LOG_PATH.stat().st_size
        if _file_handler is not None:
            _file_handler.acquire()
        try:
            if _file_handler is not None:
                _file_handler.close()          # FileHandler reopens on next emit
            with open(_LOG_PATH, "r+b") as f:
                f.seek(-_LOG_KEEP_BYTES, os.SEEK_END)
                tail = f.read()
                nl = tail.find(b"\n")           # start on a whole line
                if 0 <= nl < len(tail) - 1:
                    tail = tail[nl + 1:]
                f.seek(0)
                f.write(tail)
                f.truncate()
        finally:
            if _file_handler is not None:
                _file_handler.release()
        logger.info("Trimmed agent.log from %.1f MB to %.1f MB",
                    old_size / 1048576.0, len(tail) / 1048576.0)
    except Exception:
        pass  # logging must never take the agent down


_trim_log_file()   # clean up an oversized log BEFORE opening it for append
try:
    _file_handler = logging.FileHandler(_LOG_PATH, encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(_file_handler)
except Exception:
    _file_handler = None   # unwritable log dir must not stop the agent

AGENT_VERSION = "v0.0.34"

# ---------------------------------------------------------------------------
# OIDs
# ---------------------------------------------------------------------------
OID_SYSDESCR             = "1.3.6.1.2.1.1.1.0"
OID_SYSOID               = "1.3.6.1.2.1.1.2.0"
OID_SYSNAME              = "1.3.6.1.2.1.1.5.0"
OID_SYSUPTIME            = "1.3.6.1.2.1.1.3.0"
OID_HR_DEVICE_DESCR      = "1.3.6.1.2.1.25.3.2.1.3.1"
OID_HR_DEVICE_STATUS     = "1.3.6.1.2.1.25.3.2.1.5.1"
OID_PRT_LIFE_COUNT       = "1.3.6.1.2.1.43.10.2.1.4.1.1"
OID_PRT_SERIAL           = "1.3.6.1.2.1.43.5.1.1.17.1"
OID_PRT_SUPPLIES_TABLE   = "1.3.6.1.2.1.43.11.1.1"

# Brother proprietary OIDs. Brother mono lasers report the toner level in the
# standard MIB as -3/-2 sentinels ("at least one unit remaining"), so the real
# percentage must come from the maintenance blob. Blob format: 7-byte records
# [id][0x01][0x04][4-byte BE value], 0xff-terminated. id 0x81 = toner %,
# id 0x6f = toner % x100, id 0x11 = page count.
OID_BROTHER_SERIAL       = "1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.1.0"
OID_BROTHER_MAINTENANCE  = "1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.8.0"
# Lexmark private supplies table (see app/snmp/oids.py): + .1.{index}
OID_LEXMARK_SUPPLY_DESC  = "1.3.6.1.4.1.641.6.4.4.1.1.5"
OID_LEXMARK_SUPPLY_CAP   = "1.3.6.1.4.1.641.6.4.4.1.1.14"
OID_LEXMARK_SUPPLY_LEVEL = "1.3.6.1.4.1.641.6.4.4.1.1.16"

VENDOR_OID_PREFIXES = {
    "1.3.6.1.4.1.11.":    "hp",
    "1.3.6.1.4.1.2435.":  "brother",
    "1.3.6.1.4.1.1602.":  "canon",
    "1.3.6.1.4.1.1347.":  "kyocera",
    "1.3.6.1.4.1.367.":   "ricoh",
    "1.3.6.1.4.1.18334.": "konica",
    "1.3.6.1.4.1.641.":   "lexmark",
}

# RFC 3805 PrtMarkerSuppliesTypeTC values (column 5 of the supplies table).
# Both 3 (toner) and 21 (tonerCartridge) map to the canonical string.
SUPPLY_TYPE_MAP = {
    1: "other",
    2: "unknown",
    3: "tonerCartridge",
    4: "wasteToner",
    5: "ink",
    6: "inkCartridge",
    7: "inkRibbon",
    8: "wasteInk",
    9: "opc",            # drum / imaging unit
    10: "developer",
    21: "tonerCartridge",
}

COLOR_MAP = {
    "black": "black", "k": "black", "bk": "black",
    "cyan": "cyan", "c": "cyan",
    "magenta": "magenta", "m": "magenta",
    "yellow": "yellow", "y": "yellow",
}


# ---------------------------------------------------------------------------
# Subnet auto-detection helpers
# ---------------------------------------------------------------------------

def _get_local_ip() -> Optional[str]:
    """Get the outbound local IP using the socket trick (no data is actually sent)."""
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 53))
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        try:
            if s:
                s.close()
        except Exception:
            pass


def _get_subnet_mask_for_ip(ip: str) -> Optional[str]:
    """
    Parse the subnet mask for the given local IP from the OS.

    Windows: parses ``ipconfig`` output for the adapter section containing *ip*,
             returns a dotted-decimal mask string (e.g. "255.255.255.0").
    Linux/Pi: parses ``ip addr show`` CIDR notation for the interface carrying *ip*
              and converts to a dotted-decimal mask string.

    Returns None if the mask cannot be determined.
    """
    system = platform.system()
    if system == "Windows":
        try:
            out = subprocess.check_output(
                ["ipconfig"], encoding="utf-8", errors="ignore", timeout=5
            )
            lines = out.splitlines()
            found_ip = False
            for line in lines:
                if ip in line:
                    found_ip = True
                if found_ip and "Subnet Mask" in line:
                    parts = line.split(":")
                    if len(parts) >= 2:
                        return parts[-1].strip()
        except Exception:
            pass
    else:
        try:
            out = subprocess.check_output(
                ["ip", "addr", "show"], encoding="utf-8", errors="ignore", timeout=5
            )
            for line in out.splitlines():
                line = line.strip()
                if line.startswith("inet ") and ip in line:
                    parts = line.split()
                    cidr_ip = parts[1]  # e.g. "192.168.1.5/24"
                    if "/" in cidr_ip:
                        prefix = int(cidr_ip.split("/")[1])
                        mask_int = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
                        return ".".join(
                            str((mask_int >> (8 * i)) & 0xFF) for i in [3, 2, 1, 0]
                        )
        except Exception:
            pass
    return None


def detect_local_subnet() -> Optional[str]:
    """
    Detect the local subnet as a CIDR string (e.g. ``'192.168.1.0/24'``).

    Uses the socket trick to find the outbound IP, then queries the OS for the
    actual subnet mask.  Falls back to a /24 assumption if the mask cannot be
    read.  Returns None only if the local IP itself cannot be determined.
    """
    ip = _get_local_ip()
    if not ip:
        logger.warning("Subnet auto-detection: could not determine local IP")
        return None

    mask = _get_subnet_mask_for_ip(ip)
    if mask:
        try:
            network = ipaddress.IPv4Network(f"{ip}/{mask}", strict=False)
            return str(network)
        except Exception:
            pass  # fall through to /24 fallback

    # Fallback: assume /24
    parts = ip.split(".")
    if len(parts) == 4:
        fallback = f"{parts[0]}.{parts[1]}.{parts[2]}.0/24"
        logger.info("Subnet mask unavailable — falling back to /24: %s", fallback)
        return fallback
    return None


# ---------------------------------------------------------------------------
# Low-level SNMP helpers
# ---------------------------------------------------------------------------

def _clean_octet_string(val) -> str:
    """
    Convert a pysnmp OctetString to clean text.

    pysnmp's prettyPrint() returns a '0x…' hex string whenever the octets
    contain ANY non-printable byte — including the trailing NUL that HP (and
    others) append to supply description / colorant strings.  Strip trailing
    NULs and decode as text; genuinely-binary values fall back to hex so we
    don't mangle MAC addresses etc.  (Mirrors app/snmp/client.py.)
    """
    try:
        raw = val.asOctets()
    except Exception:
        try:
            raw = bytes(val)
        except Exception:
            try:
                return val.prettyPrint()
            except Exception:
                return str(val)

    stripped = raw.rstrip(b"\x00").rstrip()
    if not stripped:
        return ""

    if all(0x20 <= b < 0x7F or b in (0x09, 0x0A, 0x0D) for b in stripped):
        return stripped.decode("ascii", errors="replace").strip()

    try:
        text = stripped.decode("utf-8")
        if all(ord(c) >= 0x20 or c in "\t\n\r" for c in text):
            return text.strip()
    except UnicodeDecodeError:
        pass

    try:
        return val.prettyPrint()
    except Exception:
        return str(val)


def _coerce(val) -> object:
    cls = type(val).__name__
    if cls in ("Integer", "Integer32", "Gauge32", "Counter32", "Counter64",
               "Unsigned32", "TimeTicks"):
        return int(val)
    if cls == "OctetString":
        return _clean_octet_string(val)
    if cls in ("Null", "NoSuchObject", "NoSuchInstance", "EndOfMibView"):
        return None
    try:
        return val.prettyPrint()
    except Exception:
        return str(val)


async def _async_get(ip: str, oids: list[str], community: str, timeout: int, retries: int) -> dict:
    result: dict = {}
    engine = SnmpEngine()
    auth = CommunityData(community, mpModel=1)
    try:
        transport = await UdpTransportTarget.create((ip, 161), timeout=timeout, retries=retries)
    except Exception:
        return result
    for oid in oids:
        try:
            err_ind, err_status, _, var_binds = await get_cmd(
                engine, auth, transport, ContextData(),
                ObjectType(ObjectIdentity(oid)),
            )
            if err_ind:
                break
            if err_status:
                continue
            for vb in var_binds:
                result[str(vb[0])] = _coerce(vb[1])
        except Exception:
            break
    return result


async def _async_walk(ip: str, base_oid: str, community: str, timeout: int, retries: int) -> list:
    rows = []
    engine = SnmpEngine()
    auth = CommunityData(community, mpModel=1)
    try:
        transport = await UdpTransportTarget.create((ip, 161), timeout=timeout, retries=retries)
    except Exception:
        return rows
    try:
        async for err_ind, err_status, _, var_binds in walk_cmd(
            engine, auth, transport, ContextData(),
            ObjectType(ObjectIdentity(base_oid)),
            lexicographicMode=False,
        ):
            if err_ind or err_status:
                break
            for vb in var_binds:
                rows.append((str(vb[0]), _coerce(vb[1])))
    except Exception:
        pass
    return rows


def snmp_get(ip: str, oids: list[str], community: str, timeout: int = 3, retries: int = 1) -> dict:
    try:
        return asyncio.run(_async_get(ip, oids, community, timeout, retries))
    except Exception:
        return {}


def snmp_walk(ip: str, base_oid: str, community: str, timeout: int = 3, retries: int = 1) -> list:
    try:
        return asyncio.run(_async_walk(ip, base_oid, community, timeout, retries))
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Printer detection helpers
# ---------------------------------------------------------------------------

def _detect_vendor(sysoid: Optional[str], sysdescr: Optional[str]) -> str:
    if sysoid:
        for prefix, vendor in VENDOR_OID_PREFIXES.items():
            if sysoid.startswith(prefix):
                return vendor
    if sysdescr:
        low = sysdescr.lower()
        # Checked first: "hp" is a loose substring match below.
        if "lexmark" in low:
            return "lexmark"
        if "hp" in low or "hewlett" in low or "laserjet" in low:
            return "hp"
        if "brother" in low:
            return "brother"
        if "canon" in low:
            return "canon"
        if "kyocera" in low or "ecosys" in low:
            return "kyocera"
        if "ricoh" in low or "aficio" in low:
            return "ricoh"
        if "konica" in low or "minolta" in low or "bizhub" in low:
            return "konica"
    return "generic"


def _color_from_desc(desc: str) -> str:
    if not desc:
        return "unknown"
    low = desc.lower()
    for color in ("black", "cyan", "magenta", "yellow"):
        if color in low:
            return color
    if " k " in low or low.endswith(" k") or low.startswith("k "):
        return "black"
    import re
    m = re.search(r"[-\d]([cmyk])$", low)
    if m:
        return {"c": "cyan", "m": "magenta", "y": "yellow", "k": "black"}[m.group(1)]
    return "unknown"


def _parse_supplies(walk_rows: list) -> list[dict]:
    by_index: dict[int, dict] = {}
    for oid_str, value in walk_rows:
        parts = oid_str.rstrip(".").split(".")
        if len(parts) < 3:
            continue
        try:
            idx = int(parts[-1])
            col = int(parts[-3])
        except (ValueError, IndexError):
            continue
        if idx not in by_index:
            by_index[idx] = {}
        if col == 4:
            # prtMarkerSuppliesClass — fallback only (3 = consumed supply)
            by_index[idx]["class_int"] = int(value) if value is not None else None
        elif col == 5:
            # prtMarkerSuppliesType — the real type (3=toner, 9=drum, ...)
            by_index[idx]["type_int"] = int(value) if value is not None else None
        elif col == 6:
            by_index[idx]["description"] = str(value) if value else ""
        elif col == 8:
            by_index[idx]["max_cap"] = int(value) if value is not None else None
        elif col == 9:
            by_index[idx]["level"] = int(value) if value is not None else None

    result = []
    for idx, info in sorted(by_index.items()):
        level = info.get("level")
        max_cap = info.get("max_cap")
        desc = info.get("description", "")
        type_int = info.get("type_int")
        if type_int is None:
            type_int = info.get("class_int")

        level_pct = None
        if level is not None and max_cap and max_cap > 0 and level >= 0:
            level_pct = max(0, min(100, round(level / max_cap * 100)))

        result.append({
            "supply_type": SUPPLY_TYPE_MAP.get(type_int, "tonerCartridge") if type_int else "tonerCartridge",
            "color": _color_from_desc(desc),
            "description": desc,
            "level_current": level,
            "level_max": max_cap,
            "level_pct": level_pct,
        })

    # Solo toner with unknown color → must be black
    toners = [s for s in result if s["supply_type"] == "tonerCartridge" and s["color"] == "unknown"]
    if len(toners) == 1:
        toners[0]["color"] = "black"

    return result


# ---------------------------------------------------------------------------
# Brother proprietary enrichment
# ---------------------------------------------------------------------------

def _decode_brother_blob(value) -> dict:
    """Decode the Brother maintenance blob into {record_id: int_value}."""
    if value is None:
        return {}
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    else:
        s = str(value).strip()
        if s.lower().startswith("0x"):
            try:
                raw = bytes.fromhex(s[2:])
            except ValueError:
                return {}
        else:
            raw = s.encode("latin-1", errors="ignore")

    records: dict = {}
    i = 0
    while i + 7 <= len(raw):
        rid = raw[i]
        if rid == 0xFF:
            break
        if raw[i + 1] == 0x01 and raw[i + 2] == 0x04:
            records[rid] = int.from_bytes(raw[i + 3:i + 7], "big")
            i += 7
        else:
            break
    return records


def _enrich_brother(ip, community, timeout, retries, supplies, serial, page_count):
    """
    Fill gaps from Brother's proprietary OIDs: serial, page count, and — for
    the mono case where exactly one toner has no level — the toner %.
    Returns (serial, page_count), both possibly updated.
    """
    try:
        result = snmp_get(ip, [OID_BROTHER_SERIAL, OID_BROTHER_MAINTENANCE],
                          community, timeout, retries)
        if not result:
            return serial, page_count

        serial_val = maintenance_val = None
        for k, v in result.items():
            ks = k.lstrip(".")
            if ks.startswith(OID_BROTHER_SERIAL.lstrip(".")):
                serial_val = v
            elif ks.startswith(OID_BROTHER_MAINTENANCE.lstrip(".")):
                maintenance_val = v

        if not serial and serial_val:
            s = str(serial_val).strip()
            if s:
                serial = s

        records = _decode_brother_blob(maintenance_val)

        if page_count is None and 0x11 in records:
            page_count = records[0x11]

        unknown_toners = [s for s in supplies
                          if s["supply_type"] == "tonerCartridge" and s["level_pct"] is None]
        if len(unknown_toners) == 1:
            pct = None
            v = records.get(0x81)
            if v is not None and 0 <= v <= 100:
                pct = int(v)
            else:
                v = records.get(0x6F)
                if v is not None and 0 <= v <= 10000:
                    pct = round(v / 100)
            if pct is not None:
                unknown_toners[0]["level_pct"] = pct
                logger.debug("Brother enrich: toner %d%% from blob for %s", pct, ip)
    except Exception:
        logger.debug("Brother enrichment failed for %s", ip, exc_info=True)
    return serial, page_count


def _enrich_lexmark(ip, community, timeout, retries, supplies) -> None:
    """
    Lexmark reports a "Low" colour cartridge's standard level as -3 (unknown).
    The private supplies table keeps the real amount (matches the printer's
    own web page), so copy it over, matching rows by description.
    The dashboard filters Lexmark supplies down to toner on check-in.
    """
    try:
        def by_index(rows):
            out = {}
            for oid_str, value in rows:
                try:
                    out[int(oid_str.rstrip(".").split(".")[-1])] = value
                except (ValueError, IndexError):
                    pass
            return out
        descs = by_index(snmp_walk(ip, OID_LEXMARK_SUPPLY_DESC, community, timeout, retries))
        caps = by_index(snmp_walk(ip, OID_LEXMARK_SUPPLY_CAP, community, timeout, retries))
        levels = by_index(snmp_walk(ip, OID_LEXMARK_SUPPLY_LEVEL, community, timeout, retries))
        by_desc = {}
        for idx, level in levels.items():
            try:
                level, cap = int(level), int(caps.get(idx))
            except (TypeError, ValueError):
                continue
            desc = str(descs.get(idx) or "").strip().lower()
            if desc and cap > 0 and 0 <= level <= cap:
                by_desc[desc] = (level, cap)
        for s in supplies:
            hit = by_desc.get((s.get("description") or "").strip().lower())
            if hit:
                s["level_current"], s["level_max"] = hit
                s["level_pct"] = max(0, min(100, round(hit[0] / hit[1] * 100)))
    except Exception:
        logger.debug("Lexmark enrichment failed for %s", ip, exc_info=True)


# ---------------------------------------------------------------------------
# Probe a single printer
# ---------------------------------------------------------------------------

def probe_printer(ip: str, community: str, timeout: int = 3, retries: int = 1) -> Optional[dict]:
    """
    Full SNMP probe of one IP.
    Returns a printer dict (matching checkin payload schema) or None if not a printer.
    """
    sys_result = snmp_get(
        ip,
        [OID_SYSDESCR, OID_SYSOID, OID_SYSNAME, OID_SYSUPTIME,
         OID_HR_DEVICE_DESCR, OID_HR_DEVICE_STATUS,
         OID_PRT_LIFE_COUNT, OID_PRT_SERIAL],
        community, timeout, retries,
    )

    if not sys_result:
        return None  # No SNMP response

    def _first(oid_prefix: str):
        prefix = oid_prefix.lstrip(".")
        for k, v in sys_result.items():
            if k.lstrip(".").startswith(prefix):
                return v
        return None

    sysdescr = _first(OID_SYSDESCR)
    sysoid = _first(OID_SYSOID)
    sysname = _first(OID_SYSNAME)
    uptime_raw = _first(OID_SYSUPTIME)
    hr_descr = _first(OID_HR_DEVICE_DESCR)
    page_raw = _first(OID_PRT_LIFE_COUNT)
    serial_raw = _first(OID_PRT_SERIAL)

    vendor = _detect_vendor(str(sysoid) if sysoid else None,
                             str(sysdescr) if sysdescr else None)

    model = (str(hr_descr).strip() if hr_descr else None) or (
        str(sysdescr).strip().split("\n")[0][:255] if sysdescr else None
    )

    uptime_seconds = None
    if uptime_raw is not None:
        try:
            uptime_seconds = int(uptime_raw) // 100
        except (ValueError, TypeError):
            pass

    page_count = None
    if page_raw is not None:
        try:
            page_count = int(page_raw)
        except (ValueError, TypeError):
            pass

    # Walk supplies table
    walk_rows = snmp_walk(ip, OID_PRT_SUPPLIES_TABLE, community, timeout, retries)
    supplies = _parse_supplies(walk_rows)

    serial = str(serial_raw).strip() if serial_raw else None

    # Brother hides the mono toner % (and sometimes serial/pages) in a
    # proprietary maintenance blob — fill the gaps.
    if vendor == "brother":
        serial, page_count = _enrich_brother(
            ip, community, timeout, retries, supplies, serial, page_count,
        )

    # Lexmark stops reporting colour toner levels in the standard MIB once a
    # cartridge is low — read them from Lexmark's private table.
    if vendor == "lexmark":
        _enrich_lexmark(ip, community, timeout, retries, supplies)
        # hrDeviceDescr is "Lexmark MC3224adwe <serial> <firmware>"
        if model and serial and serial in model:
            model = model.split(serial)[0].strip() or model

    # We consider it a printer if it has supply data OR a model containing printer keywords
    is_printer = bool(supplies)
    if not is_printer and model:
        kw = ("print", "laser", "inkjet", "mfp", "mfc", "scanner")
        is_printer = any(k in model.lower() for k in kw)
    if not is_printer:
        return None  # Device responded but looks like a switch/router/etc.

    try:
        hostname = socket.gethostbyaddr(ip)[0]
    except Exception:
        hostname = None

    return {
        "ip": ip,
        "vendor": vendor,
        "model": model,
        "serial": serial,
        "hostname": hostname or (str(sysname).strip() if sysname else None),
        "is_online": True,
        "page_count": page_count,
        "uptime_seconds": uptime_seconds,
        "supplies": supplies,
    }


# ---------------------------------------------------------------------------
# Subnet discovery
# ---------------------------------------------------------------------------

async def _scan_one(ip: str, community: str, timeout: int) -> Optional[str]:
    """Quick check: returns ip if SNMP responds, None otherwise."""
    result = await _async_get(ip, [OID_SYSDESCR], community, timeout, 0)
    return ip if result else None


async def _discover_async(
    cidr: str,
    community: str,
    timeout: int = 1,
    max_concurrent: int = 50,
) -> list[str]:
    network = ipaddress.ip_network(cidr, strict=False)
    hosts = [str(h) for h in network.hosts()]

    sem = asyncio.Semaphore(max_concurrent)

    async def bounded(ip: str) -> Optional[str]:
        async with sem:
            return await _scan_one(ip, community, timeout)

    tasks = [bounded(ip) for ip in hosts]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return [r for r in results if isinstance(r, str)]


def discover_subnet(
    cidr: str,
    community: str = "public",
    timeout: int = 1,
    max_concurrent: int = 50,
) -> list[str]:
    """Return list of IPs that respond to SNMP in the given CIDR."""
    logger.info("Discovering %s …", cidr)
    try:
        return asyncio.run(_discover_async(cidr, community, timeout, max_concurrent))
    except Exception as exc:
        logger.error("Discovery error on %s: %s", cidr, exc)
        return []


# ---------------------------------------------------------------------------
# Checkin
# ---------------------------------------------------------------------------

def checkin(printers: list[dict], errors: list[dict], cfg: dict) -> Optional[str]:
    """
    POST printer data to the dashboard.
    Returns a command string (e.g. 'rescan', 'update', 'uninstall', 'config') or None.
    """
    url = cfg["dashboard_url"].rstrip("/") + "/api/agent/checkin"
    payload = {
        "agent_version": AGENT_VERSION,
        "scanned_at": datetime.now(tz=timezone.utc).isoformat(),
        "subnet": ", ".join(cfg.get("subnets", [])),
        "location_name": cfg.get("location", ""),
        "printers": printers,
        "errors": errors,
    }
    try:
        resp = requests.post(
            url,
            json=payload,
            headers={"X-Agent-Key": cfg["api_key"]},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        command = data.get("command")
        if command:
            logger.info("Received command from dashboard: %s", command)
        # Log version mismatch (actual update is triggered by command == "update")
        latest_version = data.get("latest_version")
        if latest_version and latest_version != AGENT_VERSION:
            logger.info(
                "Dashboard version: %s  Agent version: %s — update will be applied",
                latest_version, AGENT_VERSION,
            )
        # Handle config command: update local config
        if command == "config" and "config" in data:
            for k, v in data["config"].items():
                cfg[k] = v
            save_config(cfg)
            logger.info("Config updated from dashboard: %s", data["config"])
        # Standing settings: the dashboard sends its current values for this
        # agent on EVERY check-in (v0.0.33+).  Unlike the one-shot "config"
        # command, this cannot be lost when another command (e.g. "update")
        # occupies the command slot.  Only whitelisted keys, only on change.
        settings = data.get("settings")
        if isinstance(settings, dict):
            changed = {}
            interval = settings.get("scan_interval_minutes")
            if isinstance(interval, int) and 1 <= interval <= 10080 \
                    and cfg.get("scan_interval_minutes") != interval:
                cfg["scan_interval_minutes"] = changed["scan_interval_minutes"] = interval
            if "keep_awake" in settings:
                ka = _as_bool(settings.get("keep_awake"))
                if _as_bool(cfg.get("keep_awake")) != ka or "keep_awake" not in cfg:
                    cfg["keep_awake"] = changed["keep_awake"] = ka
            if changed:
                save_config(cfg)
                logger.info("Settings synced from dashboard: %s", changed)
        return command
    except requests.exceptions.ConnectionError:
        logger.warning("Could not connect to dashboard at %s — will retry next cycle", url)
    except requests.exceptions.Timeout:
        logger.warning("Dashboard checkin timed out — will retry next cycle")
    except Exception as exc:
        logger.error("Checkin error: %s", exc)
    return None


# ---------------------------------------------------------------------------
# Self-update
# ---------------------------------------------------------------------------

def self_update(cfg: dict) -> None:
    """
    Download a new version of the agent and restart the service.

    Two code paths:

    * **Frozen .exe** (Windows, PyInstaller-built): pull the latest
      ``printer_agent.exe`` from GitHub Releases.  The running .exe holds an
      OS-level lock on its own file, so we download to ``printer_agent.exe.new``,
      write a small batch helper that stops the scheduled task, swaps the file,
      and restarts the task — then exit ourselves so the helper can take over.

    * **Script .py** (Pi/Linux, or local dev): download ``agent.py`` from the
      dashboard, atomic-rename into place, restart the systemd service or
      scheduled task.
    """
    if IS_FROZEN:
        _self_update_frozen(cfg)
    else:
        _self_update_script(cfg)


def _self_update_script(cfg: dict) -> None:
    """The original .py-script update path (Pi/Linux)."""
    url = cfg["dashboard_url"].rstrip("/") + "/api/agent/download/agent.py"
    try:
        resp = requests.get(
            url,
            headers={"X-Agent-Key": cfg["api_key"]},
            timeout=30,
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.error("Self-update download failed: %s", exc)
        return

    new_path = _SELF_PATH.with_suffix(".py.new")
    new_path.write_bytes(resp.content)
    new_path.replace(_SELF_PATH)
    logger.info("Agent script updated. Restarting service…")

    system = platform.system()
    try:
        if system == "Windows":
            subprocess.Popen(["powershell", "-Command",
                              "Stop-ScheduledTask -TaskName PrinterAgent -ErrorAction SilentlyContinue; "
                              "Start-Sleep 2; Start-ScheduledTask -TaskName PrinterAgent"])
        else:
            subprocess.Popen(["sudo", "systemctl", "restart", "printer-agent"])
    except Exception as exc:
        logger.error("Service restart failed: %s — please restart manually", exc)
    sys.exit(0)


def _self_update_frozen(cfg: dict) -> None:
    """Download the new .exe from GitHub Releases and trigger a swap-on-restart."""
    logger.info("Self-update (frozen): fetching %s", _EXE_RELEASE_URL)
    try:
        # No agent key needed — GitHub release assets are public.
        # Follow redirects (releases/latest/download/... resolves via a 302).
        resp = requests.get(_EXE_RELEASE_URL, timeout=300, allow_redirects=True)
        resp.raise_for_status()
    except Exception as exc:
        logger.error("Self-update download failed: %s", exc)
        return

    if len(resp.content) < 1_000_000:
        logger.error(
            "Downloaded .exe is suspiciously small (%d bytes) — aborting update",
            len(resp.content),
        )
        return

    new_exe = _SELF_PATH.with_name(_SELF_PATH.name + ".new")
    try:
        new_exe.write_bytes(resp.content)
    except Exception as exc:
        logger.error("Could not write new .exe to %s: %s", new_exe, exc)
        return

    logger.info("Downloaded new .exe (%d bytes) — writing swap helper…", len(resp.content))

    # The running .exe cannot overwrite itself while it has the file lock.
    # Write a small batch script that waits, swaps, and restarts the task,
    # then spawn it detached so it survives our exit.
    helper_path = _SCRIPT_DIR / "_update_helper.cmd"
    target_name = _SELF_PATH.name
    helper_path.write_text(
        "@echo off\r\n"
        "rem  Printer Dashboard agent self-update helper\r\n"
        "rem  Waits for printer_agent.exe to exit, swaps in the new build,\r\n"
        "rem  then restarts the scheduled task.\r\n"
        f'schtasks /End /TN "PrinterAgent" >nul 2>&1\r\n'
        "timeout /t 3 /nobreak >nul\r\n"
        f'move /Y "%~dp0{target_name}.new" "%~dp0{target_name}" >nul\r\n'
        'schtasks /Run /TN "PrinterAgent" >nul 2>&1\r\n'
        'del "%~f0"\r\n',
        encoding="ascii",
    )

    # Spawn detached so this process can exit cleanly.
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    try:
        subprocess.Popen(
            ["cmd", "/c", str(helper_path)],
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        logger.info("Update helper spawned. Exiting so the swap can complete…")
    except Exception as exc:
        logger.error("Could not spawn update helper: %s — please restart manually", exc)
        return

    sys.exit(0)


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------

def uninstall() -> None:
    """Remove the agent service, config, and script, then exit."""
    logger.info("Uninstall command received — removing agent…")
    system = platform.system()
    try:
        if system == "Windows":
            subprocess.run(["powershell", "-Command",
                            "Stop-ScheduledTask -TaskName PrinterAgent -ErrorAction SilentlyContinue; "
                            "Unregister-ScheduledTask -TaskName PrinterAgent -Confirm:$false -ErrorAction SilentlyContinue"],
                           check=False)
        else:
            subprocess.run(["sudo", "systemctl", "disable", "--now", "printer-agent"], check=False)
            subprocess.run(["sudo", "rm", "-f", "/etc/systemd/system/printer-agent.service"],
                           check=False)
            subprocess.run(["sudo", "systemctl", "daemon-reload"], check=False)
    except Exception as exc:
        logger.error("Service removal error: %s", exc)

    # Delete config and self
    try:
        _CONFIG_PATH.unlink(missing_ok=True)
    except Exception:
        pass
    logger.info("Agent uninstalled. Exiting.")
    sys.exit(0)


# ---------------------------------------------------------------------------
# Keep-awake (Windows)
# ---------------------------------------------------------------------------
# Station PCs that idle-sleep stop checking in.  While keep-awake is on, the
# agent asks Windows not to idle-sleep for as long as this process runs
# (SetThreadExecutionState).  The display may still turn off; a lid close,
# the power button, or a shutdown still work normally.  Controlled per agent
# from the dashboard (Config -> Remote Agents); default ON.  No-op on Linux/Pi.
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_keep_awake_state: Optional[bool] = None   # last state applied (None = never)


def apply_keep_awake(enabled: bool) -> None:
    """Apply the keep-awake setting. Logs only when the state changes. Never raises."""
    global _keep_awake_state
    if platform.system() != "Windows":
        return
    enabled = bool(enabled)
    if enabled == _keep_awake_state:
        return
    try:
        import ctypes
        flags = _ES_CONTINUOUS | (_ES_SYSTEM_REQUIRED if enabled else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))
        logger.info("Keep-awake %s", "ON - Windows will not idle-sleep while the agent runs"
                    if enabled else "OFF - Windows may sleep normally")
    except Exception as exc:
        logger.warning("Keep-awake could not be applied: %s", exc)
    # Record the state even on failure so a PC where it cannot be applied
    # logs the problem once, not on every scan cycle.
    _keep_awake_state = enabled


def _as_bool(val, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, str):
        return val.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(val)


# ---------------------------------------------------------------------------
# Config file
# ---------------------------------------------------------------------------

def load_config() -> dict:
    if not _CONFIG_PATH.exists():
        logger.error("Config file not found: %s — run with --setup first", _CONFIG_PATH)
        sys.exit(1)
    with open(_CONFIG_PATH, encoding="utf-8-sig") as f:
        return json.load(f)


def save_config(cfg: dict) -> None:
    with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def setup_config(args) -> dict:
    """Interactive or flag-driven first-time config wizard."""
    print("\n=== Network Printer Dashboard — Agent Setup ===\n")

    def _ask(prompt: str, default: str, arg_val: Optional[str] = None) -> str:
        if arg_val:
            print(f"{prompt}: {arg_val}")
            return arg_val
        val = input(f"{prompt} [{default}]: ").strip()
        return val or default

    url = _ask("Dashboard URL", "https://printers.yourcompany.com", getattr(args, "url", None))
    key = _ask("API Key", "", getattr(args, "key", None))
    subnet = _ask("Subnet to scan (CIDR, blank = auto-detect)", "", getattr(args, "subnet", None))
    location = _ask("Location name (optional)", "", getattr(args, "location", None))
    community = _ask("SNMP community string", "public", None)
    interval = _ask("Scan interval (minutes)", "60", None)

    cfg = {
        "dashboard_url": url.rstrip("/"),
        "api_key": key,
        # Empty list => auto-detect the local subnet on first run
        "subnets": [subnet] if subnet else [],
        "location": location,
        "snmp_community": community,
        "snmp_timeout": 3,
        "snmp_retries": 1,
        "scan_interval_minutes": int(interval),
        "agent_version": AGENT_VERSION,
    }
    save_config(cfg)
    print(f"\nConfig saved to {_CONFIG_PATH}")
    return cfg


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run_once(cfg: dict) -> None:
    """Run one complete scan + checkin cycle."""
    community = cfg.get("snmp_community", "public")
    snmp_timeout = cfg.get("snmp_timeout", 3)
    snmp_retries = cfg.get("snmp_retries", 1)

    subnets = cfg.get("subnets", [])
    if not subnets:
        detected = detect_local_subnet()
        if detected:
            logger.info("No subnet configured — auto-detected: %s", detected)
            subnets = [detected]
            cfg["subnets"] = subnets
            save_config(cfg)
        else:
            logger.error("No subnet configured and auto-detection failed — skipping scan")
            return

    all_printers: list[dict] = []
    all_errors: list[dict] = []

    for subnet in subnets:
        live_ips = discover_subnet(subnet, community, timeout=1, max_concurrent=50)
        logger.info("Found %d SNMP-responsive hosts in %s", len(live_ips), subnet)

        for ip in live_ips:
            try:
                result = probe_printer(ip, community, snmp_timeout, snmp_retries)
                if result:
                    all_printers.append(result)
                    logger.info("  Printer: %s  %s  supplies=%d",
                                ip, result.get("model", "?"), len(result.get("supplies", [])))
            except Exception as exc:
                logger.error("  Error probing %s: %s", ip, exc)
                all_errors.append({"ip": ip, "error": str(exc)})

    logger.info("Checkin: %d printer(s), %d error(s)", len(all_printers), len(all_errors))
    command = checkin(all_printers, all_errors, cfg)

    if command == "update":
        self_update(cfg)
    elif command == "uninstall":
        uninstall()
    elif command == "rescan":
        logger.info("Rescan command received — running again immediately")
        run_once(cfg)


def _cleanup_orphan_mei() -> None:
    """
    Remove abandoned PyInstaller one-file extraction folders (``_MEIxxxxxx``)
    left in the temp directory by earlier agent runs.

    A one-file ``.exe`` unpacks its entire bundle into ``%TEMP%\\_MEIxxxxxx`` on
    every launch and only deletes it again on a *clean* exit — a kill, crash, or
    reboot orphans that ~19 MB folder.  Run as SYSTEM, ``%TEMP%`` is
    ``C:\\Windows\\Temp``, so these pile up there.  We delete only folders that
    contain a ``pysnmp`` subtree (ours — never some other app's PyInstaller
    bundle), skip the one this process is currently using, and skip very recent
    folders (a concurrently-starting instance).  Best-effort: never raises.
    """
    try:
        import shutil
        import tempfile

        temp_dir = tempfile.gettempdir()
        current = None
        mei = getattr(sys, "_MEIPASS", None)
        if mei:
            current = os.path.basename(os.path.normpath(mei))

        removed = 0
        now = time.time()
        for name in os.listdir(temp_dir):
            if not name.startswith("_MEI") or name == current:
                continue
            path = os.path.join(temp_dir, name)
            if not os.path.isdir(path):
                continue
            # Only our bundles (they contain a pysnmp package) — leave others alone
            if not os.path.isdir(os.path.join(path, "pysnmp")):
                continue
            # Skip folders touched in the last 30 min (a concurrent start)
            try:
                if now - os.path.getmtime(path) < 1800:
                    continue
            except OSError:
                pass
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.isdir(path):
                removed += 1
        if removed:
            logger.info("Cleaned %d orphaned PyInstaller temp folder(s) from %s",
                        removed, temp_dir)
    except Exception:
        logger.exception("Orphan _MEI cleanup failed (non-fatal)")


def main_loop(cfg: dict) -> None:
    logger.info("Agent starting. Version %s. Subnets: %s",
                AGENT_VERSION, cfg.get("subnets"))
    while True:
        apply_keep_awake(_as_bool(cfg.get("keep_awake")))
        try:
            run_once(cfg)
        except Exception:
            logger.exception("Unexpected error in scan cycle")
        # A check-in may have just changed the setting — apply before sleeping
        apply_keep_awake(_as_bool(cfg.get("keep_awake")))
        _trim_log_file()
        interval = cfg.get("scan_interval_minutes", 60) * 60
        logger.info("Sleeping %d minutes until next scan…", cfg.get("scan_interval_minutes", 60))
        time.sleep(interval)
        # Reload config in case it was updated by a "config" command
        try:
            cfg = load_config()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Network Printer Dashboard Remote Agent")
    parser.add_argument("--once", action="store_true",
                        help="Run a single scan then exit (useful for testing)")
    parser.add_argument("--setup", action="store_true",
                        help="Run first-time configuration wizard")
    parser.add_argument("--url",      help="Dashboard URL (non-interactive setup)")
    parser.add_argument("--key",      help="API key (non-interactive setup)")
    parser.add_argument("--subnet",   help="Subnet to scan, e.g. 192.168.1.0/24")
    parser.add_argument("--location", help="Location name, e.g. 'Station 12'")
    args = parser.parse_args()

    if args.setup:
        cfg = setup_config(args)
        if not args.once:
            return  # Non-interactive setup from installer: just write config
        run_once(cfg)  # --setup --once: configure, then a single scan
        return

    if args.once:
        run_once(load_config())  # single scan then exit (testing)
        return

    # Service mode (default): NEVER hard-exit.  If this process exits, the
    # scheduled task's restart trigger relaunches it about once a minute, and
    # every PyInstaller one-file launch leaks a ~19 MB _MEI temp folder — that
    # is what filled C:\Windows\Temp with ~300 GB on one server.  Contain every
    # failure here (including startup / config-load errors) by sleeping in
    # process and retrying, so the process simply stays alive on a bad day.
    while True:
        try:
            _cleanup_orphan_mei()         # sweep abandoned _MEI dirs from prior runs
            main_loop(load_config())      # normally loops forever
        except SystemExit:
            raise                         # allow the self-update clean exit (code 0)
        except Exception:
            logger.exception("Fatal error in agent startup/loop — sleeping 15 min, then retrying")
            time.sleep(15 * 60)


if __name__ == "__main__":
    main()
