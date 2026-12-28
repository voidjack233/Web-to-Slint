export function saveTask(a: string) { return fetch("/api/save", { method: "POST", body: a }); }
