/** @type {import('next').NextConfig} */
const nextConfig = {
  // Configure only a trusted mirror of this build's _next/static files.
  assetPrefix: process.env.STATIC_CDN_URL || undefined,
  images: { formats: ["image/webp"] },
  reactStrictMode: true,
  transpilePackages: ['postprocessing'],
};
module.exports = nextConfig;
