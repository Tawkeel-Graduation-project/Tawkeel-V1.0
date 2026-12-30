"use client";

import { useEffect } from "react";

const OPENED_EVENT = "tawkeel:notification-opened";

/** The user opened a notification about the page they are already on. */
export function announceOpenedHere() {
  window.dispatchEvent(new Event(OPENED_EVENT));
}

/**
 * Read the page's data again when a notification about it is opened. Its link
 * is the current URL, so navigating there would change nothing on screen.
 */
export function useOpenedHere(refresh: () => void) {
  useEffect(() => {
    window.addEventListener(OPENED_EVENT, refresh);
    return () => window.removeEventListener(OPENED_EVENT, refresh);
  }, [refresh]);
}
