"""Market-data provider adapters.

``AlpacaMarketDataProvider`` and ``DatabentoMarketDataProvider`` live in
sibling modules so importing this package never imports a broker SDK. The live
handler imports the one it needs from the module path.
"""

from quant.data.providers.base import MarketDataProvider

__all__ = ["MarketDataProvider"]
