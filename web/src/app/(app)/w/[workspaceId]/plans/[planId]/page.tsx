"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useMemo, useState } from "react";

import { CoverageMap, type MapRoute } from "@/components/app/coverage-map";
import { Button } from "@/components/ui/button";
import { Alert, Badge, Card, PageHeader } from "@/components/ui/primitives";
import { downloadFile, unwrap, useApi, type MapPoint } from "@/lib/api/client";
import { useAuth } from "@/lib/auth";
import { useAsync } from "@/lib/use-async";
import { cn } from "@/lib/utils";

const REP_COLORS = ["#2563eb", "#9333ea", "#0d9488", "#db2777", "#ca8a04", "#4f46e5", "#ea580c", "#0891b2"];

export default function PlanPage() {
  const { workspaceId, planId } = useParams<{ workspaceId: string; planId: string }>();
  const api = useApi();
  const { session } = useAuth();
  const plan = useAsync(
    () => unwrap(api.GET("/workspaces/{workspace_id}/plans/{plan_id}", { params: { path: { workspace_id: workspaceId, plan_id: planId } } })),
    [api, planId],
  );
  const [rep, setRep] = useState(0);
  const [day, setDay] = useState(0);
  const [openPitch, setOpenPitch] = useState<string | null>(null);

  const status = plan.data?.status;
  useEffect(() => {
    if (status !== "queued" && status !== "solving") return;
    const t = setInterval(plan.reload, 2000);
    return () => clearInterval(t);
  }, [status, plan.reload]);

  const territory = plan.data?.territories[rep];
  const office = (plan.data?.summary?.office as [number, number] | undefined) ?? null;
  const { points, routes } = useMemo(() => {
    const pts: MapPoint[] = [];
    const rts: MapRoute[] = [];
    plan.data?.territories.forEach((t, ti) => {
      t.days.forEach((d, di) => {
        const stops = d.stops.map((s) => ({ lat: s.lat, lng: s.lng }));
        if (ti === rep && (di === day || day < 0) && stops.length && office) {
          rts.push({ color: REP_COLORS[ti % REP_COLORS.length]!, points: [{ lat: office[0], lng: office[1] }, ...stops, { lat: office[0], lng: office[1] }] });
        }
        if (ti === rep) {
          d.stops.forEach((s) =>
            pts.push({ id: s.account_id, name: s.name, status: s.status, lat: s.lat, lng: s.lng, score: s.score ?? null, why: [] }),
          );
        }
      });
    });
    return { points: pts, routes: rts };
  }, [plan.data, rep, day, office]);

  if (plan.error) return <Alert tone="danger">{plan.error.message}</Alert>;
  if (!plan.data) return <p className="text-sm text-muted-foreground">Loading plan…</p>;
  const p = plan.data;
  const summary = (p.summary ?? {}) as Record<string, unknown>;
  const pitches = summary.pitches as Record<string, unknown> | undefined;
  const currentDay = territory?.days[day];

  const download = (fmt: "csv" | "xlsx") =>
    session &&
    void downloadFile(session.authorization, `/workspaces/${workspaceId}/plans/${planId}/export?fmt=${fmt}`, `cyclone-plan.${fmt}`);

  return (
    <>
      <div className="mb-2 text-sm">
        <Link className="text-muted-foreground hover:underline" href={`/w/${workspaceId}/plans`}>
          ← Plans
        </Link>
      </div>
      <PageHeader
        title={p.name}
        description={
          p.status === "ready"
            ? `${String(summary.planned)} visits planned across ${p.territories.length} reps · workload imbalance ${Math.round(Number(summary.imbalance ?? 0) * 100)}%${Number(summary.dropped) ? ` · ${String(summary.dropped)} didn't fit the time available` : ""}`
            : undefined
        }
      >
        {p.status === "ready" ? (
          <div className="flex gap-2">
            <Button variant="outline" onClick={() => download("csv")}>
              Download CSV
            </Button>
            <Button onClick={() => download("xlsx")}>Download Excel</Button>
          </div>
        ) : (
          <Badge tone={p.status === "failed" ? "danger" : "info"}>{p.status === "failed" ? "Failed" : "Planning routes…"}</Badge>
        )}
      </PageHeader>
      {p.status === "failed" ? <Alert tone="danger">{String(summary.error ?? "Planning failed")}</Alert> : null}
      {pitches && pitches.skipped ? <Alert className="mb-4">Pitches skipped: {String(pitches.skipped)}</Alert> : null}
      {p.status === "ready" && territory ? (
        <div className="space-y-4">
          <div className="flex flex-wrap gap-2">
            {p.territories.map((t, i) => (
              <button
                key={t.rep}
                type="button"
                onClick={() => {
                  setRep(i);
                  setDay(0);
                }}
                className={cn("rounded-md border px-3 py-1.5 text-sm", i === rep ? "border-transparent text-white" : "border-border")}
                style={i === rep ? { background: REP_COLORS[i % REP_COLORS.length] } : undefined}
              >
                {t.rep} · {t.stop_count} visits
              </button>
            ))}
          </div>
          <div className="flex flex-wrap gap-1">
            {territory.days.map((d, i) => (
              <button
                key={d.day_index}
                type="button"
                onClick={() => setDay(i)}
                className={cn("rounded-md px-3 py-1 text-sm", i === day ? "bg-muted font-medium" : "text-muted-foreground hover:bg-muted")}
              >
                Day {d.day_index + 1}
                {d.date ? ` · ${d.date}` : ""} ({d.stops.length})
              </button>
            ))}
          </div>
          <div className="grid gap-4 lg:grid-cols-[1fr_420px]">
            <CoverageMap points={points} cells={[]} routes={routes} height={520} />
            <Card className="space-y-3 p-4">
              {currentDay ? (
                <>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                    <span>
                      {currentDay.stops.length} visits · {currentDay.distance_km} km · ~{Math.round(currentDay.work_minutes / 60)} h
                    </span>
                    <div className="flex flex-wrap gap-1">
                      {currentDay.nav_links.map((u, i) => (
                        <a key={u} href={u} target="_blank" rel="noreferrer" className="rounded-md border border-border px-2 py-1 text-xs hover:bg-muted">
                          Open in Google Maps{currentDay.nav_links.length > 1 ? ` (${i + 1}/${currentDay.nav_links.length})` : ""}
                        </a>
                      ))}
                    </div>
                  </div>
                  <ol className="max-h-[440px] space-y-2 overflow-y-auto pr-1">
                    {currentDay.stops.map((s) => (
                      <li key={s.account_id} className="rounded-md border border-border p-2.5 text-sm">
                        <div className="flex items-start justify-between gap-2">
                          <div>
                            <span className="mr-1.5 tabular-nums text-muted-foreground">{s.order}.</span>
                            <span className="font-medium" dir="auto">
                              {s.name}
                            </span>
                          </div>
                          <span className="shrink-0 tabular-nums text-muted-foreground">{s.eta}</span>
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                          {s.status === "lapsed_customer" ? <Badge tone="warning">Win back</Badge> : <Badge tone="info">Score {s.score}</Badge>}
                          {s.phone ? <a href={`tel:${s.phone}`}>{s.phone}</a> : null}
                          {s.pitch_en || s.pitch_ar ? (
                            <button type="button" className="underline" onClick={() => setOpenPitch(openPitch === s.account_id ? null : s.account_id)}>
                              {openPitch === s.account_id ? "Hide pitch" : "Pitch"}
                            </button>
                          ) : null}
                        </div>
                        {openPitch === s.account_id ? (
                          <div className="mt-2 space-y-2 rounded bg-muted p-2 text-xs">
                            {s.pitch_en ? <p>{s.pitch_en}</p> : null}
                            {s.pitch_ar ? (
                              <p dir="rtl" lang="ar">
                                {s.pitch_ar}
                              </p>
                            ) : null}
                          </div>
                        ) : null}
                      </li>
                    ))}
                  </ol>
                </>
              ) : (
                <p className="text-sm text-muted-foreground">No visits on this day.</p>
              )}
            </Card>
          </div>
        </div>
      ) : null}
    </>
  );
}
