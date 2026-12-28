export function saveTask(title: string) {
  return fetch("/api/tasks", { method: "POST", body: title });
}

export function deleteTask(id: number) {
  return fetch(`/api/tasks/${id}`, { method: "DELETE" });
}
