"use client";

import { useParams } from "next/navigation";
import { useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { Alert, Badge, Card, Label, PageHeader, Textarea } from "@/components/ui/primitives";
import { unwrap, useApi, type Profile, type Spec } from "@/lib/api/client";
import { useAsync } from "@/lib/use-async";

type Signal = NonNullable<Spec["signals"]>[number];

function describe(s: Signal): string {
  switch (s.extractor) {
    case "numeric_threshold":
      return `${s.feature.replace("_", " ")} ${s.gte !== null && s.gte !== undefined ? `≥ ${s.gte}` : ""}${s.lte !== null && s.lte !== undefined ? ` ≤ ${s.lte}` : ""}`;
    case "field_present":
      return `has ${s.feature}`;
    case "keyword_present":
      return `${s.feature} mentions ${(s.keywords ?? []).join(", ")}`;
    default:
      return `${s.feature.replace("_", " ")} is ${(s.values ?? []).join(" / ")}`;
  }
}

export default function IcpPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();
  const api = useApi();
  const path = { workspace_id: workspaceId };
  const profiles = useAsync(() => unwrap(api.GET("/workspaces/{workspace_id}/profiles", { params: { path } })), [api, workspaceId]);
  const [icp, setIcp] = useState("");
  const [signals, setSignals] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const draft = profiles.data?.find((p) => p.status === "draft");
  const active = profiles.data?.find((p) => p.status === "active");

  async function generate(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await unwrap(api.POST("/workspaces/{workspace_id}/profiles", { params: { path }, body: { icp_text: icp, signals_text: signals } }));
      profiles.reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <PageHeader
        title="Ideal customer"
        description="Describe who you sell to in your own words. Cyclone turns it into Google searches and a transparent scoring rubric you can check before anything runs."
      />
      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <form className="space-y-4" onSubmit={(e) => void generate(e)}>
            <div className="space-y-1.5">
              <Label htmlFor="icp">Who are your ideal customers?</Label>
              <Textarea
                id="icp"
                dir="auto"
                rows={5}
                required
                minLength={10}
                value={icp}
                onChange={(e) => setIcp(e.target.value)}
                placeholder="e.g. Independent businesses with a physical shop or office that need what we sell…"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="signals">What makes a lead high priority? (optional)</Label>
              <Textarea id="signals" dir="auto" rows={3} value={signals} onChange={(e) => setSignals(e.target.value)} />
            </div>
            {error ? <Alert tone="danger">{error}</Alert> : null}
            <Button type="submit" disabled={busy || icp.trim().length < 10}>
              {busy ? "Generating rules…" : draft ? "Regenerate rules" : "Generate rules"}
            </Button>
          </form>
        </Card>
        <div className="space-y-4">
          {active ? <ProfileCard profile={active} workspaceId={workspaceId} onChange={profiles.reload} /> : null}
          {draft ? <ProfileCard profile={draft} workspaceId={workspaceId} onChange={profiles.reload} /> : null}
          {!active && !draft && !profiles.loading ? (
            <Alert>No rules yet. Describe your ideal customer to generate them.</Alert>
          ) : null}
        </div>
      </div>
    </>
  );
}

function ProfileCard({ profile, workspaceId, onChange }: { profile: Profile; workspaceId: string; onChange: () => void }) {
  const api = useApi();
  const spec = profile.compiled;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const isDraft = profile.status === "draft";
  const path = { workspace_id: workspaceId, profile_id: profile.id };

  async function act(fn: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await fn();
      onChange();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  const save = (next: Spec) =>
    act(() => unwrap(api.PUT("/workspaces/{workspace_id}/profiles/{profile_id}", { params: { path }, body: next })));

  if (!spec) return null;
  return (
    <Card className="space-y-4">
      <div className="flex items-center justify-between gap-2">
        <h2 className="font-semibold">Rules v{profile.version}</h2>
        <Badge tone={isDraft ? "warning" : "success"}>{isDraft ? "Draft — review before activating" : "Active"}</Badge>
      </div>
      <p className="text-sm text-muted-foreground" dir="auto">
        {spec.icp_summary}
      </p>
      <section>
        <h3 className="mb-2 text-xs font-semibold uppercase text-muted-foreground">Google searches</h3>
        <div className="space-y-2">
          {spec.segments.map((seg) => (
            <div key={seg.id}>
              <div className="text-sm font-medium">{seg.label}</div>
              <div className="mt-1 flex flex-wrap gap-1.5">
                {seg.places_queries.map((q, i) => (
                  <Badge key={i} tone="info">
                    “{q.text_query}”{q.included_type ? ` · ${q.included_type}` : ""}
                    {isDraft && seg.places_queries.length > 1 ? (
                      <button
                        type="button"
                        aria-label={`Remove ${q.text_query}`}
                        className="ml-1 font-bold"
                        onClick={() =>
                          void save({
                            ...spec,
                            segments: spec.segments.map((s) =>
                              s.id === seg.id ? { ...s, places_queries: s.places_queries.filter((_, k) => k !== i) } : s,
                            ),
                          })
                        }
                      >
                        ×
                      </button>
                    ) : null}
                  </Badge>
                ))}
              </div>
            </div>
          ))}
        </div>
      </section>
      <section>
        <h3 className="mb-2 text-xs font-semibold uppercase text-muted-foreground">Scoring (adds up to 100)</h3>
        <ul className="space-y-1.5 text-sm">
          {(spec.signals ?? []).map((s) => (
            <li key={s.id} className="flex items-center justify-between gap-3">
              <span>
                <span className="font-medium">{s.label}</span>{" "}
                <span className="text-muted-foreground">({describe(s)})</span>
              </span>
              <span className="flex items-center gap-2 tabular-nums">
                {Math.round(s.weight)}
                {isDraft ? (
                  <button
                    type="button"
                    aria-label={`Remove ${s.label}`}
                    className="text-muted-foreground hover:text-destructive"
                    onClick={() => void save({ ...spec, signals: (spec.signals ?? []).filter((x) => x.id !== s.id) })}
                  >
                    ×
                  </button>
                ) : null}
              </span>
            </li>
          ))}
        </ul>
        {(spec.disqualifiers ?? []).length ? (
          <p className="mt-2 text-xs text-muted-foreground">
            Excluded: {(spec.disqualifiers ?? []).map((d) => [...(d.values ?? []), ...(d.keywords ?? [])].join(", ")).join("; ")}
          </p>
        ) : null}
      </section>
      {error ? <Alert tone="danger">{error}</Alert> : null}
      {isDraft ? (
        <Button
          disabled={busy}
          onClick={() =>
            void act(() => unwrap(api.POST("/workspaces/{workspace_id}/profiles/{profile_id}/activate", { params: { path } })))
          }
        >
          {busy ? "Activating…" : "Activate these rules"}
        </Button>
      ) : null}
    </Card>
  );
}
