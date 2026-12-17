import type { NextConfig } from "next";

// Static export: the backend serves out/ itself, so the whole app is one container and one
// origin. That rules out server features (route handlers, middleware, next/image optimisation).
const nextConfig: NextConfig = {
  output: "export",
};

export default nextConfig;
