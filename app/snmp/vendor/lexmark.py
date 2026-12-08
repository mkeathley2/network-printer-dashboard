"""Lexmark-specific supply handling (enterprise 641).

Lexmark printers list their supplies in the standard Printer-MIB
(prtMarkerSuppliesTable), including many other parts there:
imaging unit / imaging kit, developer units, fuser, maintenance kit,
transfer module / belt, waste toner bottle, staples, as well as toner. The dashboard showed
every one of them, and the alert evaluator treated every non-drum part as
"toner", so a worn fuser or maintenance kit raised toner alerts.

Levels: once a colour cartridge is "Low", Lexmark reports its standard
prtMarkerSuppliesLevel as -3 (unknown), so the dashboard showed nothing for
it. Lexmark's private supplies table (see oids.LEXMARK_SUPPLY_*) keeps the
real amount, matching the printer's own web page, so enrich() reads levels
from there and overrides the standard values.

For Lexmark we keep the toner cartridges only. A supply counts as toner when:
  * its description names no other part (see _NON_TONER_WORDS), and
  * its type is toner (RFC 3805 types 3 / 21), or its type is
    other / unknown / vendor-specific and the description says
    "toner" or "cartridge".
Kept supplies are normalised to supply_type "tonerCartridge" so the
predictive-depletion job and the reports (which key on that string) include
them.

If nothing is recognised as toner, the supply list is left unchanged, so a
model that reports in an unexpected way still shows its supplies.

The filter is also applied in agent_api for printers reported by remote
agents. Agents built before Lexmark support report these printers as
"generic", so agent_api also recognises Lexmark from the model name.
"""
from __future__ import annotations

import logging
from typing import Optional

from app.snmp import oids
from app.snmp.client import snmp_walk
from app.snmp.normalizer import PrinterData, compute_pct

logger = logging.getLogger(__name__)

_TONER_TYPES = {"tonerCartridge"}
# Types that may still be a toner cartridge if the description says so.
_AMBIGUOUS_TYPES = {"other", "unknown", ""}

_NON_TONER_WORDS = (
    "imaging", "photoconductor", "drum", "developer", "fuser", "maintenance",
    "transfer", "waste", "staple", "belt", "roller", "pick", "separator",
    "hole punch", "punch", "cleaner", "cleaning",
)
_TONER_WORDS = ("toner", "cartridge")


def is_lexmark(vendor: Optional[str], model: Optional[str] = None) -> bool:
    """True for printers detected as Lexmark, or whose model name says Lexmark."""
    if (vendor or "").lower() == "lexmark":
        return True
    return "lexmark" in (model or "").lower()


def is_toner(supply_type: Optional[str], description: Optional[str]) -> bool:
    desc = (description or "").lower()
    if any(w in desc for w in _NON_TONER_WORDS):
        return False
    stype = supply_type or ""
    if stype in _TONER_TYPES:
        return True
    if stype in _AMBIGUOUS_TYPES or stype.startswith("type_"):
        return any(w in desc for w in _TONER_WORDS)
    return False


def filter_supplies(supplies: list) -> list:
    """Keep only toner cartridges (SupplyData objects). Returns a new list."""
    toners = [s for s in supplies if is_toner(s.supply_type, s.description)]
    if not toners:
        return list(supplies)
    for s in toners:
        s.supply_type = "tonerCartridge"
    # A mono Lexmark has one cartridge; if its colour wasn't reported it's black.
    unknown = [s for s in toners if s.supply_color in (None, "", "unknown")]
    if len(toners) == 1 and len(unknown) == 1:
        unknown[0].supply_color = "black"
    return toners


def _by_index(rows: list) -> dict:
    """Walk rows (oid, value) -> {last OID component: value}."""
    out = {}
    for oid_str, value in rows or []:
        try:
            out[int(oid_str.rstrip(".").split(".")[-1])] = value
        except (ValueError, IndexError):
            continue
    return out


def private_levels(desc_rows: list, cap_rows: list, level_rows: list) -> dict:
    """
    Combine the three private-table column walks into
    {index: (description, level, capacity)} for rows with a usable level.
    """
    descs, caps, levels = _by_index(desc_rows), _by_index(cap_rows), _by_index(level_rows)
    out = {}
    for idx, level in levels.items():
        cap = caps.get(idx)
        try:
            level, cap = int(level), int(cap)
        except (TypeError, ValueError):
            continue
        if cap > 0 and 0 <= level <= cap:
            out[idx] = (str(descs.get(idx) or "").strip(), level, cap)
    return out


def apply_private_levels(supplies: list, levels: dict) -> int:
    """
    Overwrite SupplyData levels with the private-table values. Matches on
    description (case-insensitive), falling back to the shared index when the
    descriptions are blank. Returns how many supplies were updated.
    """
    by_desc = {d.lower(): (lvl, cap) for d, lvl, cap in levels.values() if d}
    updated = 0
    for s in supplies:
        hit = by_desc.get((s.description or "").strip().lower())
        if hit is None and not (s.description or "").strip() and s.supply_index in levels:
            hit = levels[s.supply_index][1:]
        if hit is None:
            continue
        s.level_current, s.level_max = hit
        s.level_pct = compute_pct(*hit)
        updated += 1
    return updated


def clean_model(model: Optional[str], serial: Optional[str]) -> Optional[str]:
    """hrDeviceDescr is "Lexmark MC3224adwe <serial> <firmware>": keep the model."""
    if model and serial and serial in model:
        return model.split(serial)[0].strip() or model
    return model


def enrich(data: PrinterData, snmp_params: dict, timeout: int = 3, retries: int = 2) -> None:
    data.model = clean_model(data.model, data.serial_number)
    walk = lambda oid: snmp_walk(data.ip_address, oid, snmp_params, timeout=timeout, retries=retries)
    try:
        levels = private_levels(
            walk(oids.LEXMARK_SUPPLY_DESC),
            walk(oids.LEXMARK_SUPPLY_CAPACITY),
            walk(oids.LEXMARK_SUPPLY_LEVEL),
        )
        n = apply_private_levels(data.supplies, levels)
        logger.debug("Lexmark %s: %d supply levels from private MIB", data.ip_address, n)
    except Exception:
        logger.debug("Lexmark private supply read failed for %s", data.ip_address, exc_info=True)

    before = len(data.supplies)
    data.supplies = filter_supplies(data.supplies)
    if len(data.supplies) != before:
        logger.debug(
            "Lexmark %s: kept %d toner supplies of %d reported",
            data.ip_address, len(data.supplies), before,
        )
