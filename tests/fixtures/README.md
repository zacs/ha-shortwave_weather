# Test fixtures

* `noaa_PPAE00_surface_analysis.png`, `noaa_PYAA10.png`: crops of NOAA/NWS
  radiofax products `PPAE00.gif` and `PYAA10.gif` from
  <https://tgftp.nws.noaa.gov/fax/> (downloaded 2026-12-08), converted to
  greyscale. They are works of the US government, in the public domain. They
  are the image inputs for the WEFAX encoder round-trip tests.

No public NAVTEX recordings are included: none with a clear licence could be
reached from the build environment. The NAVTEX tests use the built-in encoder.
