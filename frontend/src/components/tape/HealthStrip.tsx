"use client";

import { useEffect, useState } from "react";
import { FETCH_CACHE, PRED_API, READ_ONLY, pollMs } from "@/lib/config";

/**
 * System-health strip — sticky at the bottom of every screener surface. Shows how old
 * the newest item of each lane is, from GET /health. Nothing is shown until that
 * answers; a lane without data says so.
 */

interface Health {
  per_source_class?: Record<string, string | null>;
}

const LANES = [
  { key: "structured", label: "NEWS" },
  { key: "social", label: "SOCIAL" },
] as const;

/** The job runs every ~30 min on weekdays and every 2 h on weekends. */
const LAG_MIN = READ_ONLY ? 180 : 30;
const DOWN_MIN = 720;

function age(minutes: number): string {
  if (minutes < 60) return `${minutes}m ago`;
  if (minutes < 2880) return `${Math.floor(minutes / 60)}h ago`;
  return `${Math.floor(minutes / 1440)}d ago`;
}

function dot(minutes: number | null): string {
  if (minutes === null || minutes >= DOWN_MIN) return "bg-tape-bear";
  return minutes >= LAG_MIN ? "bg-tape-warn" : "bg-tape-bull";
}

export default function HealthStrip({ note }: { note?: string }) {
  const [health, setHealth] = useState<Health | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = () =>
      fetch(`${PRED_API}/health`, { cache: FETCH_CACHE })
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null)
        .then((h) => !cancelled && setHealth(h));
    load();
    const t = setInterval(load, pollMs(60_000));
    return () => {
      cancelled = true;
      clearInterval(t);
    };
  }, []);

  return (
    <div className="sticky bottom-0 z-20 flex items-center gap-[22px] h-[30px] px-[22px] border-t border-tape-border bg-tape-rail tape-mono text-[9.5px] font-medium text-tape-faint tracking-[0.06em]">
      {health?.per_source_class &&
        LANES.map(({ key, label }) => {
          const at = health.per_source_class?.[key];
          const minutes = at
            ? Math.max(0, Math.floor((Date.now() - Date.parse(at)) / 60_000))
            : null;
          return (
            <span key={key} className="flex items-center gap-1.5">
              <span className={`w-[5px] h-[5px] rounded-full ${dot(minutes)}`} aria-hidden />
              {label} {minutes === null ? "no data" : age(minutes)}
            </span>
          );
        })}
      <span className="ml-auto">
        {READ_ONLY
          ? "read-only · updated about every 30 min · prices are daily closes · not investment advice"
          : note}
      </span>
    </div>
  );
}
