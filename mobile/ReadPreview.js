import React, { useEffect, useMemo, useRef, useState } from "react";
import { Pressable, SafeAreaView, ScrollView, StyleSheet, Text, View } from "react-native";
import { fixture } from "../web/synthetic-data.mjs";
import { createReadClient, cursorsFor, initialHistory, loadPreview, moveHistory, statusFor } from "./read-client.mjs";
import { createSyntheticReadTransport, SYNTHETIC_ORIGIN } from "./synthetic-read-transport.mjs";

const client = createReadClient({
  origin: SYNTHETIC_ORIGIN,
  fetchImpl: createSyntheticReadTransport(fixture),
});
const PAGE_SIZE = 1;

function Action({ label, onPress, disabled = false, selected = false }) {
  return (
    <Pressable accessibilityRole="button" accessibilityLabel={label}
      accessibilityState={{ disabled, selected }} disabled={disabled} onPress={onPress}
      style={[styles.button, selected && styles.selected, disabled && styles.disabled]}>
      <Text style={styles.buttonText}>{label}</Text>
    </Pressable>
  );
}
function ScopeChoices({ title, items, selected, onSelect }) {
  return (
    <View style={styles.group}>
      <Text style={styles.label}>{title}</Text>
      <View style={styles.row}>
        {items.map((item) => (
          <Action key={item.id} label={item.label || item.id} selected={item.id === selected}
            onPress={() => onSelect(item.id)} />
        ))}
      </View>
    </View>
  );
}
function PageControls({ kind, history, page, onMove }) {
  const title = kind === "movements" ? "Movement" : "Shift";
  return (
    <View style={styles.row}>
      <Action label={title + " previous"} disabled={history[kind].length === 1}
        onPress={() => onMove(kind, "previous")} />
      <Action label={title + " next"} disabled={page?.next_cursor == null}
        onPress={() => onMove(kind, "next", page.next_cursor)} />
    </View>
  );
}
export default function ReadPreview({ onClose }) {
  const [stationId, setStationId] = useState(fixture.stations[0].id);
  const [productId, setProductId] = useState(fixture.stations[0].products[0].id);
  const [history, setHistory] = useState(initialHistory);
  const [result, setResult] = useState({ status: "loading", data: null });
  const generation = useRef(0);
  const station = fixture.stations.find((item) => item.id === stationId);
  const cursors = useMemo(() => cursorsFor(history), [history]);

  useEffect(() => {
    const current = ++generation.current;
    const controller = new AbortController();
    setResult({ status: "loading", data: null });
    loadPreview(client, stationId, productId, cursors, PAGE_SIZE, controller.signal)
      .then((data) => {
        if (current === generation.current && !controller.signal.aborted)
          setResult({ status: "ready", data });
      })
      .catch((error) => {
        if (current === generation.current && !controller.signal.aborted)
          setResult({ status: statusFor(error), data: null });
      });
    return () => controller.abort();
  }, [stationId, productId, cursors]);

  function selectStation(id) {
    generation.current += 1;
    const next = fixture.stations.find((item) => item.id === id);
    setResult({ status: "loading", data: null });
    setStationId(id);
    setProductId(next.products[0].id);
    setHistory(initialHistory());
  }
  function selectProduct(id) {
    generation.current += 1;
    setResult({ status: "loading", data: null });
    setProductId(id);
    setHistory(initialHistory());
  }
  function move(kind, direction, cursor) {
    generation.current += 1;
    setResult({ status: "loading", data: null });
    setHistory((previous) => moveHistory(previous, kind, direction, cursor));
  }
  const data = result.data;
  return (
    <SafeAreaView style={styles.safe}>
      <ScrollView contentContainerStyle={styles.page}>
        <View style={styles.hero}>
          <Text style={styles.heroTitle}>Mobile read preview</Text>
          <Text style={styles.heroText}>SYNTHETIC · READ ONLY · IN-MEMORY TRANSPORT</Text>
          <Action label="Back to offline viewer" onPress={onClose} />
        </View>
        <View style={styles.section}>
          <Text style={styles.heading}>Review scope</Text>
          <ScopeChoices title="Station" items={fixture.stations} selected={stationId} onSelect={selectStation} />
          <ScopeChoices title="Product" items={station.products} selected={productId} onSelect={selectProduct} />
          <Text accessibilityLiveRegion="polite" style={styles.muted}>
            {result.status === "loading" ? "Loading scoped read facts…" :
             result.status === "authentication" ? "Authentication required. No facts displayed." :
             result.status === "forbidden" ? "Access denied. No facts displayed." :
             result.status === "error" ? "Read preview unavailable. No facts displayed." :
             "Scoped read facts loaded"}
          </Text>
        </View>
        {data && (
          <>
            <View style={styles.section}>
              <Text style={styles.heading}>Balance</Text>
              <Text style={styles.value}>{data.balance.balance_litres} L</Text>
              <Text style={styles.muted}>Independent scoped balance · {data.balance.tenant}</Text>
            </View>
            <View style={styles.section}>
              <Text style={styles.heading}>Movement page</Text>
              {data.movements.items.length === 0 ? <Text style={styles.muted}>No movements</Text> :
                data.movements.items.map((item) => (
                  <View key={item.id} style={styles.fact}>
                    <Text style={styles.value}>{item.kind} · {item.quantity_litres} L</Text>
                    <Text style={styles.muted}>{item.reference} · {item.actor}</Text>
                  </View>
                ))}
              <PageControls kind="movements" history={history} page={data.movements} onMove={move} />
            </View>
            <View style={styles.section}>
              <Text style={styles.heading}>Shift page</Text>
              {data.shifts.items.length === 0 ? <Text style={styles.muted}>No shifts</Text> :
                data.shifts.items.map((item) => (
                  <View key={item.open.id} style={styles.fact}>
                    <Text style={styles.value}>{item.shift_id} · {item.state}</Text>
                    <Text style={styles.muted}>
                      {item.close ? "Cash variance ₹" + item.close.cash_variance_rupees : "Not closed"}
                    </Text>
                  </View>
                ))}
              <PageControls kind="shifts" history={history} page={data.shifts} onMove={move} />
            </View>
          </>
        )}
        <Text style={styles.muted}>Synthetic transport only · No network, token storage, commands or deployment</Text>
      </ScrollView>
    </SafeAreaView>
  );
}
const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: "#102b43" },
  page: { flexGrow: 1, backgroundColor: "#f3f6fa", padding: 16, gap: 14 },
  hero: { backgroundColor: "#102b43", borderRadius: 12, padding: 20, gap: 8 },
  heroTitle: { color: "#ffffff", fontSize: 26, fontWeight: "700" },
  heroText: { color: "#d5f3e9", fontSize: 12, fontWeight: "700" },
  section: { backgroundColor: "#ffffff", borderColor: "#d8e1eb", borderWidth: 1, borderRadius: 12, padding: 16, gap: 12 },
  heading: { color: "#14253b", fontSize: 20, fontWeight: "700" },
  group: { gap: 6 }, row: { flexDirection: "row", flexWrap: "wrap", gap: 8 },
  button: { backgroundColor: "#075e63", borderRadius: 8, paddingHorizontal: 12, paddingVertical: 10 },
  selected: { backgroundColor: "#123b56", borderColor: "#ffffff", borderWidth: 1 },
  disabled: { opacity: 0.45 }, buttonText: { color: "#ffffff", fontWeight: "600" },
  label: { color: "#52647a", fontSize: 14, fontWeight: "600" },
  value: { color: "#14253b", fontSize: 17, fontWeight: "700" },
  muted: { color: "#52647a", fontSize: 14 },
  fact: { backgroundColor: "#f3f6fa", borderRadius: 8, padding: 10, gap: 3 },
});
