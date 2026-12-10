# Antrack Windows build notices

Antrack is distributed under `GPL-3.0-or-later`. Its license is included in
this directory. The tagged source and Windows build instructions are in the
[Antrack repository](https://github.com/stephanerey/Antrack).

The dependency versions and payload checksums are in `build-manifest.json`.
Notices supplied by the Python and wheel distributions are in this directory.

PyQt5 is supplied under GPL v3 in these wheels. The supplied Qt wheels use
the LGPL. A public distribution must comply with the applicable terms for
Antrack and those components. Riverbank also offers a commercial PyQt license.

- PyQt licensing. [Riverbank Computing](https://www.riverbankcomputing.com/software/pyqt/intro/)
- DE440s planetary ephemeris. NASA/JPL NAIF. [SPICE kernel redistribution rules](https://naif.jpl.nasa.gov/naif/rules.html)
- Hipparcos catalogue. ESA, 1997, ESA SP-1200. [ESA Hipparcos documentation](https://www.cosmos.esa.int/web/hipparcos/catalogues)
- Initial satellite elements. CelesTrak. [CelesTrak general perturbations data](https://celestrak.org/NORAD/elements/)
- Initial pulsar data. ATNF Pulsar Catalogue, CSIRO. [ATNF Pulsar Catalogue](https://www.atnf.csiro.au/research/pulsar/psrcat/)

The optional private SoapySDR runtime carries its licenses and binary
provenance in `soapy_runtime`. The SDRplay hardware API is provided by its
vendor as a separate installation. [SDRplay Hardware API](https://www.sdrplay.com/hardware-api/)
