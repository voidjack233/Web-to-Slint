import { useEffect, useReducer } from "react";
import { STORAGE_KEY, loadInitialWorkspace } from "./helpers";
import { workspaceReducer } from "./reducer";

export default function App() {
  const [state, dispatch] = useReducer(workspaceReducer, null, loadInitialWorkspace);

  useEffect(() => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch {
      // ignore storage write failures in UI
    }
  }, [state.items.length, state.banner]);

  useEffect(() => {
    if (!state.banner) return;
    const timer = window.setTimeout(() => {
      dispatch({ type: "CLEAR_BANNER" });
    }, 500);
    return () => window.clearTimeout(timer);
  }, [state.banner]);

  return (
    <div>
      <button onClick={() => dispatch({ type: "ADD_ITEM", title: "TaskA", weight: 1.5, note: undefined, archivedAt: null })}>Add</button>
      <button onClick={() => dispatch({ type: "ADD_ITEM", title: "TaskB", weight: 2.25, note: "urgent", archivedAt: "2024-03-10T07:30:00.000Z" })}>AddNoted</button>
      <button onClick={() => dispatch({ type: "SET_BANNER", text: "Updated" })}>Banner</button>
      <button onClick={() => dispatch({ type: "BUMP_COUNTER" })}>Counter</button>
      <button onClick={() => dispatch({ type: "RUN_PROBES" })}>Probes</button>
      <p>{state.lastId}</p>
      <p>{state.banner ?? "NONE"}</p>
      <p>{state.counter}</p>
      <p>{state.dateReport}</p>
      <p>{state.radixReport}</p>
      <p>{state.jsonReport}</p>
    </div>
  );
}
