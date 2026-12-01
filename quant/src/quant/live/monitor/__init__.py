"""Async trading monitor — the OpenTelemetry-backed emit hot path.

``quant.live.monitor.emit`` records ``Span``/heartbeat rows as OpenTelemetry
histograms (extra ``quant[otel]``); when that extra is absent it is a no-op.
Derived monitors (drift, reconciliation, dashboards) build on top of the rows
it exports. Import from submodules to avoid shadowing
``quant.live.monitor.emit``::

    from quant.live.monitor.emit import emit
"""

from quant.live.monitor.emit import emit as emit_event

__all__ = ["emit_event"]
