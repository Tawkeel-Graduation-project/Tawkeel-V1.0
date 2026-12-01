import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  /* config options here */
  cacheComponents: true,
  partialPrefetching: true,
  // Tailwind runs through PostCSS (postcss.config.mjs), not a Turbopack loader rule.
};

export default nextConfig;
