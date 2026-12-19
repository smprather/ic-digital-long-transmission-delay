"""Reports that use only the shared timing-data model."""

import csv
import json
from typing import TextIO

from .clock_data import ClockData, DomainKey


def write_clock_roles_csv(data: ClockData, stream: TextIO) -> None:
    """Write one CSV row per net, pin, or instance with its role and domains.

    Domain names are written as a JSON array. An empty field means the source
    did not supply domains for the object.
    """
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["kind", "instance", "name", "role", "domains"])

    def domains_field(key: DomainKey) -> str:
        domains = data.domains.get(key)
        return "" if domains is None else json.dumps(domains, ensure_ascii=False)

    writer.writerows(
        ["net", "", name, role, domains_field(("net", name))]
        for name, role in data.nets.items()
    )
    writer.writerows(
        ["pin", instance, pin, role, domains_field(("pin", instance, pin))]
        for (instance, pin), role in data.pins.items()
    )
    writer.writerows(
        ["instance", name, "", role, domains_field(("instance", name))]
        for name, role in data.instances.items()
    )
