import { ApiError, post } from "./api";
import type { DTO } from "./types";

export type Slot = "conversation_intent" | "message_intent" | "create_intent";
export interface Intent {
  path: string;
  body: object;
  key: string;
  run_id?: string;
}

const PREFIX = "datapilot.v1.";
export const INTENT_EVENT = "datapilot:intent";
const inFlight = new Set<Slot>();

// Object key order is irrelevant. Array order remains part of the original request.
function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value !== null && typeof value === "object") {
    return `{${Object.entries(value).sort(([left], [right]) => left.localeCompare(right))
      .map(([key, entry]) => `${JSON.stringify(key)}:${canonical(entry)}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

export function creationIntent(previous: Intent | null, path: string, body: object): Intent {
  const snapshot = JSON.parse(JSON.stringify(body)) as object;
  if (!previous) return { path, body: snapshot, key: crypto.randomUUID() };
  if (previous.path !== path || canonical(previous.body) !== canonical(snapshot)) {
    throw new Error("先重试原请求，或明确放弃后再提交新请求。");
  }
  return previous;
}

export function intentSnapshot(slot: Slot): string {
  if (typeof window === "undefined") return "";
  try { return window.sessionStorage.getItem(PREFIX + slot) ?? ""; } catch { return ""; }
}

export function parseIntent(raw: string): Intent | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw);
    return typeof value?.path === "string" && typeof value?.key === "string" &&
      value.body && typeof value.body === "object" ? value as Intent : null;
  } catch { return null; }
}

function persist(slot: Slot, value: Intent | null) {
  if (value) window.sessionStorage.setItem(PREFIX + slot, JSON.stringify(value));
  else window.sessionStorage.removeItem(PREFIX + slot);
  window.dispatchEvent(new Event(INTENT_EVENT));
}

export function discardIntent(slot: Slot) {
  if (inFlight.has(slot)) throw new Error("原请求仍在传输，请等待响应。");
  persist(slot, null);
}

export async function submitIntent<T>(slot: Slot, path: string, body: object): Promise<T> {
  if (inFlight.has(slot)) throw new Error("原请求正在传输。");
  const intent = creationIntent(parseIntent(intentSnapshot(slot)), path, body);
  if (intent.run_id) throw new Error("已关联原任务，请先查看该任务。");
  // Store before sending, preserving the exact target, body and key on uncertainty.
  persist(slot, intent);
  inFlight.add(slot);
  try {
    const result = await post<T>(intent.path, intent.body, intent.key);
    if (slot === "create_intent") {
      persist(slot, { ...intent, run_id: (result as DTO<"Acknowledgement">).run_id });
    } else {
      persist(slot, null);
    }
    return result;
  } catch (error) {
    if (error instanceof ApiError && ["WEB_VALIDATION", "WEB_BODY_LIMIT"].includes(error.info.code)) {
      persist(slot, null);
    }
    throw error;
  } finally {
    inFlight.delete(slot);
  }
}

export async function retryIntent<T>(slot: Slot): Promise<T> {
  const intent = parseIntent(intentSnapshot(slot));
  if (!intent) throw new Error("没有待确认的请求。");
  return submitIntent<T>(slot, intent.path, intent.body);
}
