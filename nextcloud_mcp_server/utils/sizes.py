"""Human-readable byte sizes."""

_UNITS = ("KiB", "MiB", "GiB", "TiB", "PiB", "EiB")


def format_bytes(num_bytes: int) -> str:
    """Render a non-negative byte count in binary units with one decimal.

    ``0`` -> ``"0 B"``, ``1023`` -> ``"1023 B"``, ``1536`` -> ``"1.5 KiB"``,
    ``1610612736`` -> ``"1.5 GiB"``. Plain bytes carry no decimal.
    """
    if num_bytes < 0:
        raise ValueError(f"byte count must be non-negative, got {num_bytes}")
    if num_bytes < 1024:
        return f"{num_bytes} B"
    value = float(num_bytes)
    unit = _UNITS[0]
    for unit in _UNITS:
        value /= 1024
        # Step up while the rounded value would print as 1024.0 or more.
        if round(value, 1) < 1024 or unit == _UNITS[-1]:
            break
    return f"{value:.1f} {unit}"
