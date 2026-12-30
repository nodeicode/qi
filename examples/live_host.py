"""An example live host: credentials, configuration and supervision.

This file is a **host**, not SDK surface. Nothing in ``quant`` imports it and it
imports nothing private: Qi ships the pipeline and the primitives, and leaves
running a process — reading credentials, owning configuration, re-invoking a
strategy that returned, stopping on a signal — to the host that embeds it.

The recipe is five steps: build the broker clients from the environment,
construct the venue with them, construct the strategy with the data handler it
reads, configure telemetry, then run the strategy's own pipeline with
``asyncio.run(strategy.run(venue, stop=stop))`` in a loop the host controls.

Run it with paper credentials and an optional ``live_config.json``::

    ALPACA_PAPER_API_KEY=... ALPACA_PAPER_API_SECRET=... python examples/live_host.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import threading
import time
from pathlib import Path

from alpaca.trading.client import TradingClient

from quant.core import StrategyBase
from quant.data.data_handler import AlpacaDataHandler
from quant.instruments import EquityInstrument
from quant.live.monitor import configure_telemetry
from quant.strategies.example_equity.config import ExampleEquityConfig
from quant.strategies.example_equity.strategy import ExampleEquityStrategy
from quant.venue import AlpacaVenue

logger = logging.getLogger("live_host")

CONFIG_PATH = Path(os.environ.get("QI_HOST_CONFIG", "live_config.json"))
CONFIG_POLL_SECONDS = 30.0


def build_paper_clients() -> dict[str, TradingClient]:
    """Build the broker clients from the environment the host was started in.

    The venue never reads credentials, so the host does: one key/secret pair
    becomes one entry in the ledger the venue, its execution client and the data
    handler share. A second account is a second entry here.
    """
    key = os.environ.get("ALPACA_PAPER_API_KEY")
    secret = os.environ.get("ALPACA_PAPER_API_SECRET")
    if not key or not secret:
        raise SystemExit("set ALPACA_PAPER_API_KEY and ALPACA_PAPER_API_SECRET")
    return {"paper": TradingClient(api_key=key, secret_key=secret, paper=True)}


def apply_overrides(strategy: StrategyBase, path: Path) -> None:
    """Apply the ``{"config": {...}}`` overrides in a local JSON file.

    An unknown key is reported and skipped, and an unreadable or malformed file
    is logged and ignored, so a typo cannot stop a running strategy.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        logger.error("config %s unreadable (%s); keeping running values", path, exc)
        return
    if not isinstance(payload, dict):
        logger.error("config %s is not a JSON object; keeping running values", path)
        return
    config = getattr(strategy, "config", None)
    for key, value in (payload.get("config") or {}).items():
        if config is None or not hasattr(config, key):
            logger.warning("unknown config key %r skipped", key)
            continue
        setattr(config, key, value)
        logger.info("config %s=%r applied", key, value)


def poll_config(strategy: StrategyBase, stop: threading.Event) -> None:
    """Re-read the config file on the host's own timer until stopped."""
    while not stop.wait(timeout=CONFIG_POLL_SECONDS):
        apply_overrides(strategy, CONFIG_PATH)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    clients = build_paper_clients()
    # A data handler is data-only and reads its data credentials from the
    # environment (ALPACA_API_KEY / ALPACA_API_SECRET); this host's paper pair
    # stands in for them unless the operator set a separate data pair.
    os.environ.setdefault("ALPACA_API_KEY", os.environ["ALPACA_PAPER_API_KEY"])
    os.environ.setdefault("ALPACA_API_SECRET", os.environ["ALPACA_PAPER_API_SECRET"])
    # The host builds the handler and hands it to the strategy it constructs;
    # the venue serves no market data and holds no handler.
    handler = AlpacaDataHandler(clients=clients)
    # A strategy declares the venue its orders route on, so a live run declares
    # the live venue and a live-venue instrument (the shipped defaults describe
    # the backtest twin).
    config = ExampleEquityConfig(
        venue=AlpacaVenue.id,
        instruments=[EquityInstrument(symbol="SPY", venue=AlpacaVenue.id)],
    )
    strategy = ExampleEquityStrategy(config, bars=handler)
    venue = AlpacaVenue(clients=clients, strategies=[strategy])

    # One call configures metrics, logs and traces and returns the emit
    # callable; without the `quant[otel]` extra it returns None and every span
    # stays a no-op. MONITOR=0 is the hard off switch.
    emit = None
    if os.environ.get("MONITOR", "1") == "1":
        emit = configure_telemetry(loggers=(logger,))
    if emit is not None:
        strategy._monitor_emit = emit

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    threading.Thread(
        target=poll_config, args=(strategy, stop), name="config", daemon=True
    ).start()

    # A live fetch delivers the bars it can serve and returns once caught up, so
    # the host re-invokes the run; the strategy's own watermark keeps each pass
    # to newly closed bars. Qi supervises none of this.
    while not stop.is_set():
        asyncio.run(strategy.run(venue, stop=stop))
        time.sleep(1.0)


if __name__ == "__main__":
    main()
