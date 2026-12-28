import { saveTask, deleteTask } from "./api";

export function App() {
  return <button onClick={() => { saveTask("a"); deleteTask(1); }}>Both</button>;
}
