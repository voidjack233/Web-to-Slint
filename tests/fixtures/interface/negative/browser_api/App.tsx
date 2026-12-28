import { useState } from "react";

export function App() {
  const [count, setCount] = useState(0);
  return (
    <div>
      <span>{count}</span>
      <button onClick={() => { window.alert("hi"); setCount(count + 1); }}>Ping</button>
    </div>
  );
}
