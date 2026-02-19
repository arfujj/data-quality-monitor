import re

IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_\.]*$")


def validate_identifier(name: str) -> str:
    if not name:
        raise ValueError("Identifier cannot be empty")
    if not IDENTIFIER_RE.match(name):
        raise ValueError(f"Invalid identifier: {name}")
    return name


def quote_identifier(name: str) -> str:
    validate_identifier(name)
    parts = name.split(".")
    return ".".join(f'"{part}"' for part in parts)
