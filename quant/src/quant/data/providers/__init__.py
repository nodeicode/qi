"""Provider adapters for the data layer.

A provider wraps one vendor/service and maps its endpoints into the canonical
shapes the generic data primitives consume.  Nothing here is imported by
``import quant.data`` unless a caller asks for it, so the base install stays
vendor-free.
"""

from __future__ import annotations

from quant.data.providers.alpaca import AlpacaQuoteSource

__all__ = ["AlpacaQuoteSource"]
