"""NAVTEX subject indicator characters (B2).

From the IMO NAVTEX Manual (subject indicator table). The official text could
not be fetched while building this table (imo.org and navcen.uscg.gov were
unreachable), so it is reproduced from the manual as commonly published. The
NWS page https://www.weather.gov/marine/uscg_broadcasts confirms B (warnings,
cannot be suppressed) and E (forecasts) for US stations.
"""

from __future__ import annotations

SUBJECTS: dict[str, str] = {
    "A": "Navigational warning",
    "B": "Meteorological warning",
    "C": "Ice report",
    "D": "Search and rescue / piracy warning",
    "E": "Meteorological forecast",
    "F": "Pilot and VTS service message",
    "G": "AIS service message",
    "H": "LORAN service message",
    "I": "Not used",
    "J": "GNSS service message",
    "K": "Other electronic navaid message",
    "L": "Navigational warning (additional to A)",
    **{ch: "Not used (reserved)" for ch in "MNOPQRSTU"},
    "V": "Special service",
    "W": "Special service",
    "X": "Special service",
    "Y": "Special service",
    "Z": "No message on hand",
}

# Receivers must not be able to reject these (IMO NAVTEX Manual).
MANDATORY = frozenset("ABDL")

# Short keys for entity ids and URLs.
SLUG: dict[str, str] = {
    "A": "nav_warning", "B": "met_warning", "C": "ice", "D": "sar", "E": "forecast",
    "F": "pilot_vts", "G": "ais", "H": "loran", "J": "gnss", "K": "navaid", "L": "nav_warning_extra",
    "V": "special_v", "W": "special_w", "X": "special_x", "Y": "special_y", "Z": "no_message",
}


def describe(b2: str) -> str:
    return SUBJECTS.get(b2.upper(), "Unknown")


def slug(b2: str) -> str:
    return SLUG.get(b2.upper(), "type_" + b2.lower())
