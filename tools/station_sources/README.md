# Station table sources

`tools/build_station_tables.py` turns these files into
`marinewx/data/wefax_stations.json` and `marinewx/data/navtex_stations.json`,
which ship in the image so the receiver works offline. They are US government
publications (public domain).

| File | Source | Date |
|---|---|---|
| `rfax.txt` | NOAA/NWS "Worldwide Marine Radiofacsimile Broadcast Schedules", https://weather.gov/marine/media/rfax.pdf, converted with `pdftotext -layout rfax.pdf rfax.txt` | document dated March 7, 2025 |
| `hfreyes.txt` | NMC Pt. Reyes, https://tgftp.nws.noaa.gov/fax/hfreyes.txt | modified 2023-03-27 |
| `hfak.txt` | NOJ Kodiak, https://tgftp.nws.noaa.gov/fax/hfak.txt | modified 2023-03-27 |
| `hfhi.txt` | KVM70 Honolulu, https://tgftp.nws.noaa.gov/fax/hfhi.txt | modified 2023-03-27 |
| `hfmarsh.txt` | NMF Boston, https://tgftp.nws.noaa.gov/fax/hfmarsh.txt | modified 2023-03-27 |
| `hfgulf.txt` | NMG New Orleans, https://tgftp.nws.noaa.gov/fax/hfgulf.txt | modified 2026-03-12 |
| `nws_uscg_broadcasts.html` | NWS "USCG Broadcasts" page with the NAVTEX schedule, https://www.weather.gov/marine/uscg_broadcasts | retrieved 2026-12-08 |

The per-station `hf*.txt` files replace the worldwide document's entries for
the same call sign.

Not bundled:

* NAVTEX stations outside the US. The Canadian Coast Guard and IMO pages
  could not be reached while building, and NAVCEN refused automated access.
  For any other station letter the receiver uses the IMO standard slot and
  shows it as unverified. Set `NAVTEX_SLOTS` to override it.
* Worldwide schedules are parsed automatically. Unusual layouts can give odd
  product names for a few stations (GYA, XSQ). Labels are only a convenience:
  an unmatched image is shown as "Unknown product".

To refresh: download the files again, run `pdftotext -layout` on the PDF,
then `python3 tools/build_station_tables.py`, and review the diff.
