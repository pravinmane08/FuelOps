import { createDashboardReadClient, DashboardReadError } from "../web/dashboard-read-client.mjs";
export { DashboardReadError };
function fail(code) { throw new TypeError(code); }
function validAccessToken(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 8192 &&
    value.trim() === value && !/^Bearer\s/i.test(value) &&
    !/[\s\u0000-\u001f\u007f]/.test(value);
}
export function createMobileDashboardReadClient({ origin, getAccessToken, fetchImpl = globalThis.fetch }) {
  if (typeof fetchImpl !== "function") fail("invalid_fetch");
  if (typeof getAccessToken !== "function") fail("invalid_access_token_provider");
  let base;
  try { base = new URL(origin); } catch { fail("invalid_origin"); }
  if (base.protocol !== "https:" || base.origin !== origin || base.username ||
      base.password || base.search || base.hash) fail("https_origin_required");
  const authenticatedFetch = async (url, options = {}) => {
    if (options.method !== "GET") fail("read_only_client");
    const requestUrl = new URL(url);
    if (requestUrl.origin !== base.origin) fail("invalid_origin");
    let accessToken;
    try { accessToken = await getAccessToken({ signal: options.signal }); }
    catch (error) {
      if (error && error.name === "AbortError") throw error;
      throw new DashboardReadError(401);
    }
    if (!validAccessToken(accessToken)) throw new DashboardReadError(401);
    return fetchImpl(requestUrl.href, {
      method: "GET",
      headers: { Accept: "application/json", Authorization: "Bearer " + accessToken },
      cache: "no-store",
      redirect: "error",
      signal: options.signal,
    });
  };
  return createDashboardReadClient({ origin: base.origin, fetchImpl: authenticatedFetch });
}
