import { useState } from "react";
import { saveTask } from "./api";

export function App() {
  const [draft, setDraft] = useState("hi");
  function handleSave() {
    saveTask(draft);
    setDraft("");
  }
  return (
    <div>
      <span>{draft}</span>
      <button onClick={handleSave}>Save</button>
    </div>
  );
}
