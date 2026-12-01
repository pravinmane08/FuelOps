import { createDashboardReadClient, DashboardReadError } from "../web/dashboard-read-client.mjs";
export { DashboardReadError };
function fail(code) { throw new TypeError(code); }
function abortError() {
  const error = new Error("aborted");
  error.name = "AbortError";
  return error;
}
function accessTokenWithAbort(provider, signal) {
  if (!signal || typeof signal.addEventListener !== "function") {
    return Promise.resolve().then(() => provider({ signal }));
  }
  if (signal.aborted) return Promise.reject(abortError());
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (callback, value) => {
      if (settled) return;
      settled = true;
      signal.removeEventListener("abort", onAbort);
      callback(value);
    };
    const onAbort = () => finish(reject, abortError());
    signal.addEventListener("abort", onAbort, { once: true });
    if (signal.aborted) {
      onAbort();
      return;
    }
    Promise.resolve().then(() => provider({ signal })).then(
      (value) => finish(resolve, value),
      (error) => finish(reject,
        signal.aborted || (error && error.name === "AbortError") ? abortError() : error),
    );
  });
}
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
    if (options.signal && options.signal.aborted) throw abortError();
    let accessToken;
    try { accessToken = await accessTokenWithAbort(getAccessToken, options.signal); }
    catch (error) {
      if ((error && error.name === "AbortError") || (options.signal && options.signal.aborted)) {
        throw abortError();
      }
      throw new DashboardReadError(401);
    }
    if (options.signal && options.signal.aborted) throw abortError();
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
