import { MetadataRoute } from "next";
import { headers } from "next/headers";

export const dynamic = "force-dynamic";

function resolveBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_SITE_URL?.trim();
  if (configured) {
    return configured.replace(/\/+$/, "");
  }
  try {
    const reqHeaders = headers();
    const host = reqHeaders.get("x-forwarded-host") || reqHeaders.get("host");
    if (host) {
      const proto =
        reqHeaders.get("x-forwarded-proto") ||
        (host.startsWith("localhost") || host.startsWith("127.0.0.1") ? "http" : "https");
      return `${proto}://${host}`;
    }
  } catch {
    // Fallback to root-relative sitemap path when request headers are unavailable
  }
  return "";
}

export default function robots(): MetadataRoute.Robots {
  const baseUrl = resolveBaseUrl();

  return {
    rules: [
      {
        userAgent: "*",
        allow: "/",
        disallow: ["/api/", "/_next/"],
      },
    ],
    sitemap: baseUrl ? `${baseUrl}/sitemap.xml` : "/sitemap.xml",
  };
}

