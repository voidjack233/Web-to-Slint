export function saveTask(msg: string) {
  return fetch("/api/save", { method: "POST", body: msg });
}
