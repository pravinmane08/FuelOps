// Synthetic, offline-only fixtures. No credentials or production station data.
export const fixture = {
  tenant: "synthetic-tenant",
  stations: [
    {
      id: "station-a",
      label: "Synthetic Station A",
      products: [
        { id: "diesel", label: "Diesel" },
        { id: "petrol", label: "Petrol" },
      ],
      movements: [
        { id: "m-001", product: "diesel", kind: "RECEIPT", quantityMilli: 100125, reference: "delivery-001" },
        { id: "m-002", product: "diesel", kind: "DISPENSE", quantityMilli: 25000, reference: "shift-001" },
        { id: "m-003", product: "petrol", kind: "RECEIPT", quantityMilli: 80000, reference: "delivery-002" },
      ],
      shifts: [
        {
          id: "shift-001", product: "diesel", open: { openingMeterMilli: 100000 },
          close: { closingMeterMilli: 125000, ratePaisePerLitre: 6000, collectedPaise: 149000 },
          approval: { actor: "synthetic-supervisor" },
        },
        { id: "shift-002", product: "petrol", open: { openingMeterMilli: 50000 } },
        {
          id: "shift-003", product: "diesel", open: { openingMeterMilli: 100000 },
          close: { closingMeterMilli: 101000, ratePaisePerLitre: 6000, collectedPaise: 5900 },
          correction: {
            id: "correction-001", originalCollectedPaise: 5900, correctedCollectedPaise: 6000,
            reason: "cash_count_error", actor: "synthetic-supervisor",
            createdAt: "2026-11-29T10:00:00.000Z",
          },
        },
      ],
    },
    {
      id: "station-b",
      label: "Synthetic Station B",
      products: [{ id: "diesel", label: "Diesel" }],
      movements: [
        { id: "m-001", product: "diesel", kind: "RECEIPT", quantityMilli: 50000, reference: "delivery-001" },
        { id: "m-002", product: "diesel", kind: "DISPENSE", quantityMilli: 10000, reference: "shift-001" },
      ],
      shifts: [
        { id: "shift-001", product: "diesel", open: { openingMeterMilli: 20000 } },
        {
          id: "shift-003", product: "diesel", open: { openingMeterMilli: 20000 },
          close: { closingMeterMilli: 22000, ratePaisePerLitre: 6000, collectedPaise: 11800 },
          correction: {
            id: "correction-001", originalCollectedPaise: 11800, correctedCollectedPaise: 11500,
            reason: "entry_error", actor: "synthetic-supervisor-b",
            createdAt: "2026-11-29T11:00:00.000Z",
          },
        },
      ],
    },
  ],
};
