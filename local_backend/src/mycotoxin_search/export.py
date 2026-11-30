"""Formatting helpers for the local library's CSV and RIS exports."""


def csv_safe(value: object) -> str:
    s = str(value) if value is not None else ""
    return "'" + s if s and (s.lstrip().startswith(("=", "+", "-", "@")) or s.startswith(("\t", "\r", "\n"))) else s


def one_line(value: str) -> str:
    return " ".join(value.splitlines())
