/** WebSocket transport helpers (plan 0065 W4.1). */

export function messageText(event: Event): string {
  if ("data" in event) {
    const data = (event as MessageEvent).data;
    return typeof data === "string" ? data : String(data);
  }
  return String(event);
}

export function closeCode(event: Event): number {
  if ("code" in event && typeof (event as CloseEvent).code === "number") {
    return (event as CloseEvent).code;
  }
  return 1005;
}
