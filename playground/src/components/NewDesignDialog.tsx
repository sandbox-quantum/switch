import { type FormEvent, useState } from "react";
import { usePlayground } from "../state/context";
import { startDesign } from "../state/new-design";
import { describe } from "../switch";
import { Dialog } from "../ui/dialog";

/** Name a new design and, if you like, say what to make; the designer starts on it at once. */
export function NewDesignDialog({ onClose }: { onClose: () => void }) {
  const { workspace } = usePlayground();
  const [name, setName] = useState("");
  const [brief, setBrief] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await startDesign(workspace, name.trim(), brief.trim() || null);
      onClose();
    } catch (failure) {
      setError(`The design was not started: ${describe(failure)}`);
      setBusy(false);
    }
  };

  return (
    <Dialog title="New design" onClose={onClose}>
      <form onSubmit={(event) => void submit(event)} style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="field">
          <label htmlFor="design-name">Name</label>
          <input id="design-name" className="input" value={name} onChange={(e) => setName(e.target.value)} placeholder="Bakery landing page" required maxLength={120} autoFocus />
        </div>
        <div className="field">
          <label htmlFor="design-brief">What should the designer make? (optional)</label>
          <textarea id="design-brief" className="input" value={brief} onChange={(e) => setBrief(e.target.value)} placeholder="A landing page for a small sourdough bakery. Warm, not rustic." rows={3} />
        </div>
        {error && <div className="inline-error">{error}</div>}
        <footer style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
          <button type="button" className="btn ghost" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn" disabled={busy || name.trim() === ""}>
            {busy ? "Starting…" : "Start designing"}
          </button>
        </footer>
      </form>
    </Dialog>
  );
}
