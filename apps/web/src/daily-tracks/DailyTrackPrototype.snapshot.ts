// PROTOTYPE ONLY. Momentum's seven holdings were read from the visible page on
// 2026-10-01. This is a frozen UI snapshot, never a live account or API response.
import type { PrototypeTrack } from "./DailyTrackPrototype";

const momentum: PrototypeTrack = {
  id: "track_2ef5c81a02d143289a43", status: "active",
  origin: { seed_run_id: "run_f320ecd25cf8484da105", strategy_session: "2026-09-16" },
  strategy_session: "2026-09-16", data_through_session: "2026-09-16", lag_sessions: 0,
  progress: { phase: "up_to_date" },
  observation: {
    net_asset_value_cny: "47733.89", cash_cny: "36182.89", net_return: 0,
    maximum_drawdown: 0, transaction_cost_cny: "0", session_count: 0,
    selection_interval: 5, returns: [],
    holdings: [
      { instrument_id: "600869.SH", shares: 100, market_value_cny: "2145.00", weight: .0449 },
      { instrument_id: "600227.SH", shares: 500, market_value_cny: "2000.00", weight: .0419 },
      { instrument_id: "600172.SH", shares: 100, market_value_cny: "1640.00", weight: .0344 },
      { instrument_id: "600722.SH", shares: 100, market_value_cny: "1595.00", weight: .0334 },
      { instrument_id: "003040.SZ", shares: 100, market_value_cny: "1569.00", weight: .0329 },
      { instrument_id: "600601.SH", shares: 100, market_value_cny: "1454.00", weight: .0305 },
      { instrument_id: "600127.SH", shares: 100, market_value_cny: "1148.00", weight: .0240 },
    ],
  },
};

// Comparative accounts and all return/history values in demo mode are synthetic.
// Reuse the observed codes purely to compare layout density across the variants.
function sample(id: string, seed: string, nav: number, cashFraction: number): PrototypeTrack {
  const invested = nav * (1 - cashFraction);
  const originalInvested = 11551;
  return { ...momentum, id, origin: { ...momentum.origin, seed_run_id: seed }, observation: {
    ...momentum.observation,
    net_asset_value_cny: nav.toFixed(2), cash_cny: (nav * cashFraction).toFixed(2),
    holdings: momentum.observation.holdings.map(position => ({ ...position,
      market_value_cny: (Number(position.market_value_cny) / originalInvested * invested).toFixed(2),
      weight: Number(position.market_value_cny) / originalInvested * (1 - cashFraction),
    })),
  } };
}

export const prototypeSnapshots = {
  current: [momentum],
  demo: [
    momentum,
    sample("prototype_reversal", "run_6233a0cd56154bfcac26", 108462.35, .31),
    sample("prototype_quality", "run_2c1da6c229c442a5b05b", 726904.80, .18),
  ],
};
