"""The document viewer MCP App (ADR-043): view.html, its tools and vendored pdf.js.

The viewer is part of the semantic feature set: on a core install (no
``semantic`` extra) it is not offered. Its chunk reads used to import
``qdrant_client`` directly, and that failing import kept it out. They now go
through the store-neutral factory, which imports on a core install, so this
gate keeps the old boundary explicit: it raises ``ModuleNotFoundError`` before
``tools.py`` loads ``vector.store`` or ``document_processors``, and
``register_core_views`` (and the plugin API's lazy viewer names) skip the view
as before. ``tests/unit/test_core_import_boundary.py`` guards it.
"""

import importlib.util

# fastembed ships only with the semantic extra, whatever the vector backend.
if importlib.util.find_spec("fastembed") is None:  # pragma: no cover - core only
    raise ModuleNotFoundError("No module named 'fastembed'", name="fastembed")
