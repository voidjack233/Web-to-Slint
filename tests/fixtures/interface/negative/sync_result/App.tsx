import { useState } from "react";
import { readDraft } from "./api";

export function App() {
  const [draft, setDraft] = useState("initial");
  return (
    <div>
      <span>{draft}</span>
      <button onClick={() => { const r = readDraft(); setDraft(r); }}>Restore</button>
    </div>
  );
}
