"""Search an evidence package for the names and texts of the store it was made from.

`store_strings` gathers every text of a store: each value of a text column, each item of
a list column, and each key and text value inside a JSON column. `package_texts` gathers
every text a package holds: each Parquet cell (list items too), the key-value metadata of
each Parquet file, and each key and text value of each JSON file. `find_leaks` reports
each store string that occurs inside a package text, and each long one that occurs in the
raw bytes of a JSON file or of the footer of a Parquet file. The pages of a Parquet file
are compressed: a text in them shows only in the decoded cells.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from fieldkit.model import TABLES
from fieldkit.store import Store

# A store string at least this long is also searched in the raw bytes of the files.
RAW_MIN_LENGTH = 8


def json_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from json_strings(item)


def store_strings(store: Store) -> set[str]:
    found: set[str] = set()
    with store.connect() as connection:
        for spec in TABLES:
            for column in spec.schema.names:
                kind = str(spec.schema.field(column).type)
                if kind not in ("string", "list<item: string>"):
                    continue
                rows = connection.execute(
                    f"SELECT DISTINCT {column} FROM {spec.name} WHERE {column} IS NOT NULL"
                ).fetchall()
                for (value,) in rows:
                    if isinstance(value, list):
                        found.update(value)
                    elif column in spec.json_columns:
                        found.update(json_strings(json.loads(value)))
                        found.add(value)
                    else:
                        found.add(value)
    return found


def package_texts(root: Path) -> dict[str, set[str]]:
    """Every distinct text of a package, with the files it is in."""
    texts: dict[str, set[str]] = {}

    def add(where: str, values: Iterable[Any]) -> None:
        for value in values:
            if isinstance(value, str):
                texts.setdefault(value, set()).add(where)

    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        where = str(path.relative_to(root))
        if path.suffix == ".parquet":
            metadata = pq.read_metadata(path).metadata or {}
            for key, value in metadata.items():
                if key == b"ARROW:schema":
                    # A serialised schema in base64: its texts are the names of the columns.
                    add(where, [field.name for field in pq.read_schema(path)])
                    continue
                add(where, (key.decode(errors="replace"), value.decode(errors="replace")))
            for column in pq.read_table(path).columns:
                values = column.to_pylist()
                add(where, (item for value in values if isinstance(value, list) for item in value))
                add(where, set(values) if not str(column.type).startswith("list") else ())
        elif path.suffix == ".json":
            add(where, json_strings(json.loads(path.read_text())))
        else:
            add(where, [path.read_bytes().decode(errors="replace")])
    return texts


def raw_bytes(root: Path) -> dict[str, bytes]:
    """The JSON files of a package, and the footer of each Parquet file, as bytes."""
    found = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        if path.suffix == ".parquet":
            length = int.from_bytes(data[-8:-4], "little")
            data = data[-8 - length :]
        found[str(path.relative_to(root))] = data
    return found


_HEX = re.compile(r"[0-9a-f]+")


def find_leaks(root: Path, secrets: Iterable[str]) -> list[tuple[str, str]]:
    """The secrets that occur in the package, each with where.

    Most texts of a package are pseudonyms, in hex. A secret that is not all hex cannot
    occur inside one, so it is searched in the other texts only.
    """
    texts = package_texts(root)
    hex_blob = "\n".join(text for text in texts if _HEX.fullmatch(text))
    other = [text for text in texts if not _HEX.fullmatch(text)]
    other_blob = "\n".join(other)
    raw = raw_bytes(root)
    grams = {
        data[start : start + RAW_MIN_LENGTH]
        for data in raw.values()
        for start in range(len(data) - RAW_MIN_LENGTH + 1)
    }
    leaks = []
    for secret in secrets:
        if not secret:
            continue
        if secret in other_blob or (_HEX.fullmatch(secret) and secret in hex_blob):
            leaks.extend(
                (secret, where)
                for text, places in texts.items()
                if secret in text
                for where in sorted(places)
            )
        encoded = secret.encode()
        if len(encoded) >= RAW_MIN_LENGTH and encoded[:RAW_MIN_LENGTH] in grams:
            leaks.extend((secret, where) for where, data in raw.items() if encoded in data)
    return leaks
