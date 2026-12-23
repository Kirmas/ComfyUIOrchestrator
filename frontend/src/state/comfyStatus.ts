import { useEffect } from "react";
import { create } from "zustand";
import { logsApi } from "../api/endpoints";
import type { ComfyStatus } from "../types";

const POLL_MS = 4000;

const useStore = create<{ statuses: ComfyStatus[]; error: boolean }>(() => ({ statuses: [], error: false }));

let users = 0;
let timer: ReturnType<typeof setInterval> | null = null;

const poll = () =>
  logsApi
    .comfyStatus()
    .then((statuses) => useStore.setState({ statuses, error: false }))
    .catch(() => useStore.setState({ error: true }));

/** Live state of every ComfyUI. One shared poll however many cells ask, and
 * none at all while nobody does (`active` false = don't ask). */
export function useComfyStatuses(active = true) {
  useEffect(() => {
    if (!active) return;
    if (users++ === 0) {
      poll();
      timer = setInterval(poll, POLL_MS);
    }
    return () => {
      if (--users === 0 && timer) {
        clearInterval(timer);
        timer = null;
      }
    };
  }, [active]);
  return useStore();
}
