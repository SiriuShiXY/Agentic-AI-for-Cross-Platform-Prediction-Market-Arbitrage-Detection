// Server-side access to the API. Pages are rendered on the server, so the browser never talks to
// the API directly and no CORS setup is needed. Everything here reads, except postReview.

import type { Candidates, DailyUpdate, Desk, EvaluationDetail, LivePair, LiveView, Pair, PairDetail, PairHistory, ReviewDecision } from "./types";

const API_BASE = (process.env.API_INTERNAL_URL ?? "http://localhost:8000").replace(/\/$/, "");

export class ApiError extends Error {
  constructor(
    readonly status: number,
    path: string,
  ) {
    super(`GET ${path} -> HTTP ${status}`);
  }
}

async function get<T>(path: string): Promise<T> {
  // Stored results can change between requests (a new run, a re-evaluation): never cache.
  const response = await fetch(`${API_BASE}${path}`, { cache: "no-store" });
  if (!response.ok) {
    throw new ApiError(response.status, path);
  }
  return (await response.json()) as T;
}

/** One priced direction of a pair in one scan round, with everything it was worked out from. */
export function getEvaluation(runId: string, evaluationId: string): Promise<EvaluationDetail> {
  return get<EvaluationDetail>(`/api/runs/${encodeURIComponent(runId)}/evaluations/${encodeURIComponent(evaluationId)}`);
}

export function listPairs(): Promise<Pair[]> {
  return get<Pair[]>("/api/pairs");
}

export function getPair(pairId: string): Promise<PairDetail> {
  return get<PairDetail>(`/api/pairs/${encodeURIComponent(pairId)}`);
}

/** Which pending pairs the Watchlist lists as candidates. Null when the API cannot be reached or does not have this yet: every pending pair is then listed. */
export async function getCandidates(): Promise<Candidates | null> {
  try {
    return await get<Candidates>("/api/candidates");
  } catch {
    return null;
  }
}

/** One pair's past: estimated net profit over time in `bins` steps, and its estimated arbitrages. */
export function getPairHistory(pairId: string, days: number, bins = 240): Promise<PairHistory> {
  return get<PairHistory>(`/api/pairs/${encodeURIComponent(pairId)}/history?days=${days}&bins=${bins}`);
}

/** The pairs the Live page shows, with where each venue's book is found. */
export function getLivePairs(): Promise<LivePair[]> {
  return get<LivePair[]>("/api/live/pairs");
}

/** Which pairs the Live page shows. Null when the API cannot be reached or does not have this yet: the pages then read as if it showed every pair. */
export async function getLiveView(): Promise<LiveView | null> {
  try {
    return await get<LiveView>("/api/live/view");
  } catch {
    return null;
  }
}

/** Kalshi's current books, passed through as-is so the Live page can ask for them from the web app's own origin. */
export function fetchKalshiBooks(): Promise<Response> {
  return fetch(`${API_BASE}/api/live/kalshi-books`, { cache: "no-store" });
}

/** Record a person's decision on a pair. The only call that changes anything. */
export async function postReview(pairId: string, body: { decision: ReviewDecision; reviewer: string; note: string | null }): Promise<void> {
  const path = `/api/pairs/${encodeURIComponent(pairId)}/review`;
  const response = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  if (!response.ok) {
    throw new ApiError(response.status, path);
  }
}

/** A CSV export, passed through as-is so the browser can download it from the web app's own origin. */
export function fetchExport(name: string, query: string): Promise<Response> {
  return fetch(`${API_BASE}/api/${name}${query ? `?${query}` : ""}`, { cache: "no-store" });
}

/** What the "Ask the Seeker" box offers. Null when the API cannot be reached or does not have the desk yet. */
export async function getDesk(): Promise<Desk | null> {
  try {
    return await get<Desk>("/api/desk");
  } catch {
    return null;
  }
}

/** The desk's two calls, passed through as-is so the box can make them from the web app's own origin. */
export function postDeskQuestion(body: unknown): Promise<Response> {
  return fetch(`${API_BASE}/api/desk/ask`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body), cache: "no-store" });
}

export function fetchDeskJob(jobId: string): Promise<Response> {
  return fetch(`${API_BASE}/api/desk/jobs/${encodeURIComponent(jobId)}`, { cache: "no-store" });
}

/** What the Verifier's latest daily run found changed. Null when the API cannot be reached. */
export async function getDailyUpdate(): Promise<DailyUpdate | null> {
  try {
    return await get<DailyUpdate>("/api/agents/daily");
  } catch {
    return null;
  }
}
