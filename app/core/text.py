def clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("Недопустимый символ")
    return value.strip().replace("\r\n", "\n").replace("\r", "\n") or None
