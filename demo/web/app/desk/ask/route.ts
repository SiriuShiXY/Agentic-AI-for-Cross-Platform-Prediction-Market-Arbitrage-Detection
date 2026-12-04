// The "Ask the Seeker" box submits its question here, and the web app passes it to the API: the
// browser never talks to the API or to Langflow itself.

import { postDeskQuestion } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(request: Request) {
  let body: unknown;
  try {
    body = await request.json();
  } catch {
    return Response.json({ detail: "The question was not valid JSON." }, { status: 400, headers: { "cache-control": "no-store" } });
  }
  try {
    const upstream = await postDeskQuestion(body);
    return new Response(upstream.body, {
      status: upstream.status,
      headers: { "content-type": upstream.headers.get("content-type") ?? "application/json", "cache-control": "no-store" },
    });
  } catch {
    return Response.json({ detail: "The API could not be reached." }, { status: 502, headers: { "cache-control": "no-store" } });
  }
}
