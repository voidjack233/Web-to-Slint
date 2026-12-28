import { saveTask } from "./api";

export function App() {
  const save_task = "local";
  return (
    <div>
      <span>{save_task}</span>
      <button onClick={() => saveTask("x")}>Save</button>
    </div>
  );
}
