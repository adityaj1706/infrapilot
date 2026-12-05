import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { RunEvent } from "./timeline";

/** Show "Reconnecting" only if the stream has been down this long (blueprint section 11). */
export const RECONNECT_HINT_MS = 3000;

export type Connection = "connecting" | "open" | "reconnecting" | "ended" | "failed";

/**
 * The run's events, live, from GET /runs/{id}/events (SSE).
 *
 * - The browser's EventSource reconnects by itself and sends Last-Event-ID,
 *   so the server resumes after the last event we got: no gaps, no repeats.
 * - On `event: end` we must close(): otherwise EventSource treats the closed
 *   stream as a drop and reconnects every few seconds forever.
 * - Each event refetches the run, so status, spec and files follow the stream.
 * - `retry()` opens a new stream after the browser gave up (state "failed");
 *   events are de-duplicated by id because that stream starts from the beginning.
 */
export function useRunEvents(runId: string) {
  const queryClient = useQueryClient();
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [connection, setConnection] = useState<Connection>("connecting");
  const [generation, setGeneration] = useState(0);
  const seen = useRef(new Set<number>());

  useEffect(() => {
    const es = new EventSource(api.eventsUrl(runId));
    let hintTimer: number | undefined;
    const clearHint = () => {
      window.clearTimeout(hintTimer);
      hintTimer = undefined;
    };
    const refreshRun = () => queryClient.invalidateQueries({ queryKey: ["run", runId] });

    es.onopen = () => {
      clearHint();
      setConnection("open");
    };
    es.onmessage = (msg: MessageEvent<string>) => {
      clearHint();
      setConnection("open");
      const event = JSON.parse(msg.data) as RunEvent;
      if (seen.current.has(event.id)) return;
      seen.current.add(event.id);
      setEvents((prev) => [...prev, event]);
      void refreshRun();
      void queryClient.invalidateQueries({ queryKey: ["findings", runId] });
    };
    es.addEventListener("end", () => {
      clearHint();
      es.close();
      setConnection("ended");
      void refreshRun();
      void queryClient.invalidateQueries({ queryKey: ["files", runId] });
      void queryClient.invalidateQueries({ queryKey: ["findings", runId] });
    });
    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) {
        // The browser will not retry (e.g. a 404 or a non-SSE response). Refetch the
        // run too: if it was deleted, the page then says so instead of "Live updates stopped".
        clearHint();
        setConnection("failed");
        void refreshRun();
        return;
      }
      // CONNECTING: the browser is retrying. Only say so if it takes a while.
      hintTimer ??= window.setTimeout(() => setConnection("reconnecting"), RECONNECT_HINT_MS);
    };
    return () => {
      clearHint();
      es.close();
    };
  }, [runId, generation, queryClient]);

  const retry = () => {
    setConnection("connecting");
    setGeneration((g) => g + 1);
  };
  return { events, connection, retry };
}
