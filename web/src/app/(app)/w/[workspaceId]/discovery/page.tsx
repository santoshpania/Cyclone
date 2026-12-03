"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Alert, Badge, Card, Label, PageHeader, Select } from "@/components/ui/primitives";
import { unwrap, useApi, type Run } from "@/lib/api/client";
import { useAsync } from "@/lib/use-async";

const RESULT_LABEL: Record<string, string> = {
  cells: "Map cells searched",
  place_ids_found: "Businesses found",
  details_fetched: "New businesses looked up",
  reused_records: "Already known (no cost)",
  accounts_created: "New leads",
  matched_existing: "Matched to existing accounts",
  cache_hits: "Searches served from cache",
};

function money(v: number | null | undefined): string {
  return v === null || v === undefined ? "—" : `$${v.toFixed(2)}`;
}

export default function DiscoveryPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();
  const api = useApi();
  const path = { workspace_id: workspaceId };
  const areas = useAsync(() => unwrap(api.GET("/meta/areas")), [api]);
  const runs = useAsync(() => unwrap(api.GET("/workspaces/{workspace_id}/discovery-runs", { params: { path } })), [api, workspaceId]);
  const [area, setArea] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // After "Confirm" a run stays awaiting_confirmation until a worker picks it up; poll through that too.
  const [confirmed, setConfirmed] = useState<string[]>([]);
  const running = runs.data?.some(
    (r) => r.status === "running" || (r.status === "awaiting_confirmation" && confirmed.includes(r.id)),
  );
  useEffect(() => {
    if (!running) return;
    const t = setInterval(runs.reload, 2500);
    return () => clearInterval(t);
  }, [running, runs.reload]);

  async function price() {
    setBusy(true);
    setError(null);
    try {
      await unwrap(api.POST("/workspaces/{workspace_id}/discovery-runs", { params: { path }, body: { area_key: area } }));
      runs.reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirm(run: Run) {
    setError(null);
    try {
      await unwrap(
        api.POST("/workspaces/{workspace_id}/discovery-runs/{run_id}/confirm", {
          params: { path: { workspace_id: workspaceId, run_id: run.id } },
        }),
      );
      setConfirmed((c) => [...c, run.id]);
      runs.reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <>
      <PageHeader
        title="Discovery"
        description="Find every business in an area that matches your active rules. You see the price before anything is spent; each run is capped."
      />
      <Card className="mb-6 max-w-2xl">
        <div className="flex flex-wrap items-end gap-3">
          <div className="min-w-64 flex-1 space-y-1.5">
            <Label htmlFor="area">Area</Label>
            <Select id="area" value={area} onChange={(e) => setArea(e.target.value)}>
              <option value="">Choose an area…</option>
              {areas.data?.map((a) => (
                <option key={a.key} value={a.key}>
                  {a.label} · {a.radius_km} km
                </option>
              ))}
            </Select>
          </div>
          <Button disabled={!area || busy} onClick={() => void price()}>
            {busy ? "Pricing…" : "Price this run"}
          </Button>
        </div>
        {error ? (
          <Alert tone="danger" className="mt-4">
            {error}
          </Alert>
        ) : null}
      </Card>

      <div className="space-y-4">
        {runs.data?.map((r) => {
          const est = (r.stats?.estimate ?? {}) as Record<string, number | string>;
          const res = (r.stats?.result ?? {}) as Record<string, number | boolean>;
          return (
            <Card key={r.id}>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="font-semibold">{String(est.area ?? "Area")}</div>
                  <div className="text-xs text-muted-foreground">{new Date(r.created_at).toLocaleString()}</div>
                </div>
                <Badge
                  tone={r.status === "succeeded" ? "success" : r.status === "failed" ? "danger" : r.status === "running" ? "info" : "warning"}
                >
                  {r.status === "awaiting_confirmation" ? "Awaiting your OK" : r.status}
                </Badge>
              </div>
              {r.status === "awaiting_confirmation" && confirmed.includes(r.id) ? (
                <Alert>Queued — starting shortly…</Alert>
              ) : r.status === "awaiting_confirmation" ? (
                <div className="space-y-3">
                  <p className="text-sm">
                    {String(est.cells)} map cells × {String(est.queries)} searches ({String(est.cached_searches)} already cached).
                    Estimated cost <strong>{money(r.est_cost_usd)}</strong>, hard cap <strong>{money(r.budget_usd)}</strong>.
                  </p>
                  <Button onClick={() => void confirm(r)}>Confirm and run</Button>
                </div>
              ) : null}
              {r.status === "running" ? <Alert>Searching… this updates automatically.</Alert> : null}
              {r.status === "failed" ? <Alert tone="danger">Run failed: {String(r.stats?.error ?? "unknown error")}</Alert> : null}
              {r.status === "succeeded" ? (
                <div className="space-y-3">
                  <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                    {Object.entries(RESULT_LABEL).map(([k, label]) =>
                      res[k] !== undefined ? (
                        <div key={k} className="rounded-md bg-muted p-3">
                          <div className="text-xl font-semibold tabular-nums">{String(res[k])}</div>
                          <div className="text-xs text-muted-foreground">{label}</div>
                        </div>
                      ) : null,
                    )}
                    <div className="rounded-md bg-muted p-3">
                      <div className="text-xl font-semibold tabular-nums">{money(r.actual_cost_usd)}</div>
                      <div className="text-xs text-muted-foreground">Spent (estimate {money(r.est_cost_usd)})</div>
                    </div>
                  </div>
                  {res.stopped_by_budget ? <Alert tone="warning">Stopped at the budget cap — some new businesses were not looked up.</Alert> : null}
                  <Link className="text-sm font-medium text-primary underline-offset-4 hover:underline" href={`/w/${workspaceId}/map`}>
                    See it on the coverage map →
                  </Link>
                </div>
              ) : null}
            </Card>
          );
        })}
      </div>
    </>
  );
}
