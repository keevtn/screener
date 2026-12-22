/**
 * Price client (PRED_API :8001, /marketdata/prices) — cache-only latest quotes
 * from the parquet bar cache (no network fetch server-side). Uncached tickers are
 * absent from the map, so the UI renders them as "—" (never fabricated).
 */
import { FETCH_CACHE, PRED_API, READ_ONLY } from "@/lib/config";

export interface Quote {
  ticker: string;
  last: number;
  pct_change: number | null;
  vol_over_avg: number | null;
  as_of: string;
}

export async function fetchPrices(tickers: string[]): Promise<Map<string, Quote>> {
  const map = new Map<string, Quote>();
  const uniq = [...new Set(tickers.map((t) => t.toUpperCase()))].filter(Boolean);
  if (uniq.length === 0) return map;
  // The public API serves the whole quote map as one shared, cacheable response.
  const query = READ_ONLY && uniq.length > 20 ? "*" : uniq.join(",");
  try {
    const res = await fetch(`${PRED_API}/marketdata/prices?tickers=${query}`, {
      cache: FETCH_CACHE,
    });
    if (!res.ok) return map;
    const body = await res.json();
    for (const [t, q] of Object.entries((body.prices ?? {}) as Record<string, Quote>)) {
      map.set(t, q);
    }
  } catch {
    /* prediction API down -> no prices, UI shows "—" */
  }
  return map;
}
