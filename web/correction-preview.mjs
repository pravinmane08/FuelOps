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
    const value = element === "close" ? (fact.close_id ?? "Scoped shift close") : fact[field];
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
    invalidate() {
      generation++;
      if (controller) controller.abort();
      view.clear();
      view.status("Select a scope to read evidence.");
    },
    async load(station, shift, key) {
      const current = ++generation;
      if (controller) controller.abort();
      controller = new AbortController();
      const outcome = key !== undefined;
      view.clear();
      view.status(outcome ? "Observing correction outcome…" : "Loading correction evidence…");
      try {
        const fact = outcome
          ? await client.outcome(station, shift, key, controller.signal)
          : await client.read(station, shift, controller.signal);
        if (current !== generation) return;
        if (fact === null) {
          view.status(outcome ? "Outcome not observed. Commit remains unknown." : "No correction recorded.");
          return;
        }
        view.render(fact);
        view.status(outcome ? "Committed correction observed (read-only)." :
          "Correction evidence recorded (read-only).");
      } catch (error) {
        if (current !== generation) return;
        view.clear();
        view.status(error && error.status === 401 ? "Authentication required." :
          error && error.status === 403 ? "Scope is not authorized." :
          outcome && error && error.status === 409 ? "Outcome key conflicts with this scope or actor." :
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
  // Editing scope or the original key clears old evidence and cancels pending
  // work. A key must not silently carry into a different scope.
  for (const id of ["preview-station", "preview-shift"])
    byId(id).addEventListener("input", () => {
      byId("outcome-key").value = "";
      preview.invalidate();
    });
  byId("outcome-key").addEventListener("input", () => preview.invalidate());
  byId("correction-form").addEventListener("submit", (event) => {
    event.preventDefault();
    preview.load(byId("preview-station").value, byId("preview-shift").value);
  });
  byId("outcome-form").addEventListener("submit", (event) => {
    event.preventDefault();
    preview.load(byId("preview-station").value, byId("preview-shift").value,
      byId("outcome-key").value);
  });
}
