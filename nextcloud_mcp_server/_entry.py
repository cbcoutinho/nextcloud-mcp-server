"""Console-script entry point that keeps its import graph empty.

``anyio.to_process`` re-runs the parent's ``__main__`` (the console script) in
every worker, so whatever this module imports is paid for by each PDF worker
(Deck #1474). Import ``cli`` only when the command really runs.
"""


def main() -> None:
    from nextcloud_mcp_server.cli import cli  # noqa: PLC0415

    cli()
