import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  SafeAreaView,
  ScrollView,
  StatusBar,
  StyleSheet,
  Text,
  View,
  Pressable,
} from "react-native";
import { fixture } from "../web/synthetic-data.mjs";
import { formatLitres, formatRupees } from "../web/model.mjs";
import { initialSelection, selectProduct, selectShift, selectStation, viewFor } from "./selection.mjs";
import { DashboardReadError } from "./dashboard-read-client.mjs";
import { nativeOidcPlatform } from "./native-oidc-platform.mjs";
import {
  getMobileDashboardClient,
  getMobileDashboardConnectivity,
  subscribeMobileDashboard,
  subscribeMobileConnectivity,
} from "./dashboard-runtime.mjs";

// Bundle native PKCE platform adapters without configuring or starting authentication.
void nativeOidcPlatform;

function Choices({ title, items, selected, onSelect }) {
  return (
    <View style={styles.group}>
      <Text style={styles.label}>{title}</Text>
      <View accessibilityRole="radiogroup" style={styles.choices}>
        {items.map((item) => {
          const active = item.id === selected;
          return (
            <Pressable
              key={item.id}
              accessibilityRole="radio"
              accessibilityLabel={item.label || item.id}
              accessibilityState={{ selected: active }}
              onPress={() => onSelect(item.id)}
              style={({ pressed }) => [styles.choice, active && styles.choiceActive, pressed && styles.pressed]}
            >
              <Text style={[styles.choiceText, active && styles.choiceTextActive]}>{item.label || item.id}</Text>
            </Pressable>
          );
        })}
      </View>
    </View>
  );
}

function Fact({ label, value }) {
  return (
    <View style={styles.fact}>
      <Text style={styles.label}>{label}</Text>
      <Text style={styles.value}>{value}</Text>
    </View>
  );
}

function emptyApiState(status = "idle", error = null) {
  return {
    status,
    error,
    balance: null,
    movements: [],
    shifts: [],
    movementCursor: null,
    shiftCursor: null,
    loadingMore: null,
    pageError: null,
  };
}

function apiErrorMessage(error) {
  if (error instanceof DashboardReadError && error.status === 401) {
    return "Authentication required. Sign in through the configured native identity provider.";
  }
  if (error instanceof DashboardReadError && error.status === 403) {
    return "This station is not authorized for the current account.";
  }
  if (error instanceof DashboardReadError && error.status === 503) {
    return "Dashboard service temporarily unavailable. Try again later.";
  }
  return "Dashboard API unavailable. Check the connection and try again.";
}

function apiLitres(value) {
  return value + " L";
}

function apiRupees(value) {
  return "₹" + value;
}

export default function App() {
  const [selection, setSelection] = useState(() => {
    try { return initialSelection(fixture); } catch { return null; }
  });
  const [mode, setMode] = useState("offline");
  const [apiData, setApiData] = useState(() => emptyApiState());
  const [apiShiftId, setApiShiftId] = useState(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [runtimeRevision, setRuntimeRevision] = useState(0);
  const [connectivity, setConnectivity] = useState(() => getMobileDashboardConnectivity());
  const requestGeneration = useRef(0);
  const paginationController = useRef(null);
  const view = useMemo(() => {
    try { return viewFor(fixture, selection); } catch { return null; }
  }, [selection]);

  useEffect(() => subscribeMobileDashboard(() => {
    setApiData(emptyApiState(getMobileDashboardClient() ? "loading" : "unconfigured"));
    setApiShiftId(null);
    setRuntimeRevision((current) => current + 1);
  }), []);

  useEffect(() => subscribeMobileConnectivity(setConnectivity), []);

  useEffect(() => {
    if (mode !== "api" || !selection) return undefined;
    const generation = requestGeneration.current + 1;
    requestGeneration.current = generation;
    const controller = new AbortController();
    const cleanup = () => {
      controller.abort();
      if (paginationController.current) {
        paginationController.current.abort();
        paginationController.current = null;
      }
      if (requestGeneration.current === generation) requestGeneration.current++;
    };
    const client = getMobileDashboardClient();
    setApiShiftId(null);

    if (connectivity === "offline") {
      setApiData(emptyApiState("offline"));
      return cleanup;
    }

    setApiData(emptyApiState(client ? "loading" : "unconfigured"));
    if (!client) return cleanup;

    Promise.all([
      client.readBalance(selection.station, selection.product, controller.signal),
      client.readMovements(selection.station, selection.product, { limit: 25, signal: controller.signal }),
      client.readShifts(selection.station, selection.product, { limit: 25, signal: controller.signal }),
    ]).then(([balance, movementPage, shiftPage]) => {
      if (requestGeneration.current !== generation) return;
      setApiData({
        status: "ready",
        error: null,
        balance,
        movements: movementPage.items,
        shifts: shiftPage.items,
        movementCursor: movementPage.next_cursor,
        shiftCursor: shiftPage.next_cursor,
        loadingMore: null,
        pageError: null,
      });
      setApiShiftId(shiftPage.items.length ? shiftPage.items[0].shift_id : null);
    }).catch((error) => {
      if (requestGeneration.current !== generation || error.name === "AbortError") return;
      setApiData(emptyApiState("error", apiErrorMessage(error)));
    });

    return cleanup;
  }, [mode, selection && selection.station, selection && selection.product, reloadKey, runtimeRevision, connectivity]);

  async function loadMore(kind) {
    const client = getMobileDashboardClient();
    if (!client || apiData.status !== "ready" || apiData.loadingMore || paginationController.current) return;
    const cursor = kind === "movements" ? apiData.movementCursor : apiData.shiftCursor;
    if (cursor === null) return;
    const generation = requestGeneration.current;
    const controller = new AbortController();
    paginationController.current = controller;
    setApiData((current) => ({ ...current, loadingMore: kind, pageError: null }));
    try {
      const options = { after: cursor, limit: 25, signal: controller.signal };
      const page = kind === "movements"
        ? await client.readMovements(selection.station, selection.product, options)
        : await client.readShifts(selection.station, selection.product, options);
      if (requestGeneration.current !== generation || controller.signal.aborted) return;
      setApiData((current) => ({
        ...current,
        movements: kind === "movements" ? current.movements.concat(page.items) : current.movements,
        shifts: kind === "shifts" ? current.shifts.concat(page.items) : current.shifts,
        movementCursor: kind === "movements" ? page.next_cursor : current.movementCursor,
        shiftCursor: kind === "shifts" ? page.next_cursor : current.shiftCursor,
        loadingMore: null,
        pageError: null,
      }));
    } catch (error) {
      if (requestGeneration.current !== generation || controller.signal.aborted ||
          error.name === "AbortError") return;
      setApiData((current) => ({
        ...current,
        loadingMore: null,
        pageError: kind === "movements"
          ? "Could not load the next movement page. Previously loaded facts remain visible."
          : "Could not load the next shift page. Previously loaded facts remain visible.",
      }));
    } finally {
      if (paginationController.current === controller) paginationController.current = null;
    }
  }

  if (!view) {
    return (
      <SafeAreaView style={styles.safe}>
        <View style={styles.page} accessibilityRole="alert">
          <Text style={styles.heading}>Synthetic mobile viewer unavailable</Text>
          <Text style={styles.label}>Fixture validation failed. No facts are displayed.</Text>
        </View>
      </SafeAreaView>
    );
  }

  const closed = view.close;
  const shiftLedger = closed ? closed.ledgerDispensedMilli : view.movements
    .filter((item) => item.kind === "DISPENSE" && item.reference === view.shift.id)
    .reduce((total, item) => total + item.quantityMilli, 0);
  const selectedApiShift = apiData.shifts.find((item) => item.shift_id === apiShiftId) ||
    apiData.shifts[0] || null;

  return (
    <SafeAreaView style={styles.safe}>
      <StatusBar barStyle="light-content" backgroundColor="#102b43" />
      <ScrollView contentContainerStyle={styles.page}>
        <View style={styles.hero}>
          <Text style={styles.eyebrow}>FUELOPS / MOBILE REFERENCE</Text>
          <Text style={styles.heroTitle}>Station dashboard</Text>
          <Text style={styles.heroText}>SYNTHETIC DATA · READ ONLY</Text>
        </View>
        <View style={styles.section}>
          <Text style={styles.heading}>Dashboard mode</Text>
          <View style={styles.choices}>
            <Pressable
              accessibilityRole="button"
              accessibilityState={{ selected: mode === "offline" }}
              onPress={() => setMode("offline")}
              style={[styles.modeChoice, mode === "offline" && styles.modeChoiceActive]}
            >
              <Text style={[styles.choiceText, mode === "offline" && styles.choiceTextActive]}>
                Offline synthetic viewer
              </Text>
            </Pressable>
            <Pressable
              accessibilityRole="button"
              accessibilityState={{ selected: mode === "api" }}
              onPress={() => setMode("api")}
              style={[styles.modeChoice, mode === "api" && styles.modeChoiceActive]}
            >
              <Text style={[styles.choiceText, mode === "api" && styles.choiceTextActive]}>
                Authenticated API preview
              </Text>
            </Pressable>
          </View>
        </View>
        <View style={styles.section}>
          <Text style={styles.heading}>Review scope</Text>
          <Choices title="Station" items={fixture.stations} selected={selection.station}
            onSelect={(id) => setSelection(selectStation(fixture, selection, id))} />
          <Choices title="Product" items={view.station.products} selected={selection.product}
            onSelect={(id) => setSelection(selectProduct(fixture, selection, id))} />
          {mode === "offline" ? (
            <>
              <Choices title="Shift" items={view.station.shifts.filter((item) => item.product === selection.product)}
                selected={selection.shift} onSelect={(id) => setSelection(selectShift(fixture, selection, id))} />
              <Text accessibilityLiveRegion="polite" style={styles.muted}>
                {view.tenant} · {view.station.label} · {view.product.label} · {view.state}
              </Text>
            </>
          ) : (
            <Text accessibilityLiveRegion="polite" style={styles.muted}>
              Synthetic scope selector · {view.station.label} · {view.product.label}
            </Text>
          )}
        </View>

        {mode === "offline" ? (
          <>
            <View style={styles.section}>
              <Text style={styles.heading}>Stock ledger</Text>
              <Fact label="Receipts" value={formatLitres(view.receiptsMilli)} />
              <Fact label="Dispensed" value={formatLitres(view.dispensedMilli)} />
              <Fact label="Balance" value={formatLitres(view.balanceMilli)} />
              <Text style={styles.label}>Scoped movement facts</Text>
              {view.movements.length === 0 ? <Text style={styles.muted}>No movements</Text> :
                view.movements.map((item) => (
                  <View key={item.id} style={styles.movement}>
                    <Text style={styles.value}>{item.id} · {item.kind}</Text>
                    <Text style={styles.muted}>{formatLitres(item.quantityMilli)} · {item.reference}</Text>
                  </View>
                ))}
            </View>
            <View style={styles.section}>
              <Text style={styles.heading}>Shift reconciliation · {view.state}</Text>
              <Fact label="Opening meter" value={formatLitres(view.shift.open.openingMeterMilli)} />
              <Fact label="Shift ledger dispensed" value={formatLitres(shiftLedger)} />
              <Fact label="Meter volume" value={closed ? formatLitres(closed.meterVolumeMilli) : "Not closed"} />
              <Fact label="Volume variance" value={closed ? formatLitres(closed.volumeVarianceMilli) : "Not closed"} />
              <Fact label="Expected cash" value={closed ? formatRupees(closed.expectedPaise) : "Not closed"} />
              <Fact label="Collected cash" value={closed ? formatRupees(closed.collectedPaise) : "Not closed"} />
              <Fact label="Cash variance" value={closed ? formatRupees(closed.cashVariancePaise) : "Not closed"} />
              <Fact label="Approval actor" value={view.shift.approval ? view.shift.approval.actor : "Not approved"} />
            </View>
          </>
        ) : (
          <View style={styles.section}>
            <Text style={styles.heading}>Authenticated dashboard API</Text>
            <Text style={styles.muted}>
              Read-only balance, movement and shift pages. No stock or shift commands are available.
            </Text>
            {apiData.status === "loading" ? (
              <Text accessibilityLiveRegion="polite" style={styles.muted}>Loading dashboard data…</Text>
            ) : null}
            {apiData.status === "unconfigured" ? (
              <View accessibilityRole="alert" style={styles.alert}>
                <Text style={styles.errorText}>
                  Authenticated API is not configured. The native app must inject a trusted short-lived
                  session provider before this preview can connect. No facts are displayed.
                </Text>
              </View>
            ) : null}
            {apiData.status === "offline" ? (
              <View accessibilityRole="alert" style={styles.alert}>
                <Text style={styles.errorText}>
                  Device is offline. Authenticated API reads are paused. Switch to the Offline synthetic
                  viewer to continue reviewing local sample facts.
                </Text>
              </View>
            ) : null}
            {apiData.status === "error" ? (
              <View accessibilityRole="alert" style={styles.alert}>
                <Text style={styles.errorText}>{apiData.error}</Text>
                <Pressable accessibilityRole="button" onPress={() => setReloadKey((value) => value + 1)}
                  style={styles.action}>
                  <Text style={styles.actionText}>Retry</Text>
                </Pressable>
              </View>
            ) : null}
            {apiData.status === "ready" ? (
              <>
                <Text style={styles.label}>Current stock balance</Text>
                <Fact label="Balance" value={apiLitres(apiData.balance.balance_litres)} />
                <Text style={styles.label}>Movement facts</Text>
                {apiData.movements.length === 0 ? (
                  <Text style={styles.muted}>No movements returned for this station and product.</Text>
                ) : apiData.movements.map((item) => (
                  <View key={item.id} style={styles.movement}>
                    <Text style={styles.value}>{item.id} · {item.kind}</Text>
                    <Text style={styles.muted}>{apiLitres(item.quantity_litres)} · {item.reference}</Text>
                  </View>
                ))}
                {apiData.movementCursor !== null ? (
                  <Pressable accessibilityRole="button" disabled={apiData.loadingMore !== null}
                    onPress={() => loadMore("movements")}
                    style={[styles.action, apiData.loadingMore !== null && styles.actionDisabled]}>
                    <Text style={styles.actionText}>
                      {apiData.loadingMore === "movements" ? "Loading movements…" : "Load more movements"}
                    </Text>
                  </Pressable>
                ) : null}
                <Text style={styles.label}>Shift lifecycle</Text>
                {apiData.shifts.length === 0 ? (
                  <Text style={styles.muted}>No shifts returned for this station and product.</Text>
                ) : (
                  <Choices title="Shift" items={apiData.shifts.map((item) => ({
                    id: item.shift_id,
                    label: item.shift_id + " · " + item.state,
                  }))} selected={selectedApiShift ? selectedApiShift.shift_id : null}
                    onSelect={setApiShiftId} />
                )}
                {selectedApiShift ? (
                  <View style={styles.apiShift}>
                    <Text style={styles.value}>Shift {selectedApiShift.shift_id} · {selectedApiShift.state}</Text>
                    <Fact label="Opening meter" value={apiLitres(selectedApiShift.open.opening_meter_litres)} />
                    <Fact label="Meter volume" value={selectedApiShift.close
                      ? apiLitres(selectedApiShift.close.meter_volume_litres) : "Not closed"} />
                    <Fact label="Volume variance" value={selectedApiShift.close
                      ? apiLitres(selectedApiShift.close.volume_variance_litres) : "Not closed"} />
                    <Fact label="Expected cash" value={selectedApiShift.close
                      ? apiRupees(selectedApiShift.close.expected_rupees) : "Not closed"} />
                    <Fact label="Collected cash" value={selectedApiShift.close
                      ? apiRupees(selectedApiShift.close.collected_rupees) : "Not closed"} />
                    <Fact label="Cash variance" value={selectedApiShift.close
                      ? apiRupees(selectedApiShift.close.cash_variance_rupees) : "Not closed"} />
                    <Fact label="Approval actor" value={selectedApiShift.approval
                      ? selectedApiShift.approval.actor : "Not approved"} />
                  </View>
                ) : null}
                {apiData.shiftCursor !== null ? (
                  <Pressable accessibilityRole="button" disabled={apiData.loadingMore !== null}
                    onPress={() => loadMore("shifts")}
                    style={[styles.action, apiData.loadingMore !== null && styles.actionDisabled]}>
                    <Text style={styles.actionText}>
                      {apiData.loadingMore === "shifts" ? "Loading shifts…" : "Load more shifts"}
                    </Text>
                  </Pressable>
                ) : null}
                {apiData.pageError ? (
                  <Text accessibilityLiveRegion="polite" style={styles.errorText}>{apiData.pageError}</Text>
                ) : null}
              </>
            ) : null}
          </View>
        )}
        <Text style={styles.footer}>
          {mode === "offline"
            ? "Offline fixture viewer · No API calls, authentication, writes or deployment"
            : "Authenticated API preview · GET only · No token persistence or write commands"}
        </Text>
      </ScrollView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: "#102b43" },
  page: { flexGrow: 1, backgroundColor: "#f3f6fa", padding: 16, gap: 14 },
  hero: { backgroundColor: "#102b43", borderRadius: 12, padding: 20, gap: 8 },
  eyebrow: { color: "#c4dce7", fontSize: 12, fontWeight: "700", letterSpacing: 1 },
  heroTitle: { color: "#ffffff", fontSize: 28, fontWeight: "700" },
  heroText: { color: "#d5f3e9", fontSize: 13, fontWeight: "700" },
  section: { backgroundColor: "#ffffff", borderColor: "#d8e1eb", borderWidth: 1, borderRadius: 12, padding: 16, gap: 12 },
  heading: { color: "#14253b", fontSize: 20, fontWeight: "700" },
  group: { gap: 6 },
  choices: { flexDirection: "row", flexWrap: "wrap", gap: 8 },
  choice: { borderColor: "#9eafc0", borderWidth: 1, borderRadius: 8, paddingHorizontal: 12, paddingVertical: 10 },
  modeChoice: { borderColor: "#9eafc0", borderWidth: 1, borderRadius: 8, paddingHorizontal: 12, paddingVertical: 10 },
  modeChoiceActive: { backgroundColor: "#075e63", borderColor: "#075e63" },
  choiceActive: { backgroundColor: "#075e63", borderColor: "#075e63" },
  pressed: { opacity: 0.75 },
  choiceText: { color: "#14253b", fontWeight: "600" },
  choiceTextActive: { color: "#ffffff" },
  label: { color: "#52647a", fontSize: 14, fontWeight: "600" },
  value: { color: "#14253b", fontSize: 17, fontWeight: "700" },
  fact: { borderBottomColor: "#d8e1eb", borderBottomWidth: 1, paddingBottom: 8, gap: 3 },
  movement: { backgroundColor: "#f3f6fa", borderRadius: 8, padding: 10, gap: 3 },
  apiShift: { backgroundColor: "#f3f6fa", borderRadius: 8, padding: 10, gap: 8 },
  muted: { color: "#52647a", fontSize: 14 },
  alert: { backgroundColor: "#fff3e8", borderRadius: 8, padding: 12, gap: 8 },
  errorText: { color: "#8a321f", fontSize: 14 },
  action: { alignSelf: "flex-start", backgroundColor: "#075e63", borderRadius: 8, paddingHorizontal: 14, paddingVertical: 10 },
  actionDisabled: { opacity: 0.55 },
  actionText: { color: "#ffffff", fontWeight: "700" },
  footer: { color: "#52647a", fontSize: 13, paddingBottom: 12 },
});
