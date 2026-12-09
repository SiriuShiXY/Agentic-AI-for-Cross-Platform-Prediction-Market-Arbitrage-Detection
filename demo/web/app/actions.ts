"use server";

// The one thing a viewer can change: a person's decision on a candidate pair.

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";

import { ApiError, postReview } from "@/lib/api";
import type { ReviewDecision } from "@/lib/types";

const DECISIONS: ReviewDecision[] = ["APPROVE", "REJECT", "RESET"];

export async function submitReview(formData: FormData): Promise<void> {
  const pairId = String(formData.get("pairId") ?? "");
  const decision = String(formData.get("decision") ?? "") as ReviewDecision;
  const reviewer = String(formData.get("reviewer") ?? "").trim();
  const note = String(formData.get("note") ?? "").trim();
  const page = `/pairs/${pairId}`;

  if (!DECISIONS.includes(decision)) redirect(`${page}?error=decision`);
  if (!reviewer) redirect(`${page}?error=reviewer`);

  try {
    await postReview(pairId, { decision, reviewer, note: note || null });
  } catch (error) {
    if (error instanceof ApiError && error.status < 500) redirect(`${page}?error=rejected`);
    throw error;
  }
  revalidatePath("/watchlist");
  revalidatePath("/live"); // with LIVE_PAIRS=approved a decision changes which pairs that page shows
  revalidatePath(page);
  redirect(`${page}?saved=${decision}`);
}
