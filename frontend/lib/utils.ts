import { clsx, type ClassValue } from "clsx";

export function cn(...inputs: ClassValue[]) {
  return clsx(inputs);
}

/**
 * Validate a post-authentication redirect target so only safe same-origin relative
 * paths (starting with a single "/") are accepted, blocking open redirects.
 */
export function sanitizeRedirectPath(
  rawRedirect: string | null | undefined,
  fallback = "/dashboard"
): string {
  if (!rawRedirect) return fallback;
  const candidate = rawRedirect.trim();
  if (!candidate || !candidate.startsWith("/") || candidate.startsWith("//") || candidate.startsWith("/\\")) {
    return fallback;
  }
  if (/[\x00-\x1f\s\\]/.test(candidate) || candidate.includes("://")) {
    return fallback;
  }
  try {
    const parsed = new URL(candidate, "http://asklytics.local");
    if (parsed.origin !== "http://asklytics.local") {
      return fallback;
    }
    const normalized = `${parsed.pathname}${parsed.search}${parsed.hash}`;
    if (!normalized.startsWith("/") || normalized.startsWith("//")) {
      return fallback;
    }
    return normalized;
  } catch {
    return fallback;
  }
}
