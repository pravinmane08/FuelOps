import React, { useMemo, useState } from "react";
import { SafeAreaView, ScrollView, StatusBar, StyleSheet, Text, View, Pressable } from "react-native";
import { fixture } from "../web/synthetic-data.mjs";
import { formatLitres, formatRupees } from "../web/model.mjs";
import { initialSelection, selectProduct, selectShift, selectStation, viewFor } from "./selection.mjs";
import ReadPreview from "./ReadPreview.js";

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

export default function App() {
  const [showReadPreview, setShowReadPreview] = useState(false);
  const [selection, setSelection] = useState(() => {
    try { return initialSelection(fixture); } catch { return null; }
  });
  const view = useMemo(() => {
    try { return viewFor(fixture, selection); } catch { return null; }
  }, [selection]);

  if (showReadPreview) return <ReadPreview onClose={() => setShowReadPreview(false)} />;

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
  return (
    <SafeAreaView style={styles.safe}>
      <StatusBar barStyle="light-content" backgroundColor="#102b43" />
      <ScrollView contentContainerStyle={styles.page}>
        <View style={styles.hero}>
          <Text style={styles.eyebrow}>FUELOPS / MOBILE REFERENCE</Text>
          <Text style={styles.heroTitle}>Station dashboard</Text>
          <Text style={styles.heroText}>SYNTHETIC DATA · READ ONLY</Text>
          <Pressable accessibilityRole="button" accessibilityLabel="Open synthetic read preview"
            onPress={() => setShowReadPreview(true)} style={styles.choice}>
            <Text style={styles.choiceTextActive}>Open synthetic read preview</Text>
          </Pressable>
        </View>
        <View style={styles.section}>
          <Text style={styles.heading}>Review scope</Text>
          <Choices title="Station" items={fixture.stations} selected={selection.station}
            onSelect={(id) => setSelection(selectStation(fixture, selection, id))} />
          <Choices title="Product" items={view.station.products} selected={selection.product}
            onSelect={(id) => setSelection(selectProduct(fixture, selection, id))} />
          <Choices title="Shift" items={view.station.shifts.filter((item) => item.product === selection.product)}
            selected={selection.shift} onSelect={(id) => setSelection(selectShift(fixture, selection, id))} />
          <Text accessibilityLiveRegion="polite" style={styles.muted}>
            {view.tenant} · {view.station.label} · {view.product.label} · {view.state}
          </Text>
        </View>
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
        <Text style={styles.footer}>Offline fixture viewer · No API calls, authentication, writes or deployment</Text>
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
  choiceActive: { backgroundColor: "#075e63", borderColor: "#075e63" },
  pressed: { opacity: 0.75 },
  choiceText: { color: "#14253b", fontWeight: "600" },
  choiceTextActive: { color: "#ffffff" },
  label: { color: "#52647a", fontSize: 14, fontWeight: "600" },
  value: { color: "#14253b", fontSize: 17, fontWeight: "700" },
  fact: { borderBottomColor: "#d8e1eb", borderBottomWidth: 1, paddingBottom: 8, gap: 3 },
  movement: { backgroundColor: "#f3f6fa", borderRadius: 8, padding: 10, gap: 3 },
  muted: { color: "#52647a", fontSize: 14 },
  footer: { color: "#52647a", fontSize: 13, paddingBottom: 12 },
});
