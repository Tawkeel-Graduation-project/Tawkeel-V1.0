import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Keep cacheComponents and partialPrefetching off: with them on, every page
  // returns 500 on Cloudflare Workers (OpenNext does not support them yet).
  // Tailwind runs through PostCSS (postcss.config.mjs), not a Turbopack loader rule.
};

export default nextConfig;
