import { track } from "analytics-sdk";

export function App() {
  return <button onClick={() => track("click")}>Track</button>;
}
