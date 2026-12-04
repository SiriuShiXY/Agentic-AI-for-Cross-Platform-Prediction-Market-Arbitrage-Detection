// Kalshi's current order books for the Live page, relayed from the API. The browser cannot ask
// Kalshi itself (the venue sends no cross-origin headers), and the API reads Kalshi at most once
// a second however many pages ask.

import { fetchKalshiBooks } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const upstream = await fetchKalshiBooks();
    return new Response(upstream.body, {
      status: upstream.status,
      headers: { "content-type": upstream.headers.get("content-type") ?? "application/json", "cache-control": "no-store" },
    });
  } catch {
    return Response.json({ detail: "The API could not be reached." }, { status: 502, headers: { "cache-control": "no-store" } });
  }
}
