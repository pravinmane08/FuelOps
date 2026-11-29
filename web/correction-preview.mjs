import { createCorrectionClient } from "./correction-read-client.mjs";

const byId = (id) => document.getElementById(id);
const set = (id, value) => { byId(id).textContent = value; };
const fields = [
  ["tenant", "tenant"], ["station", "station"], ["shift", "shift_id"],
  ["fact", "id"], ["close", "close_id"], ["original", "original_collected_rupees"],
  ["corrected", "corrected_collected_rupees"], ["delta", "delta_rupees"],
  ["reason", "reason"], ["actor", "actor"], ["time", "created_at"],
];

function clear() {
  for (const [element] of fields) set("evidence-" + element, "—");
}

function render(fact) {
  for (const [element, field] of fields) {
    const value = fact[field];
    set("evidence-" + element,
      ["original", "corrected", "delta"].includes(element) ? "₹" + value : String(value));
  }
}

// A generation guard prevents an older response from repainting a new scope,
// even when an injected transport ignores AbortSignal.
export function createCorrectionPreview(client, view) {
  let generation = 0;
  let controller = null;
  return {
    async load(station, shift) {
      const current = ++generation;
      if (controller) controller.abort();
      controller = new AbortController();
      view.clear();
      view.status("Loading correction evidence…");
      try {
        const fact = await client.read(station, shift, controller.signal);
        if (current !== generation) return;
        if (fact === null) {
          view.status("No correction recorded.");
          return;
        }
        view.render(fact);
        view.status("Correction evidence recorded (read-only).");
      } catch (error) {
        if (current !== generation) return;
        view.clear();
        view.status(error && error.status === 401 ? "Authentication required." :
          error && error.status === 403 ? "Scope is not authorized." :
          "Correction preview unavailable. No evidence is displayed.");
      }
    },
  };
}

if (typeof document !== "undefined") {
  const client = createCorrectionClient({
    fetchImpl: window.fetch.bind(window), origin: window.location.origin,
  });
  const preview = createCorrectionPreview(client, {
    clear, render, status: (value) => set("preview-status", value),
  });
  byId("correction-form").addEventListener("submit", (event) => {
    event.preventDefault();
    preview.load(byId("preview-station").value, byId("preview-shift").value);
  });
}
