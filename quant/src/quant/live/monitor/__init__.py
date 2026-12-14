"""Async trading monitor — the OpenTelemetry-backed emit hot path.

``quant.live.monitor.emit`` records ``Span`` rows as OpenTelemetry histograms
and ``quant.live.monitor.logs`` ships structured records (a
strategy's per-frame ``decision`` rows) plus bridged stdlib log lines as
OpenTelemetry log records — both on the ``quant[otel]`` extra, no-ops when
that extra is absent. Derived monitors (drift, reconciliation, dashboards)
build on top of the rows they export. Import from submodules to avoid
shadowing the modules' names (a documented re-export):

    from quant.live.monitor.emit import emit
    from quant.live.monitor.logs import install, emit as emit_log
"""
