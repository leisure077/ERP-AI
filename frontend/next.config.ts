import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  async rewrites() {
    return [
      {
        source: "/api/:path*",
        // 显式用 127.0.0.1 而不是 localhost：Node 解析 localhost 可能走 ::1，
        // 与只监听 IPv4 的后端对不上，表现为 502 / ECONNREFUSED。
        destination: "http://127.0.0.1:8000/api/:path*",
      },
    ];
  },
};

export default nextConfig;
