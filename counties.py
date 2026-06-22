"""
RRC county codes for the main Eagle Ford counties.

The RRC drilling-permit data file stores a 3-digit numeric county code, not a
name. For onshore Texas counties that code is the same odd-numbered, alphabetical
sequence (001..507) that the RRC publishes as the "FIPS Code" on
https://www.rrc.texas.gov/about-us/locations/oil-gas-counties-districts/
and that the file-layout manual (OGA049M) describes for DA-COUNTY-CODE.

To add a county, look up its code on that page and add it here. The `diagnose`
command prints every county code actually seen in the file next to the name we
map it to, so you can confirm the mapping against real data in one run.
"""

# code (zero-padded 3-digit str) -> (county name, RRC district)
EAGLE_FORD_COUNTIES: dict[str, tuple[str, str]] = {
    "013": ("Atascosa", "01"),
    "025": ("Bee", "02"),
    "123": ("DeWitt", "02"),
    "127": ("Dimmit", "01"),
    "163": ("Frio", "01"),
    "177": ("Gonzales", "01"),
    "255": ("Karnes", "02"),
    "283": ("La Salle", "01"),
    "297": ("Live Oak", "02"),
    "311": ("McMullen", "01"),
    "323": ("Maverick", "01"),
    "479": ("Webb", "04"),
    "493": ("Wilson", "01"),
    "507": ("Zavala", "01"),
}


def county_name(code: str) -> str | None:
    entry = EAGLE_FORD_COUNTIES.get(code)
    return entry[0] if entry else None
