"""Keep user-controlled spreadsheet cells as text."""
import re
import unicodedata


def csv_cell(value, numeric=False):
    if value is None:
        return ""
    text = str(value)
    if numeric and re.fullmatch(r"-?[0-9]+", text):
        return text
    normalized = unicodedata.normalize("NFKC", text)
    first = normalized.lstrip("\ufeff \t\r\n\v\f").lstrip()
    if first.startswith(("=", "+", "-", "@")) or (text and ord(text[0]) < 32):
        return "'" + text
    return text
