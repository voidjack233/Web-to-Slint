import { createRoot } from "react-dom/client";
import { App } from "./App";

createRoot(document.getElementById("root")!).render(
  <App title="Inbox" tasks={[{ id: 1, title: "Write tests", done: false }]} />
);
