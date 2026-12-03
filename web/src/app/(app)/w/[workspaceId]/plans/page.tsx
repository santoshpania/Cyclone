"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { Alert, Badge, Card, Input, Label, PageHeader } from "@/components/ui/primitives";
import { unwrap, useApi } from "@/lib/api/client";
import { useAsync } from "@/lib/use-async";

export default function PlansPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();
  const api = useApi();
  const router = useRouter();
  const path = { workspace_id: workspaceId };
  const plans = useAsync(() => unwrap(api.GET("/workspaces/{workspace_id}/plans", { params: { path } })), [api, workspaceId]);
  const [reps, setReps] = useState("Rep 1, Rep 2, Rep 3");
  const [days, setDays] = useState(5);
  const [hours, setHours] = useState(7);
  const [visit, setVisit] = useState(25);
  const [minScore, setMinScore] = useState(60);
  const [includeLapsed, setIncludeLapsed] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function create(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const plan = await unwrap(
        api.POST("/workspaces/{workspace_id}/plans", {
          params: { path },
          body: {
            name: `Plan ${new Date().toLocaleDateString()}`,
            params: {
              reps: reps.split(",").map((r) => r.trim()).filter(Boolean),
              days,
              work_minutes: hours * 60,
              service_minutes: visit,
              min_score: minScore,
              include_lapsed: includeLapsed,
              day_start: "09:00:00",
              max_stops: 400,
              generate_pitches: true,
            },
          },
        }),
      );
      router.push(`/w/${workspaceId}/plans/${plan.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
    }
  }

  return (
    <>
      <PageHeader
        title="Coverage plans"
        description="Split the best uncovered leads (and lapsed customers) into balanced rep territories with day-by-day routes."
      />
      <Card className="mb-6 max-w-3xl">
        <form className="grid gap-4 sm:grid-cols-3" onSubmit={(e) => void create(e)}>
          <div className="space-y-1.5 sm:col-span-3">
            <Label htmlFor="reps">Reps (comma separated)</Label>
            <Input id="reps" dir="auto" value={reps} onChange={(e) => setReps(e.target.value)} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="days">Working days</Label>
            <Input id="days" type="number" min={1} max={10} value={days} onChange={(e) => setDays(Number(e.target.value))} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="hours">Field hours per day</Label>
            <Input id="hours" type="number" min={1} max={12} value={hours} onChange={(e) => setHours(Number(e.target.value))} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="visit">Minutes per visit</Label>
            <Input id="visit" type="number" min={5} max={240} value={visit} onChange={(e) => setVisit(Number(e.target.value))} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="score">Minimum lead score</Label>
            <Input id="score" type="number" min={0} max={100} value={minScore} onChange={(e) => setMinScore(Number(e.target.value))} />
          </div>
          <label className="flex items-center gap-2 self-end pb-2 text-sm sm:col-span-2">
            <input type="checkbox" checked={includeLapsed} onChange={(e) => setIncludeLapsed(e.target.checked)} />
            Include lapsed customers (win-back visits)
          </label>
          {error ? <Alert tone="danger" className="sm:col-span-3">{error}</Alert> : null}
          <div className="sm:col-span-3">
            <Button type="submit" disabled={busy}>
              {busy ? "Planning…" : "Generate coverage plan"}
            </Button>
          </div>
        </form>
      </Card>
      <div className="space-y-2">
        {plans.data?.map((p) => (
          <Link key={p.id} href={`/w/${workspaceId}/plans/${p.id}`} className="block">
            <Card className="flex items-center justify-between p-4 hover:bg-muted">
              <div>
                <div className="font-medium">{p.name}</div>
                <div className="text-xs text-muted-foreground">
                  {String((p.params.reps as string[] | undefined)?.length ?? 0)} reps · {String(p.params.days)} days ·{" "}
                  {String(p.summary?.planned ?? "…")} visits planned
                </div>
              </div>
              <Badge tone={p.status === "ready" ? "success" : p.status === "failed" ? "danger" : "info"}>{p.status}</Badge>
            </Card>
          </Link>
        ))}
      </div>
    </>
  );
}
