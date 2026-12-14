"use client";

import { useSyncExternalStore } from "react";
import { INTENT_EVENT, intentSnapshot, parseIntent, type Slot } from "./intent";

function subscribe(listener: () => void) {
  window.addEventListener(INTENT_EVENT, listener);
  return () => window.removeEventListener(INTENT_EVENT, listener);
}

export function useIntent(slot: Slot) {
  return parseIntent(useSyncExternalStore(subscribe, () => intentSnapshot(slot), () => ""));
}
