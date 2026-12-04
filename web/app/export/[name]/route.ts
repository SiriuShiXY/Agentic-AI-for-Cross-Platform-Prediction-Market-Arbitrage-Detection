// CSV exports, passed through from the API so the browser downloads them from this origin.

import { fetchExport } from "@/lib/api";

export const dynamic = "force-dynamic";

// The past arbitrages of a time window, which the pair page links to. The API has more exports.
const EXPORTS = new Set(["history.csv"]);

export async function GET(request: Request, { params }: { params: Promise<{ name: string }> }) {
  const { name } = await params;
  if (!EXPORTS.has(name)) {
    return new Response("Unknown export", { status: 404 });
  }
  const upstream = await fetchExport(name, new URL(request.url).searchParams.toString());
  return new Response(await upstream.text(), {
    status: upstream.status,
    headers: {
      "content-type": upstream.headers.get("content-type") ?? "text/csv",
      "content-disposition": upstream.headers.get("content-disposition") ?? `attachment; filename="${name}"`,
    },
  });
}
