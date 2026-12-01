// Server-side access to the read API. Pages are rendered on the server, so the browser never
// talks to the API directly and no CORS setup is needed.

import type { EvaluationDetail, EvaluationSummary, Run } from "./types";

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

export function listRuns(): Promise<Run[]> {
  return get<Run[]>("/api/runs");
}

export function listEvaluations(runId: string): Promise<EvaluationSummary[]> {
  return get<EvaluationSummary[]>(`/api/runs/${encodeURIComponent(runId)}/evaluations`);
}

export function getEvaluation(runId: string, evaluationId: string): Promise<EvaluationDetail> {
  return get<EvaluationDetail>(`/api/runs/${encodeURIComponent(runId)}/evaluations/${encodeURIComponent(evaluationId)}`);
}
