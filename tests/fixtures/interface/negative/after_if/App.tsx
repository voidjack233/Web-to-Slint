import { useState } from "react";
import { saveTask } from "./api";

export function App() {
  const [draft, setDraft] = useState("hi");
  const [ready, setReady] = useState(true);
  return (
    <div>
      <span>{draft}</span>
      <button onClick={() => { if (ready) { saveTask(draft); } setDraft(""); }}>Cond</button>
    </div>
  );
}
