import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { requestJson } from "../shared/api";
import { AdvancedFilters, AppHeader, PageFooter, Panel } from "../shared/components";
import { numberValue, operatorLabel, ReviewTime, statusLabel, statusTone } from "./format";
import { ReviewDetails } from "./ReviewDetails";
import { DEFAULT_FILTERS, type ActionPayload, type ReviewActionName, type ReviewFilters, type ReviewItem, type ReviewPayload } from "./types";

function queryString(filters: ReviewFilters) {
  return new URLSearchParams(filters).toString();
}

function filtersFromUrl(): ReviewFilters {
  const values = new URLSearchParams(window.location.search);
  const integer = (name: string, fallback: string, maximum?: number) => {
    const parsed = Number(values.get(name));
    return Number.isInteger(parsed) && parsed >= 1 && (maximum === undefined || parsed <= maximum) ? String(parsed) : fallback;
  };
  const allowed = (name: string, fallback: string, options: readonly string[]) => {
    const value = values.get(name);
    return value !== null && options.includes(value) ? value : fallback;
  };
  return {
    page: integer("page", DEFAULT_FILTERS.page),
    pageSize: integer("pageSize", DEFAULT_FILTERS.pageSize, 100),
    q: (values.get("q") ?? DEFAULT_FILTERS.q).slice(0, 100),
    status: allowed("status", DEFAULT_FILTERS.status, ["", "needs_attention", "manually_queued", "resolved", "dismissed"]),
    itemType: allowed("itemType", DEFAULT_FILTERS.itemType, ["", "episodes", "movies"]),
    language: (values.get("language") ?? DEFAULT_FILTERS.language).slice(0, 20),
    sort: allowed("sort", DEFAULT_FILTERS.sort, ["updatedAt", "media", "language", "attempts", "status"]),
    direction: allowed("direction", DEFAULT_FILTERS.direction, ["asc", "desc"]),
  };
}

function actionResult(payload: ActionPayload) {
  if (payload.scanPending) return "File accepted; Bazarr scan is queued for retry.";
  return ({
    queued: "Manual retry queued for scheduler admission.",
    reopened: "Review reopened with refreshed evidence.",
    dismissed: "Review dismissed.",
    invalid: "The restored file is still invalid.",
    resolved: "Restored file accepted and Bazarr scan dispatched.",
  } as Record<string, string>)[payload.outcome || ""] || "Action completed.";
}

export function ReviewApp({ timeZone = "UTC", pollInterval = 20_000 }: { timeZone?: string; pollInterval?: number }) {
  const initialFilters = useRef(filtersFromUrl()).current;
  const [payload, setPayload] = useState<ReviewPayload | null>(null);
  const [filters, setFilters] = useState<ReviewFilters>(initialFilters);
  const [appliedFilters, setAppliedFilters] = useState<ReviewFilters>(initialFilters);
  const [initialLoading, setInitialLoading] = useState(true);
  const [foregroundLoading, setForegroundLoading] = useState(false);
  const [backgroundRefreshing, setBackgroundRefreshing] = useState(false);
  const [actionPending, setActionPending] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [actionMessage, setActionMessage] = useState("");
  const [actionError, setActionError] = useState(false);
  const [expandedIds, setExpandedIds] = useState<Set<number>>(new Set());
  const listAbortRef = useRef<AbortController | null>(null);
  const mutationRef = useRef(false);
  const appliedRef = useRef(appliedFilters);
  const statusRef = useRef<HTMLParagraphElement>(null);

  useEffect(() => { appliedRef.current = appliedFilters; }, [appliedFilters]);

  const load = useCallback(async (requested: ReviewFilters, mode: "initial" | "foreground" | "background" = "foreground") => {
    if (mutationRef.current) return false;
    if (mode === "background" && listAbortRef.current) return false;
    if (mode !== "background") {
      listAbortRef.current?.abort();
      setBackgroundRefreshing(false);
    }
    const controller = new AbortController();
    listAbortRef.current = controller;
    if (mode === "initial") setInitialLoading(true);
    if (mode === "foreground") setForegroundLoading(true);
    if (mode === "background") setBackgroundRefreshing(true);
    try {
      const data = await requestJson<ReviewPayload>(`/api/manual-reviews?${queryString(requested)}`, {}, controller.signal);
      if (controller.signal.aborted) return false;
      const next = {
        ...requested,
        page: String(numberValue(data.pagination?.page) || 1),
        pageSize: String(numberValue(data.pagination?.pageSize) || 20),
      };
      setPayload(data);
      const requestedReview = Number(new URLSearchParams(window.location.search).get("review"));
      const availableIds = new Set((data.items || []).map((item) => item.id));
      setExpandedIds((current) => {
        const currentId = [...current].find((id) => availableIds.has(id));
        const selectedId = (requestedReview && availableIds.has(requestedReview) ? requestedReview : currentId) ?? data.items?.[0]?.id;
        if (selectedId) {
          const selectedUrl = new URL(window.location.href);
          selectedUrl.searchParams.set("review", String(selectedId));
          window.history.replaceState(null, "", selectedUrl);
        }
        return selectedId ? new Set([selectedId]) : new Set();
      });
      setAppliedFilters(next);
      const url = new URL(window.location.href);
      Object.entries(next).forEach(([key, value]) => value ? url.searchParams.set(key, value) : url.searchParams.delete(key));
      window.history.replaceState(null, "", url);
      setLoadError("");
      return true;
    } catch (error) {
      if (controller.signal.aborted) return false;
      setLoadError(error instanceof Error ? error.message : "Manual reviews are unavailable.");
      return false;
    } finally {
      if (listAbortRef.current === controller) {
        listAbortRef.current = null;
        if (mode === "initial") setInitialLoading(false);
        if (mode === "foreground") setForegroundLoading(false);
        if (mode === "background") setBackgroundRefreshing(false);
      }
    }
  }, []);

  useEffect(() => {
    void load(initialFilters, "initial");
    const timer = window.setInterval(() => {
      if (!document.hidden && !mutationRef.current && !listAbortRef.current) void load(appliedRef.current, "background");
    }, pollInterval);
    return () => {
      window.clearInterval(timer);
      const activeRequest = listAbortRef.current;
      activeRequest?.abort();
      if (listAbortRef.current === activeRequest) listAbortRef.current = null;
    };
  }, [load, pollInterval]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const next = { ...filters, page: "1" };
    setFilters(next);
    void load(next, "foreground");
  };

  const changePage = (delta: number) => {
    const next = { ...appliedFilters, page: String(Math.max(1, numberValue(appliedFilters.page) + delta)) };
    setFilters(next);
    void load(next, "foreground");
  };

  const performAction = async (item: ReviewItem, action: ReviewActionName, button: HTMLButtonElement) => {
    const confirmations: Partial<Record<ReviewActionName, string>> = {
      queue_retry: "queue one manual retry",
      dismiss: "dismiss this review",
    };
    if (confirmations[action] && !window.confirm(`Are you sure you want to ${confirmations[action]}?`)) return;
    if (mutationRef.current) return;
    listAbortRef.current?.abort();
    listAbortRef.current = null;
    setBackgroundRefreshing(false);
    setForegroundLoading(false);
    mutationRef.current = true;
    setActionPending(true);
    setActionMessage("");
    setActionError(false);
    try {
      const result = await requestJson<ActionPayload>(`/api/manual-reviews/${item.id}/actions`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Bazarr-Autotranslate-Action": "manual-review" },
        body: JSON.stringify({ action, expectedUpdatedAt: numberValue(item.updatedAt),
          ...(action === "reopen" ? { requestId: globalThis.crypto?.randomUUID?.() || `${Date.now()}_${Math.random().toString(36).slice(2)}` } : {}) }),
      });
      setActionMessage(actionResult(result));
      setActionError(result.outcome === "invalid");
      mutationRef.current = false;
      await load(appliedRef.current, "foreground");
      setActionPending(false);
      window.setTimeout(() => {
        if (document.body.contains(button)) button.focus({ preventScroll: true });
        else statusRef.current?.focus({ preventScroll: true });
      });
    } catch (error) {
      setActionMessage(error instanceof Error ? error.message : "Action failed.");
      setActionError(true);
      mutationRef.current = false;
      setActionPending(false);
      window.setTimeout(() => button.focus({ preventScroll: true }));
    }
  };

  const updateFilter = (key: keyof ReviewFilters, value: string) => setFilters((current) => ({ ...current, [key]: value }));

  const resetUnavailableFilters = () => {
    setFilters(DEFAULT_FILTERS);
    setAppliedFilters(DEFAULT_FILTERS);
    appliedRef.current = DEFAULT_FILTERS;
    const url = new URL(window.location.href);
    [...Object.keys(DEFAULT_FILTERS), "review"].forEach((key) => url.searchParams.delete(key));
    window.history.replaceState(null, "", url);
    void load(DEFAULT_FILTERS, "initial");
  };

  if (!payload && initialLoading) return <main className="dashboard-shell review-shell" aria-busy="true"><h1>Manual review</h1><p className="loading">Loading manual reviews…</p></main>;

  if (!payload) return <main className="dashboard-shell review-shell">
    <AppHeader eyebrow="Operator recovery" title="Manual review" description="Review unresolved cues, remember names, or queue recovery." current="review" />
    <Panel className="review-unavailable"><div role="alert"><h2>Manual reviews are unavailable</h2><p>{loadError || "The review service could not be reached."}</p></div>
      <div className="review-filter-actions"><button className="btn btn-primary" type="button" onClick={() => void load(appliedFilters, "initial")}>Retry</button>
        <button className="btn btn-secondary" type="button" onClick={resetUnavailableFilters}>Reset filters</button></div>
    </Panel>
  </main>;

  const counts = payload.counts || {};
  const page = numberValue(payload.pagination?.page) || 1;
  const pageSize = numberValue(payload.pagination?.pageSize) || 20;
  const total = numberValue(payload.pagination?.total);
  const mutationsDisabled = actionPending || !payload.actionsEnabled || Boolean(loadError);

  return <main className="dashboard-shell review-shell" aria-busy={foregroundLoading || actionPending}>
    <AppHeader
      eyebrow="Operator recovery"
      title="Manual review"
      description="Review unresolved cues, remember names, or queue recovery."
      current="review"
      action={<button className={`btn btn-primary${foregroundLoading ? " is-loading" : ""}`} type="button" disabled={foregroundLoading || actionPending} aria-busy={foregroundLoading} onClick={() => void load(appliedFilters, "foreground")}>{foregroundLoading ? "Refreshing…" : "Refresh now"}</button>}
    />
    {loadError && <p className="review-error" role="alert">Could not refresh manual reviews. Existing data may be stale. {loadError}</p>}
    {!payload.actionsEnabled && <p className="review-notice" id="review-disabled-note" role="status">Manual actions are disabled. Review records and controls remain available in read-only form.</p>}
    {Boolean(payload.aiReview?.ollamaWaiting) && <p className="review-notice" role="status">Some Ollama assessments are waiting to retry. Open a review for details.</p>}
    <section className="review-summary" aria-label="Manual review summary" aria-live="polite">
      {[ ["Needs attention", counts.needsAttention, "tone-warning"], ["Manually queued", counts.manuallyQueued, "tone-accent"], ["Resolved", counts.resolved, "tone-success"], ["Dismissed", counts.dismissed, ""] ].map(([label, value, tone]) =>
        <span className={`review-summary-item ${tone}`} key={String(label)}><span>{label}</span><strong>{numberValue(value).toLocaleString()}</strong></span>)}
    </section>
    <Panel>
      <form className="review-filters" onSubmit={submit}>
        <label className="filter-search">Search<input maxLength={100} value={filters.q} placeholder="Media, episode, language, or reason" onChange={(event) => updateFilter("q", event.target.value)} /></label>
        <label>Status<select value={filters.status} onChange={(event) => updateFilter("status", event.target.value)}><option value="">All statuses</option>{["needs_attention", "manually_queued", "resolved", "dismissed"].map((value) => <option value={value} key={value}>{statusLabel(value)}</option>)}</select></label>
        <AdvancedFilters><label>Type<select value={filters.itemType} onChange={(event) => updateFilter("itemType", event.target.value)}><option value="">All types</option><option value="episodes">Episodes</option><option value="movies">Movies</option></select></label>
          <label>Language<input maxLength={20} value={filters.language} placeholder="et" onChange={(event) => updateFilter("language", event.target.value)} /></label>
          <label>Sort<select value={filters.sort} onChange={(event) => updateFilter("sort", event.target.value)}>{[["updatedAt", "Updated"], ["media", "Media"], ["language", "Language"], ["attempts", "Retries completed"], ["status", "Status"]].map(([value, text]) => <option value={value} key={value}>{text}</option>)}</select></label>
          <label>Direction<select value={filters.direction} onChange={(event) => updateFilter("direction", event.target.value)}><option value="desc">Descending</option><option value="asc">Ascending</option></select></label></AdvancedFilters>
        <div className="review-filter-actions"><button className="btn btn-primary" type="submit" disabled={foregroundLoading || actionPending}>Apply filters</button>
          <button className="btn btn-secondary" type="button" disabled={foregroundLoading || actionPending} onClick={() => { setFilters(DEFAULT_FILTERS); void load(DEFAULT_FILTERS, "foreground"); }}>Clear filters</button></div>
      </form>
      {backgroundRefreshing && <span className="visually-hidden" role="status">Refreshing review records in the background</span>}
      <p ref={statusRef} className={`review-action-status ${actionError ? "is-error" : ""}`} role={actionError ? "alert" : "status"} aria-live={actionError ? "assertive" : "polite"} tabIndex={-1}>
        {actionMessage || `${total.toLocaleString()} review record${total === 1 ? "" : "s"}`}
      </p>
      {!payload.items?.length ? <p className="empty-state">No manual reviews match these filters.</p> : <div className="review-workspace">
        <aside className="review-list" aria-label="Reviews"><h2>Choose an episode</h2>{payload.items.map((item) => {
          const selected = expandedIds.has(item.id), title = item.media?.title || `${item.itemType || "media"} ${item.itemId}`;
          return <button type="button" className={`review-list-item${selected ? " is-selected" : ""}`} aria-pressed={selected} key={item.id} onClick={() => {
            setExpandedIds(new Set([item.id])); const url = new URL(window.location.href); url.searchParams.set("review", String(item.id)); window.history.replaceState(null, "", url);
          }}><span><strong>{title}</strong><small>{item.media?.episodeCode || operatorLabel(item.itemType || "media")} · {item.targetLanguage || "—"}</small></span><span className={`badge ${statusTone(item.status)}`}>{item.aiReview?.state === "active" ? "AI assessing" : item.aiReview?.state === "queued" ? "AI queued" : statusLabel(item.status)}</span></button>;
        })}</aside>
        <section className="review-selected" aria-label="Selected review">{(() => {
          const item = payload.items?.find((value) => expandedIds.has(value.id));
          if (!item) return <div className="review-select-prompt"><h2>Select an episode</h2><p>Choose a review to compare cues and decide what happens next.</p></div>;
          const title = item.media?.title || `${item.itemType || "media"} ${item.itemId}`;
          return <><header className="selected-media-header"><div><p className="eyebrow">{item.itemType === "episodes" ? `Season ${item.media?.seasonNumber ?? "—"} · Episode ${item.media?.episodeNumber ?? "—"}` : operatorLabel(item.itemType || "media")}</p><h2>{title}{item.media?.episodeCode ? ` · ${item.media.episodeCode}` : ""}</h2><p>{item.media?.episodeTitle || ""} · {item.sourceLanguage || "—"} → {item.targetLanguage || "—"}</p></div><ReviewTime value={item.updatedAt} timeZone={timeZone} /></header>
            <div className="review-actions">
              {item.allowedActions?.includes("recheck") && <button className="btn btn-sm btn-primary" disabled={mutationsDisabled} onClick={(event) => void performAction(item, "recheck", event.currentTarget)}>Recheck files</button>}
              {item.allowedActions?.includes("queue_retry") && <button className="btn btn-sm btn-secondary" disabled={mutationsDisabled} onClick={(event) => void performAction(item, "queue_retry", event.currentTarget)}>Retry recovery</button>}
              {item.allowedActions?.includes("dismiss") && <button className="btn btn-sm btn-danger" disabled={mutationsDisabled} onClick={(event) => void performAction(item, "dismiss", event.currentTarget)}>Ignore review</button>}
              {item.allowedActions?.includes("reopen") && <button className="btn btn-sm btn-primary" disabled={mutationsDisabled} onClick={(event) => void performAction(item, "reopen", event.currentTarget)}>Reopen review</button>}
            </div>
            <ReviewDetails item={item} timeZone={timeZone} disabled={mutationsDisabled} onMutation={(pending, message) => { mutationRef.current = pending; setActionPending(pending); if (pending) { listAbortRef.current?.abort(); listAbortRef.current = null; } else if (message) { setActionMessage(message); setActionError(false); void load(appliedRef.current, "foreground"); } }} /></>;
        })()}</section>
      </div>}
      <nav className="review-pagination" aria-label="Manual review pages">
        <button className="btn btn-secondary" type="button" disabled={page <= 1 || foregroundLoading || actionPending} onClick={() => changePage(-1)}>Previous</button>
        <span>Page {page.toLocaleString()} · {total.toLocaleString()} records</span>
        <button className="btn btn-secondary" type="button" disabled={(page * pageSize) >= total || foregroundLoading || actionPending} onClick={() => changePage(1)}>Next</button>
      </nav>
    </Panel>
    <PageFooter review />
  </main>;
}
