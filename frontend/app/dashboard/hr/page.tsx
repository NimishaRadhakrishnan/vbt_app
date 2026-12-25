"use client";

/**
 * HR Dashboard — officer monitoring.
 *
 * WHAT THIS PAGE IS, AND WHAT IT DELIBERATELY IS NOT
 * --------------------------------------------------
 * It is a read-only window onto officers: where they are now, who attended
 * when, and how one officer's month looks. It contains no action that
 * changes anything — no approvals, no assignments, no stock, no kudos.
 * That is not an oversight: HR holds company-wide READ scope and no
 * authority at all (`officer_scope.sees_all_officers` is true for HR,
 * `can_supervise_officer` is false for HR, by design). A button here that
 * HR could press would be a button the API refuses.
 *
 * THE ROLE CHECK BELOW IS A CONVENIENCE, NOT THE PROTECTION
 * --------------------------------------------------------
 * Hiding a page in the client protects nothing: anyone can type the URL
 * and read the bundle. Every endpoint this page calls is gated server-side
 * — `/location/active`, `/attendance/roster-status`, `/attendance`, and
 * `/attendance/monthly-summary` all require `TeamAccess` (admin, HR, or a
 * caller with officers reporting to them) and all filter their rows
 * through `visible_officer_ids`. So a field officer who opens this URL
 * sees the page frame and 403s in every panel, which is the correct
 * outcome. The redirect is there so they do not land somewhere useless,
 * not to keep them out.
 *
 * NO PLACEHOHOLDER FIGURES
 * ------------------------
 * Every number comes from an endpoint. Where a figure cannot be computed
 * from what the database records — an attendance percentage needs a
 * per-officer expected-days field that does not exist — the API returns it
 * in `unavailable` and this page says so in words instead of showing a
 * plausible number. An officer with no data shows zeros, which is true.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import dynamic from "next/dynamic";
import {
  AlertCircle,
  CalendarDays,
  ChevronRight,
  Clock,
  MapPin,
  RefreshCw,
  Search,
  Users,
} from "lucide-react";

import { useAuth } from "@/lib/auth-context";
import { apiFetch } from "@/lib/api/client";
import {
  computeLiveOfficers,
  formatSpeed,
  type LiveOfficer,
  type RawActiveLocation,
} from "@/lib/officerStatus";

const MapComponent = dynamic(() => import("../MapComponent"), {
  ssr: false,
  loading: () => (
    <div className="w-full h-full min-h-[480px] grid place-items-center rounded-xl border border-slate-200 bg-slate-50 text-sm text-slate-400">
      Loading map…
    </div>
  ),
});

type TabKey = "live" | "attendance" | "officers";

interface RosterRow {
  officer_id: string;
  full_name: string;
  role: string;
  checked_in: boolean;
  check_in_time: string | null;
  is_late: boolean;
  checked_out: boolean;
}

interface MonthlyOfficer {
  officer_id: string;
  full_name: string;
  employee_id: string | null;
  present_days: number;
  late_days: number;
  closed_days: number;
  leave_days: number;
  worked_hours: number;
}

interface MonthlySummary {
  month: string;
  working_days: number;
  working_days_elapsed: number;
  late_after: string;
  officers: MonthlyOfficer[];
  unavailable: { field: string; why: string }[];
}

interface DayAttendanceRow {
  user_id: string;
  user_name: string;
  employee_id: string;
  check_in_time: string | null;
  check_out_time: string | null;
}

/** YYYY-MM-DD / YYYY-MM for an <input type="date"|"month"> in company terms. */
function todayISO(): string {
  return new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
}
function thisMonthISO(): string {
  return todayISO().slice(0, 7);
}

const IST_TIME = new Intl.DateTimeFormat("en-US", {
  timeZone: "Asia/Kolkata",
  hour: "numeric",
  minute: "2-digit",
  hour12: true,
});
function clock(iso: string | null): string {
  if (!iso) return "—";
  const t = Date.parse(iso);
  return Number.isFinite(t) ? IST_TIME.format(new Date(t)) : "—";
}

function Stat({
  label,
  value,
  tone = "slate",
  hint,
}: {
  label: string;
  value: string | number;
  tone?: "slate" | "green" | "amber" | "red";
  hint?: string;
}) {
  const toneClass = {
    slate: "text-slate-900",
    // `success`, not `green`: tailwind.config.js remaps green-* to the
    // brand maroon (green-700 = #9f1d1d), so "Active now" rendered in
    // the same red as an error. `success-*` is the real green.
    green: "text-success-700",
    amber: "text-amber-700",
    red: "text-red-700",
  }[tone];
  return (
    <div className="bg-white rounded-xl border border-slate-200 p-4">
      <p className="text-[11px] font-semibold uppercase tracking-wider text-slate-500">{label}</p>
      <p className={`mt-1 text-2xl font-bold tabular-nums ${toneClass}`}>{value}</p>
      {hint && <p className="mt-1 text-[11px] text-slate-400 leading-snug">{hint}</p>}
    </div>
  );
}

function Problem({ message }: { message: string }) {
  return (
    <div className="flex items-start gap-2 rounded-xl border border-red-100 bg-red-50 p-4 text-sm text-red-700">
      <AlertCircle className="mt-0.5 h-4 w-4 flex-shrink-0" />
      <span>{message}</span>
    </div>
  );
}

export default function HrDashboardPage() {
  const { user, isLoading: authLoading } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (!authLoading && !user) router.replace("/login");
  }, [authLoading, user, router]);

  // Admin is admitted as well: an admin can already do everything here and
  // needs to be able to see what HR sees when answering a question about it.
  useEffect(() => {
    if (!authLoading && user && user.role !== "hr" && user.role !== "admin") {
      router.replace("/dashboard");
    }
  }, [authLoading, user, router]);

  const [tab, setTab] = useState<TabKey>("live");
  const [search, setSearch] = useState("");

  // --- Live ---------------------------------------------------------------
  const [roster, setRoster] = useState<RosterRow[]>([]);
  const [locations, setLocations] = useState<RawActiveLocation[]>([]);
  const [liveError, setLiveError] = useState("");
  const [liveLoading, setLiveLoading] = useState(true);
  const [lastSynced, setLastSynced] = useState<number | null>(null);
  const [selectedMarker, setSelectedMarker] = useState<any>(null);

  const loadLive = useCallback(async ({ silent = false }: { silent?: boolean } = {}) => {
    if (!silent) setLiveLoading(true);
    try {
      // The roster is also the officer list: `GET /users` is admin-only, and
      // deliberately stays that way (it carries device ids), so HR's roster
      // comes from the attendance endpoint it is already entitled to.
      const [rosterData, locationData] = await Promise.all([
        apiFetch<RosterRow[]>("/attendance/roster-status"),
        apiFetch<RawActiveLocation[]>("/location/active"),
      ]);
      setRoster(rosterData || []);
      setLocations(locationData || []);
      setLiveError("");
      setLastSynced(Date.now());
    } catch (err: any) {
      setLiveError(
        err?.message || "Couldn't load live officer positions. The map may be out of date.",
      );
    } finally {
      setLiveLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!user || (user.role !== "hr" && user.role !== "admin")) return;
    loadLive();
    // Matches the main dashboard's live refresh. Silent so the table does
    // not flash a spinner every half minute while someone is reading it.
    const id = setInterval(() => loadLive({ silent: true }), 30000);
    return () => clearInterval(id);
  }, [user, loadLive]);

  const liveOfficers: LiveOfficer[] = useMemo(
    () =>
      computeLiveOfficers(
        roster.map((r) => ({ id: r.officer_id, full_name: r.full_name, role: r.role })),
        locations,
      ),
    [roster, locations],
  );

  // The requirement asks for "active / inactive / offline". Those are
  // mapped onto the statuses the tracking system actually produces rather
  // than invented: an officer whose phone has never reported is not the
  // same as one who reported an hour ago and went quiet, and collapsing
  // the two would hide the difference that matters when chasing someone.
  const liveBuckets = useMemo(() => {
    const active = liveOfficers.filter((o) => o.status === "Active");
    const lowAccuracy = liveOfficers.filter((o) => o.status === "Low accuracy");
    const stale = liveOfficers.filter((o) => o.status === "Stale");
    const offline = liveOfficers.filter((o) => o.status === "Location unavailable");
    return { active, lowAccuracy, stale, offline };
  }, [liveOfficers]);

  const filteredLive = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return liveOfficers;
    return liveOfficers.filter((o) => o.name.toLowerCase().includes(q));
  }, [liveOfficers, search]);

  // --- Attendance ---------------------------------------------------------
  const [mode, setMode] = useState<"day" | "month">("day");
  const [day, setDay] = useState(todayISO());
  const [month, setMonth] = useState(thisMonthISO());
  const [dayRows, setDayRows] = useState<DayAttendanceRow[]>([]);
  const [monthly, setMonthly] = useState<MonthlySummary | null>(null);
  const [attLoading, setAttLoading] = useState(false);
  const [attError, setAttError] = useState("");

  useEffect(() => {
    if (tab !== "attendance") return;
    if (!user || (user.role !== "hr" && user.role !== "admin")) return;
    let cancelled = false;
    setAttLoading(true);
    setAttError("");
    const req =
      mode === "day"
        ? apiFetch<DayAttendanceRow[]>(`/attendance?date=${day}`).then((rows) => {
            if (!cancelled) setDayRows(rows || []);
          })
        : apiFetch<MonthlySummary>(`/attendance/monthly-summary?month=${month}`).then((s) => {
            if (!cancelled) setMonthly(s);
          });
    req
      .catch((err: any) => {
        if (!cancelled) setAttError(err?.message || "Couldn't load attendance for that period.");
      })
      .finally(() => {
        if (!cancelled) setAttLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [tab, mode, day, month, user]);

  const filteredDayRows = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return dayRows;
    return dayRows.filter(
      (r) =>
        (r.user_name || "").toLowerCase().includes(q) ||
        (r.employee_id || "").toLowerCase().includes(q),
    );
  }, [dayRows, search]);

  const filteredMonthOfficers = useMemo(() => {
    const list = monthly?.officers || [];
    const q = search.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (o) =>
        o.full_name.toLowerCase().includes(q) ||
        (o.employee_id || "").toLowerCase().includes(q),
    );
  }, [monthly, search]);

  const filteredRoster = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return roster;
    return roster.filter((r) => r.full_name.toLowerCase().includes(q));
  }, [roster, search]);

  if (authLoading || !user) {
    return (
      <div className="min-h-screen grid place-items-center text-sm text-slate-400">Loading…</div>
    );
  }

  const TABS: { key: TabKey; label: string; icon: typeof MapPin }[] = [
    { key: "live", label: "Live Location", icon: MapPin },
    { key: "attendance", label: "Attendance", icon: CalendarDays },
    { key: "officers", label: "Officers", icon: Users },
  ];

  return (
    <div className="min-h-screen bg-slate-50">
      <div className="mx-auto max-w-7xl px-4 py-6 sm:px-6 lg:px-8">
        <header className="mb-6">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              {/* No "back to dashboard" link: for an HR account this page
                  IS the dashboard - /dashboard redirects here. An admin
                  arrives from the sidebar, which stays available to them. */}
              <h1 className="text-xl font-bold text-slate-900 sm:text-2xl">HR Dashboard</h1>
              <p className="mt-1 text-sm text-slate-500">
                Officer monitoring — live location, attendance, and monthly performance.
              </p>
            </div>
            <button
              onClick={() => loadLive()}
              className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
            >
              <RefreshCw className={`h-4 w-4 ${liveLoading ? "animate-spin" : ""}`} />
              Refresh
            </button>
          </div>
          {lastSynced && (
            <p className="mt-2 text-[11px] text-slate-400">
              Live data last updated {clock(new Date(lastSynced).toISOString())} · refreshes every 30s
            </p>
          )}
        </header>

        {/* Tabs — horizontally scrollable so three tabs never wrap or
            overflow on a narrow phone. */}
        <div className="mb-5 -mx-4 overflow-x-auto px-4 sm:mx-0 sm:px-0">
          <div className="inline-flex min-w-full gap-1 rounded-xl border border-slate-200 bg-white p-1 sm:min-w-0">
            {TABS.map(({ key, label, icon: Icon }) => (
              <button
                key={key}
                onClick={() => setTab(key)}
                className={`inline-flex flex-1 items-center justify-center gap-2 whitespace-nowrap rounded-lg px-4 py-2 text-sm font-semibold transition ${
                  tab === key
                    ? "bg-slate-900 text-white"
                    : "text-slate-600 hover:bg-slate-50"
                }`}
              >
                <Icon className="h-4 w-4" />
                {label}
              </button>
            ))}
          </div>
        </div>

        {/* One search box, applied to whichever tab is open. */}
        <div className="mb-5 relative">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search officers by name or employee ID…"
            className="w-full rounded-lg border border-slate-200 bg-white py-2.5 pl-10 pr-3 text-sm text-slate-900 placeholder:text-slate-400 focus:border-slate-400 focus:outline-none"
          />
        </div>

        {/* ---------------- LIVE ---------------- */}
        {tab === "live" && (
          <div className="space-y-5">
            {liveError && <Problem message={liveError} />}

            <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
              <Stat
                label="Active now"
                value={liveBuckets.active.length}
                tone="green"
                hint="Reporting a fresh position"
              />
              <Stat
                label="Low accuracy"
                value={liveBuckets.lowAccuracy.length}
                tone="amber"
                hint="Reporting, but imprecisely"
              />
              <Stat
                label="Gone quiet"
                value={liveBuckets.stale.length}
                tone="amber"
                hint="Reported earlier, now stale"
              />
              <Stat
                label="No location"
                value={liveBuckets.offline.length}
                tone="slate"
                hint="Offline or never reported"
              />
            </div>

            <div className="h-[460px] overflow-hidden rounded-xl sm:h-[560px]">
              <MapComponent
                officers={filteredLive}
                dealers={[]}
                farmers={[]}
                selectedMarker={selectedMarker}
                onMarkerClick={setSelectedMarker}
                filterDistrict="All"
              />
            </div>

            <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
              <div className="overflow-x-auto">
                <table className="min-w-full text-sm">
                  <thead className="bg-slate-50 text-left text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                    <tr>
                      <th className="px-4 py-3">Officer</th>
                      <th className="px-4 py-3">Status</th>
                      <th className="px-4 py-3">Last logged action</th>
                      <th className="px-4 py-3">Speed</th>
                      <th className="px-4 py-3">Battery</th>
                      <th className="px-4 py-3" />
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {filteredLive.length === 0 && (
                      <tr>
                        <td colSpan={6} className="px-4 py-10 text-center text-sm italic text-slate-400">
                          {liveLoading ? "Loading officers…" : "No officers match that search."}
                        </td>
                      </tr>
                    )}
                    {filteredLive.map((o) => (
                      <tr key={o.id} className="hover:bg-slate-50">
                        <td className="px-4 py-3 font-medium text-slate-900">{o.name}</td>
                        <td className="px-4 py-3">
                          <span
                            className={`inline-flex rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                              o.status === "Active"
                                ? "bg-success-50 text-success-700"
                                : o.status === "Location unavailable"
                                  ? "bg-slate-100 text-slate-600"
                                  : "bg-amber-50 text-amber-700"
                            }`}
                          >
                            {o.status}
                          </span>
                        </td>
                        <td className="px-4 py-3 text-slate-600">{o.lastVisit}</td>
                        <td className="px-4 py-3 tabular-nums text-slate-600">
                          {formatSpeed(o.speed)}
                        </td>
                        <td className="px-4 py-3 tabular-nums text-slate-600">
                          {o.battery === null ? "—" : `${o.battery}%`}
                        </td>
                        <td className="px-4 py-3 text-right">
                          <Link
                            href={`/dashboard/officers/${o.id}`}
                            className="inline-flex items-center gap-1 text-xs font-semibold text-blue-600 hover:text-blue-800"
                          >
                            Monthly view <ChevronRight className="h-3 w-3" />
                          </Link>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        )}

        {/* ---------------- ATTENDANCE ---------------- */}
        {tab === "attendance" && (
          <div className="space-y-5">
            <div className="flex flex-wrap items-center gap-3 rounded-xl border border-slate-200 bg-white p-4">
              <div className="inline-flex rounded-lg border border-slate-200 p-1">
                {(["day", "month"] as const).map((m) => (
                  <button
                    key={m}
                    onClick={() => setMode(m)}
                    className={`rounded-md px-3 py-1.5 text-sm font-semibold capitalize ${
                      mode === m ? "bg-slate-900 text-white" : "text-slate-600 hover:bg-slate-50"
                    }`}
                  >
                    {m === "day" ? "By date" : "By month"}
                  </button>
                ))}
              </div>
              {mode === "day" ? (
                <input
                  type="date"
                  value={day}
                  max={todayISO()}
                  onChange={(e) => setDay(e.target.value)}
                  className="rounded-lg border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
                />
              ) : (
                <input
                  type="month"
                  value={month}
                  max={thisMonthISO()}
                  onChange={(e) => setMonth(e.target.value)}
                  className="rounded-lg border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
                />
              )}
              {attLoading && <span className="text-xs text-slate-400">Loading…</span>}
            </div>

            {attError && <Problem message={attError} />}

            {mode === "day" && !attError && (
              <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
                <div className="overflow-x-auto">
                  <table className="min-w-full text-sm">
                    <thead className="bg-slate-50 text-left text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                      <tr>
                        <th className="px-4 py-3">Officer</th>
                        <th className="px-4 py-3">Employee ID</th>
                        <th className="px-4 py-3">Checked in</th>
                        <th className="px-4 py-3">Checked out</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {filteredDayRows.length === 0 && (
                        <tr>
                          <td colSpan={4} className="px-4 py-10 text-center text-sm italic text-slate-400">
                            {attLoading
                              ? "Loading…"
                              : "No attendance recorded for this date. Nobody checked in, rather than data missing."}
                          </td>
                        </tr>
                      )}
                      {filteredDayRows.map((r, i) => (
                        <tr key={`${r.user_id}-${i}`} className="hover:bg-slate-50">
                          <td className="px-4 py-3 font-medium text-slate-900">{r.user_name}</td>
                          <td className="px-4 py-3 text-slate-500">{r.employee_id}</td>
                          <td className="px-4 py-3 tabular-nums text-slate-600">
                            {clock(r.check_in_time)}
                          </td>
                          <td className="px-4 py-3 tabular-nums text-slate-600">
                            {r.check_out_time ? clock(r.check_out_time) : "Still open"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {mode === "month" && monthly && !attError && (
              <>
                <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                  <Stat
                    label="Working days"
                    value={monthly.working_days}
                    hint="Mon–Sat, minus company holidays"
                  />
                  <Stat
                    label="Elapsed so far"
                    value={monthly.working_days_elapsed}
                    hint="A running month is not judged on its full length"
                  />
                  <Stat label="Officers" value={monthly.officers.length} />
                  <Stat
                    label="Late after"
                    value={monthly.late_after}
                    hint="Company check-in threshold"
                  />
                </div>

                {monthly.unavailable?.length > 0 && (
                  <div className="rounded-xl border border-amber-100 bg-amber-50 p-4">
                    <p className="text-xs font-semibold uppercase tracking-wider text-amber-800">
                      Not shown, because it isn&apos;t recorded
                    </p>
                    <ul className="mt-2 space-y-1.5">
                      {monthly.unavailable.map((u) => (
                        <li key={u.field} className="text-xs leading-relaxed text-amber-700">
                          {u.why}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
                  <div className="overflow-x-auto">
                    <table className="min-w-full text-sm">
                      <thead className="bg-slate-50 text-left text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                        <tr>
                          <th className="px-4 py-3">Officer</th>
                          <th className="px-4 py-3">Employee ID</th>
                          <th className="px-4 py-3 text-right">Present</th>
                          <th className="px-4 py-3 text-right">Late</th>
                          <th className="px-4 py-3 text-right">Approved leave</th>
                          <th className="px-4 py-3 text-right">Hours</th>
                          <th className="px-4 py-3" />
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100">
                        {filteredMonthOfficers.length === 0 && (
                          <tr>
                            <td colSpan={7} className="px-4 py-10 text-center text-sm italic text-slate-400">
                              No officers match that search.
                            </td>
                          </tr>
                        )}
                        {filteredMonthOfficers.map((o) => (
                          <tr key={o.officer_id} className="hover:bg-slate-50">
                            <td className="px-4 py-3 font-medium text-slate-900">{o.full_name}</td>
                            <td className="px-4 py-3 text-slate-500">{o.employee_id || "—"}</td>
                            <td className="px-4 py-3 text-right tabular-nums text-slate-900">
                              {o.present_days}
                              <span className="text-slate-400">
                                {" "}
                                / {monthly.working_days_elapsed}
                              </span>
                            </td>
                            <td
                              className={`px-4 py-3 text-right tabular-nums ${
                                o.late_days > 0 ? "font-semibold text-amber-700" : "text-slate-500"
                              }`}
                            >
                              {o.late_days}
                            </td>
                            <td className="px-4 py-3 text-right tabular-nums text-slate-600">
                              {o.leave_days}
                            </td>
                            <td className="px-4 py-3 text-right tabular-nums text-slate-600">
                              {/* Only days with both a check-in and a check-out
                                  contribute. An officer who never checked out
                                  adds nothing rather than an assumed shift. */}
                              {o.worked_hours.toFixed(1)}
                            </td>
                            <td className="px-4 py-3 text-right">
                              <Link
                                href={`/dashboard/officers/${o.officer_id}`}
                                className="inline-flex items-center gap-1 text-xs font-semibold text-blue-600 hover:text-blue-800"
                              >
                                Open <ChevronRight className="h-3 w-3" />
                              </Link>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
                <p className="text-[11px] leading-relaxed text-slate-400">
                  Hours count only days with both a check-in and a check-out. Approved
                  leave is counted on working days only, so a Sunday inside a leave
                  range is not charged as a day lost.
                </p>
              </>
            )}
          </div>
        )}

        {/* ---------------- OFFICERS ---------------- */}
        {tab === "officers" && (
          <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
            <div className="border-b border-slate-100 px-4 py-3">
              <p className="text-xs text-slate-500">
                Today&apos;s roster. Open an officer for their monthly performance —
                attendance, visits, targets and movement history.
              </p>
            </div>
            <div className="overflow-x-auto">
              <table className="min-w-full text-sm">
                <thead className="bg-slate-50 text-left text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  <tr>
                    <th className="px-4 py-3">Officer</th>
                    <th className="px-4 py-3">Today</th>
                    <th className="px-4 py-3">Checked in</th>
                    <th className="px-4 py-3" />
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {filteredRoster.length === 0 && (
                    <tr>
                      <td colSpan={4} className="px-4 py-10 text-center text-sm italic text-slate-400">
                        {liveLoading ? "Loading roster…" : "No officers match that search."}
                      </td>
                    </tr>
                  )}
                  {filteredRoster.map((r) => (
                    <tr key={r.officer_id} className="hover:bg-slate-50">
                      <td className="px-4 py-3 font-medium text-slate-900">{r.full_name}</td>
                      <td className="px-4 py-3">
                        {!r.checked_in ? (
                          <span className="inline-flex rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-600">
                            Not checked in
                          </span>
                        ) : r.is_late ? (
                          <span className="inline-flex items-center gap-1 rounded-full bg-amber-50 px-2 py-0.5 text-[11px] font-semibold text-amber-700">
                            <Clock className="h-3 w-3" /> Late
                          </span>
                        ) : (
                          <span className="inline-flex rounded-full bg-success-50 px-2 py-0.5 text-[11px] font-semibold text-success-700">
                            On time
                          </span>
                        )}
                        {r.checked_out && (
                          <span className="ml-1.5 inline-flex rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-500">
                            out
                          </span>
                        )}
                      </td>
                      <td className="px-4 py-3 tabular-nums text-slate-600">
                        {clock(r.check_in_time)}
                      </td>
                      <td className="px-4 py-3 text-right">
                        <Link
                          href={`/dashboard/officers/${r.officer_id}`}
                          className="inline-flex items-center gap-1 text-xs font-semibold text-blue-600 hover:text-blue-800"
                        >
                          Monthly view <ChevronRight className="h-3 w-3" />
                        </Link>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
