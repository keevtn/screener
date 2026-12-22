/**
 * Central API base URLs and the public-site switch.
 *
 * Local development runs two backends: NEWS_API (GET /api/news, :8000) and PRED_API
 * (everything else, :8001). Override them in frontend/.env.local with
 * NEXT_PUBLIC_API_URL / NEXT_PUBLIC_PREDICTION_API_URL.
 *
 * The public site sets only API_ORIGIN (see next.config.mjs). That points both bases at
 * the same-origin /backend proxy and turns READ_ONLY on: no write controls, no push
 * streams or live quotes, slow polling, and responses may come from the HTTP cache.
 */
export const NEWS_API = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
export const PRED_API = process.env.NEXT_PUBLIC_PREDICTION_API_URL ?? "http://localhost:8001";
export const READ_ONLY = process.env.NEXT_PUBLIC_READ_ONLY === "1";

/** Published data moves every ~30 minutes, so visitors poll far less than a local desk. */
export const pollMs = (ms: number): number => (READ_ONLY ? 300_000 : ms);

export const FETCH_CACHE: RequestCache = READ_ONLY ? "default" : "no-store";

export const API_DOWN = READ_ONLY
  ? "The data service isn't answering. It sleeps when idle and can take a minute to wake; reload shortly."
  : "Prediction API not reachable on :8001 — start it with scripts/serve_api.py.";
