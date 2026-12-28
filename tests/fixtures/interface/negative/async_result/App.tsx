import { useState } from "react";
import { loadTask } from "./api";

export function App() {
  const [draft, setDraft] = useState("initial");
  return (
    <div>
      <span>{draft}</span>
      <button onClick={async () => { const r = await loadTask(); setDraft(r); }}>Load</button>
    </div>
  );
}
