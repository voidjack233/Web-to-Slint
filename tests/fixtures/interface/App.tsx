import { useState } from "react";
import { saveTask, deleteTask } from "./api";

export interface Task {
  id: number;
  title: string;
  done: boolean;
}

export interface AppProps {
  title: string;
  tasks: Task[];
  onClose?: () => void;
}

export function App({ title, tasks, onClose }: AppProps) {
  const [tab, setTab] = useState("all");
  const [draft, setDraft] = useState("");
  const [selectedId, setSelectedId] = useState(0);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "8px", padding: "12px" }}>
      <h1>{title}</h1>
      <div style={{ display: "flex", gap: "8px" }}>
        <button onClick={() => setTab("all")}>All</button>
        <button onClick={() => setTab("open")}>Open</button>
        <button onClick={() => onClose?.()}>Close</button>
      </div>
      <p>{tab}</p>
      <input value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="New task" />
      <button onClick={() => { setDraft(""); saveTask(draft); }}>Save First</button>
      <button onClick={() => { saveTask(draft); setDraft(""); }}>Save Before Clear</button>
      <button onClick={() => deleteTask(selectedId)}>Delete Selected</button>
      <div>
        {tasks.map((t) => (
          <div key={t.id}>
            <button onClick={() => setSelectedId(t.id)}>{t.title}</button>
          </div>
        ))}
      </div>
    </div>
  );
}
