"""HTTP fields shared by the HW-8 server and workstation client."""

import re

ZONE_HEADER = "X-Backend-Zone"
ZONE_NAME = re.compile(r"[a-z][a-z0-9-]*-[a-z]")
FORBIDDEN_COUNTRIES = frozenset(country.casefold() for country in (
    "North Korea", "Iran", "Cuba", "Myanmar", "Iraq", "Libya",
    "Sudan", "Zimbabwe", "Syria",
))


def country_name(value):
    return " ".join(value.split())


def dataset_prefix(value):
    if not isinstance(value, str) or not value.endswith("/") or any(
        part in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", part)
        for part in value[:-1].split("/")
    ):
        raise ValueError("Dataset prefix must use safe path segments and end in '/'.")
    return value
