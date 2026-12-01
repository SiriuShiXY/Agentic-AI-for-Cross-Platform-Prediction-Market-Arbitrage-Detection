// Liveness probe for the container healthcheck. Deliberately does not touch the API.
export const dynamic = "force-dynamic";

export function GET() {
  return new Response("ok", { headers: { "content-type": "text/plain" } });
}
