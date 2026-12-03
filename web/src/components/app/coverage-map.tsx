"use client";

import { AdvancedMarker, APIProvider, Map, Pin, Polygon, Polyline } from "@vis.gl/react-google-maps";
import { cellToBoundary } from "h3-js";
import { useMemo } from "react";

import type { MapCell, MapPoint } from "@/lib/api/client";
import { mapsConfig } from "@/lib/config";

export const PIN_COLORS = {
  customer: "#16a34a",
  lapsed_customer: "#94a3b8",
  hot: "#dc2626",
  warm: "#f59e0b",
} as const;

export const CELL_COLORS: Record<string, { fill: string; label: string }> = {
  well_covered: { fill: "#16a34a", label: "Well covered" },
  under_covered: { fill: "#f59e0b", label: "Under-covered" },
  virgin: { fill: "#dc2626", label: "Virgin territory" },
  insufficient_data: { fill: "#94a3b8", label: "Not enough data" },
};

export function pinColor(p: MapPoint): string {
  if (p.status === "customer") return PIN_COLORS.customer;
  if (p.status === "lapsed_customer") return PIN_COLORS.lapsed_customer;
  return (p.score ?? 0) >= 70 ? PIN_COLORS.hot : PIN_COLORS.warm;
}

export type MapRoute = { color: string; points: { lat: number; lng: number }[] };

type Props = {
  points: MapPoint[];
  cells: MapCell[];
  routes?: MapRoute[];
  selectedId?: string | null;
  onSelect?: (p: MapPoint) => void;
  height?: number;
};

export function CoverageMap(props: Props) {
  return mapsConfig.apiKey ? <GoogleCoverageMap {...props} /> : <FallbackCoverageMap {...props} />;
}

function center(points: { lat: number; lng: number }[]): { lat: number; lng: number } {
  if (!points.length) return { lat: 25.2, lng: 55.27 };
  return {
    lat: points.reduce((a, p) => a + p.lat, 0) / points.length,
    lng: points.reduce((a, p) => a + p.lng, 0) / points.length,
  };
}

function focusPoints(points: MapPoint[], cells: MapCell[], routes: MapRoute[]): { lat: number; lng: number }[] {
  if (cells.length) return cells.flatMap((c) => cellToBoundary(c.h3).map(([lat, lng]) => ({ lat, lng })));
  return [...points, ...routes.flatMap((r) => r.points)];
}

function GoogleCoverageMap({ points, cells, routes = [], selectedId, onSelect, height = 560 }: Props) {
  const c = useMemo(() => center(focusPoints(points, cells, routes)), [points, cells, routes]);
  return (
    <APIProvider apiKey={mapsConfig.apiKey}>
      <div style={{ height }} className="overflow-hidden rounded-lg border border-border">
        <Map defaultCenter={c} defaultZoom={13} mapId={mapsConfig.mapId} gestureHandling="greedy" disableDefaultUI={false}>
          {cells.map((cell) => (
            <Polygon
              key={cell.h3}
              paths={cellToBoundary(cell.h3).map(([lat, lng]) => ({ lat, lng }))}
              fillColor={CELL_COLORS[cell.coverage_class]?.fill ?? "#94a3b8"}
              fillOpacity={cell.coverage_class === "insufficient_data" ? 0.08 : 0.22}
              strokeColor="#ffffff"
              strokeWeight={1}
            />
          ))}
          {routes.map((r, i) => (
            <Polyline key={`route-${i}`} path={r.points} strokeColor={r.color} strokeWeight={3} strokeOpacity={0.85} />
          ))}
          {points.map((p) => (
            <AdvancedMarker key={p.id} position={{ lat: p.lat, lng: p.lng }} title={p.name} onClick={() => onSelect?.(p)}>
              <Pin
                background={pinColor(p)}
                borderColor={p.id === selectedId ? "#0f172a" : "#ffffff"}
                glyphColor="#ffffff"
                scale={p.id === selectedId ? 1.2 : 0.8}
              />
            </AdvancedMarker>
          ))}
        </Map>
      </div>
    </APIProvider>
  );
}

/** No-key, no-network map: projects points and H3 cells into an SVG. Used when
 * NEXT_PUBLIC_GOOGLE_MAPS_KEY is not set, and as the demo's offline fallback. */
function FallbackCoverageMap({ points, cells, routes = [], selectedId, onSelect, height = 560 }: Props) {
  const geo = useMemo(() => {
    const polys = cells.map((c) => ({ cell: c, ring: cellToBoundary(c.h3) }));
    // Frame the searched area when there is one; points elsewhere (e.g. customers in other emirates)
    // stay off-screen instead of shrinking the area of interest to a dot.
    const focus = focusPoints(points, cells, routes);
    if (!focus.length) return null;
    const lats = focus.map((p) => p.lat);
    const lngs = focus.map((p) => p.lng);
    const [minLat, maxLat, minLng, maxLng] = [Math.min(...lats), Math.max(...lats), Math.min(...lngs), Math.max(...lngs)];
    const k = Math.cos(((minLat + maxLat) / 2) * (Math.PI / 180));
    const w = Math.max((maxLng - minLng) * k, 1e-3);
    const h = Math.max(maxLat - minLat, 1e-3);
    const pad = 0.04 * Math.max(w, h);
    const W = 1000;
    const H = Math.round((W * (h + 2 * pad)) / (w + 2 * pad));
    const x = (lng: number) => (((lng - minLng) * k + pad) / (w + 2 * pad)) * W;
    const y = (lat: number) => ((maxLat - lat + pad) / (h + 2 * pad)) * H;
    const inView = (p: { lat: number; lng: number }) => {
      const [px, py] = [x(p.lng), y(p.lat)];
      return px >= 0 && px <= W && py >= 0 && py <= H;
    };
    const visible = points.filter(inView);
    return { polys, x, y, W, H, visible, hidden: points.length - visible.length };
  }, [points, cells, routes]);

  if (!geo) {
    return (
      <div style={{ height }} className="flex items-center justify-center rounded-lg border border-border text-sm text-muted-foreground">
        Nothing to show yet — import customers or run discovery.
      </div>
    );
  }
  return (
    <div className="relative overflow-hidden rounded-lg border border-border bg-muted/40">
      <svg viewBox={`0 0 ${geo.W} ${geo.H}`} style={{ maxHeight: height }} className="block h-auto w-full" role="img" aria-label="Coverage map">
        {geo.polys.map(({ cell, ring }) => (
          <polygon
            key={cell.h3}
            points={ring.map(([la, ln]) => `${geo.x(ln)},${geo.y(la)}`).join(" ")}
            fill={CELL_COLORS[cell.coverage_class]?.fill ?? "#94a3b8"}
            fillOpacity={cell.coverage_class === "insufficient_data" ? 0.08 : 0.22}
            stroke="#ffffff"
            strokeWidth={1}
          >
            <title>
              {`${CELL_COLORS[cell.coverage_class]?.label ?? cell.coverage_class} · ${cell.active_customers} customers · ${cell.icp_prospects} uncovered matches`}
            </title>
          </polygon>
        ))}
        {routes.map((r, i) => (
          <polyline
            key={`route-${i}`}
            points={r.points.map((p) => `${geo.x(p.lng)},${geo.y(p.lat)}`).join(" ")}
            fill="none"
            stroke={r.color}
            strokeWidth={2.5}
            strokeLinejoin="round"
            opacity={0.85}
          />
        ))}
        {geo.visible.map((p) => (
          <circle
            key={p.id}
            cx={geo.x(p.lng)}
            cy={geo.y(p.lat)}
            r={p.id === selectedId ? 9 : 5.5}
            fill={pinColor(p)}
            stroke={p.id === selectedId ? "#0f172a" : "#ffffff"}
            strokeWidth={p.id === selectedId ? 2.5 : 1.2}
            className="cursor-pointer"
            onClick={() => onSelect?.(p)}
          >
            <title>{`${p.name}${p.score !== null ? ` · score ${p.score}` : ""}`}</title>
          </circle>
        ))}
      </svg>
      <div className="absolute bottom-2 right-2 rounded bg-background/80 px-2 py-0.5 text-[10px] text-muted-foreground">
        {geo.hidden ? `${geo.hidden} accounts outside this area · ` : ""}Offline map (set NEXT_PUBLIC_GOOGLE_MAPS_KEY for Google Maps)
      </div>
    </div>
  );
}

export function MapLegend() {
  const pins: [string, string][] = [
    [PIN_COLORS.customer, "Customer"],
    [PIN_COLORS.lapsed_customer, "Lapsed customer"],
    [PIN_COLORS.hot, "Uncovered match, score ≥ 70"],
    [PIN_COLORS.warm, "Uncovered match, score < 70"],
  ];
  return (
    <div className="flex flex-wrap gap-x-5 gap-y-2 text-xs text-muted-foreground">
      {pins.map(([c, l]) => (
        <span key={l} className="flex items-center gap-1.5">
          <span className="inline-block size-3 rounded-full" style={{ background: c }} />
          {l}
        </span>
      ))}
      {Object.entries(CELL_COLORS).map(([k, v]) => (
        <span key={k} className="flex items-center gap-1.5">
          <span className="inline-block size-3 rounded-sm" style={{ background: v.fill, opacity: k === "insufficient_data" ? 0.3 : 0.5 }} />
          {v.label}
        </span>
      ))}
    </div>
  );
}
