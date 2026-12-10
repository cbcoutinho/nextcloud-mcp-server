"""Human-readable byte sizes."""

_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB")


def format_bytes(num_bytes: int) -> str:
    """Render ``num_bytes`` in binary units with one decimal, e.g. ``1.5 GiB``.

    Values under 1024 are whole bytes (``0 B``, ``512 B``). Raises
    ``ValueError`` for a negative count, which is never a size.
    """
    if num_bytes < 0:
        raise ValueError(f"byte count must be >= 0, got {num_bytes}")
    if num_bytes < 1024:
        return f"{num_bytes} B"
    value = float(num_bytes)
    unit = _UNITS[0]
    for unit in _UNITS[1:]:
        value /= 1024
        # Step up while the rounded value would print as 1024.0 or more.
        if round(value, 1) < 1024 or unit == _UNITS[-1]:
            break
    return f"{value:.1f} {unit}"
