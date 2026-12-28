import { width } from "./api";

export function App() {
  return <button onClick={() => width(100)}>Resize</button>;
}
