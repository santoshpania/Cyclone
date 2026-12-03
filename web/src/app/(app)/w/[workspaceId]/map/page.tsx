"use client";

import { useParams } from "next/navigation";
import { useMemo, useState } from "react";

import { CoverageMap, MapLegend } from "@/components/app/coverage-map";
import { AccountStatus } from "@/components/app/status";
import { Alert, Card, PageHeader } from "@/components/ui/primitives";
import { unwrap, useApi, type MapPoint } from "@/lib/api/client";
import { useAsync } from "@/lib/use-async";

export default function MapPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();
  const api = useApi();
  const data = useAsync(
    () => unwrap(api.GET("/workspaces/{workspace_id}/map", { params: { path: { workspace_id: workspaceId } } })),
    [api, workspaceId],
  );
  const [selected, setSelected] = useState<MapPoint | null>(null);
  const [show, setShow] = useState({ customers: true, prospects: true });

  const points = useMemo(
    () =>
      (data.data?.points ?? []).filter((p) =>
        p.status === "prospect" ? show.prospects : show.customers,
      ),
    [data.data, show],
  );
  const summary = useMemo(() => {
    const cells = data.data?.cells ?? [];
    const count = (c: string) => cells.filter((x) => x.coverage_class === c).length;
    const pts = data.data?.points ?? [];
    return {
      customers: pts.filter((p) => p.status === "customer").length,
      lapsed: pts.filter((p) => p.status === "lapsed_customer").length,
      prospects: pts.filter((p) => p.status === "prospect").length,
      hot: pts.filter((p) => p.status === "prospect" && (p.score ?? 0) >= 70).length,
      virgin: count("virgin"),
      under: count("under_covered"),
      well: count("well_covered"),
    };
  }, [data.data]);

  return (
    <>
      <PageHeader title="Coverage map" description="Where you already sell, where matching businesses nobody covers yet are, and how each area is covered." />
      {data.error ? <Alert tone="danger">{data.error.message}</Alert> : null}
      <div className="mb-4 grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-7">
        {(
          [
            ["Customers", summary.customers],
            ["Lapsed", summary.lapsed],
            ["Uncovered matches", summary.prospects],
            ["Score ≥ 70", summary.hot],
            ["Virgin cells", summary.virgin],
            ["Under-covered cells", summary.under],
            ["Well-covered cells", summary.well],
          ] as const
        ).map(([label, n]) => (
          <Card key={label} className="p-3">
            <div className="text-xl font-semibold tabular-nums">{n}</div>
            <div className="text-xs text-muted-foreground">{label}</div>
          </Card>
        ))}
      </div>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <MapLegend />
        <div className="flex gap-4 text-sm">
          <label className="flex items-center gap-1.5">
            <input type="checkbox" checked={show.customers} onChange={(e) => setShow({ ...show, customers: e.target.checked })} />
            Customers
          </label>
          <label className="flex items-center gap-1.5">
            <input type="checkbox" checked={show.prospects} onChange={(e) => setShow({ ...show, prospects: e.target.checked })} />
            Uncovered matches
          </label>
        </div>
      </div>
      <div className="grid gap-4 lg:grid-cols-[1fr_320px]">
        <CoverageMap points={points} cells={data.data?.cells ?? []} selectedId={selected?.id} onSelect={setSelected} />
        <Card className="h-fit space-y-3">
          {selected ? (
            <>
              <div className="font-semibold" dir="auto">
                {selected.name}
              </div>
              <div className="flex items-center gap-2">
                <AccountStatus status={selected.status} />
                {selected.score !== null ? <span className="text-sm tabular-nums">Score {selected.score}</span> : null}
              </div>
              {selected.why.length ? (
                <div>
                  <div className="mb-1 text-xs font-semibold uppercase text-muted-foreground">Why it scores</div>
                  <ul className="list-inside list-disc text-sm">
                    {selected.why.map((w) => (
                      <li key={w}>{w}</li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </>
          ) : (
            <p className="text-sm text-muted-foreground">Click a pin to see who it is and why it scores.</p>
          )}
        </Card>
      </div>
    </>
  );
}
