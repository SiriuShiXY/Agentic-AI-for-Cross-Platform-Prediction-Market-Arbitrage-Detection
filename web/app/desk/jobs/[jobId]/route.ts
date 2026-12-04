// Where a submitted question stands, relayed from the API. The box asks until the job has ended.

import { fetchDeskJob } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET(_request: Request, { params }: { params: Promise<{ jobId: string }> }) {
  const { jobId } = await params;
  try {
    const upstream = await fetchDeskJob(jobId);
    return new Response(upstream.body, {
      status: upstream.status,
      headers: { "content-type": upstream.headers.get("content-type") ?? "application/json", "cache-control": "no-store" },
    });
  } catch {
    return Response.json({ detail: "The API could not be reached." }, { status: 502, headers: { "cache-control": "no-store" } });
  }
}
