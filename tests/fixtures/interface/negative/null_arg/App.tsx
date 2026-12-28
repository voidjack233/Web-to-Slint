import { saveTask } from "./api";

export function App() {
  return <button onClick={() => saveTask(null)}>Save Null</button>;
}
