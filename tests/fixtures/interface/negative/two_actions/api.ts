export function saveTask(a: string) { return fetch("/api/save", { method: "POST", body: a }); }
export function deleteTask(id: number) { return fetch(`/api/del/${id}`, { method: "DELETE" }); }
