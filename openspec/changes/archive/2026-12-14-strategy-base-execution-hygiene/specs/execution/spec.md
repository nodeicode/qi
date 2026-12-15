# Spec Delta

## MODIFIED Requirements

### Requirement: Backtest fills

Backtest fills MUST be simulated inside the backtest venue's execution
client (`quant/venue/backtest.py`), the single backtest fill engine:
fills price on closed tradable bars, honor entry/exit timing rules, are
gated (entry window, direction, session), and record into the run ledger
from which the equity curve and performance metrics
(`Backtester.compute_equity_curve` / `calculate_performance_metrics`) are
computed. At end of run the backtest venue MUST force-close any remaining
open positions.

#### Scenario: Fill prices in tradable space
- **GIVEN** a backtest order for a signal bar
- **WHEN** the fill is simulated
- **THEN** it prices on the tradable close of the closed signal bar while the
  author body ran on adjusted bars

#### Scenario: Gated order not filled
- **GIVEN** an order outside the gate (entry window, direction, or session)
- **WHEN** submitted to the backtest venue
- **THEN** no fill is simulated and the decision record reports the rejection
