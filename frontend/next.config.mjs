/**
 * API_ORIGIN (e.g. https://screener-api.onrender.com) builds the public, read-only site:
 * the browser calls /backend/* on this origin and the CDN proxies and caches it, so the
 * API needs no CORS setup and few requests reach it. Unset = local development.
 */
const apiOrigin = (process.env.API_ORIGIN ?? "").trim().replace(/\/+$/, "");

if (process.env.VERCEL && !apiOrigin) {
  throw new Error("Set API_ORIGIN to the Render API's URL in the Vercel project settings.");
}
if (apiOrigin && !/^https?:\/\/[^/]+$/.test(apiOrigin)) {
  throw new Error(`API_ORIGIN must be an origin like https://name.onrender.com, got "${apiOrigin}"`);
}

/** @type {import('next').NextConfig} */
const publicSite = {
  env: {
    NEXT_PUBLIC_READ_ONLY: "1",
    NEXT_PUBLIC_API_URL: "/backend",
    NEXT_PUBLIC_PREDICTION_API_URL: "/backend",
  },
  rewrites: async () => [{ source: "/backend/:path*", destination: `${apiOrigin}/:path*` }],
  // Local-only surfaces: the live paper trader and the LLM ranker.
  redirects: async () =>
    ["/trader", "/rank"].map((source) => ({ source, destination: "/", permanent: false })),
};

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  ...(apiOrigin ? publicSite : {}),
};

export default nextConfig;
