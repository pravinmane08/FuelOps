import * as Crypto from "expo-crypto";
import * as SecureStore from "expo-secure-store";
import * as WebBrowser from "expo-web-browser";
import { createNativeOidcPlatform } from "./native-oidc-platform-core.mjs";

// Native-only bindings. No issuer, client ID, token endpoint or credentials
// are configured here; the offline viewer remains the default app mode.
export const nativeOidcPlatform = createNativeOidcPlatform({
  secureStoreModule: SecureStore,
  cryptoModule: Crypto,
  webBrowserModule: WebBrowser,
});
