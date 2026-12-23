/**
 * The Claude connector's request, from the moment Claude sends the browser to
 * `/connect?request=…` until the person has answered (ADR-040).
 *
 * Kept in sessionStorage because signing in with Google or Apple leaves the
 * page and comes back on `/`: without it the request would be lost there.
 */
const KEY = "tangent.connect-request";

export const CONNECT_PATH = "/connect";

export function pendingConnectRequest(at: { pathname: string; search: string }): string | null {
  const fromUrl =
    at.pathname === CONNECT_PATH ? new URLSearchParams(at.search).get("request") : null;
  try {
    if (fromUrl) sessionStorage.setItem(KEY, fromUrl);
    return fromUrl ?? sessionStorage.getItem(KEY);
  } catch {
    return fromUrl; // storage refused: the request survives as long as the URL does
  }
}

export function clearConnectRequest(): void {
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    /* nothing was kept */
  }
}
