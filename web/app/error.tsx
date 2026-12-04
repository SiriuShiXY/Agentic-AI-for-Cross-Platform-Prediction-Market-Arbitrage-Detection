"use client";

// Shown when a page cannot read the API (for example the api container is not running).

export default function PageError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <section className="card empty" style={{ marginTop: 24 }}>
      <h2>Cannot read the API</h2>
      <p>
        The page failed while fetching data from the API on the server. Check that the <code>api</code> and <code>postgres</code> services are
        running (<code>docker compose ps</code>), then retry.
      </p>
      {error.digest && <p className="mono">digest: {error.digest}</p>}
      <p>
        <button type="button" className="button" onClick={() => reset()}>
          Retry
        </button>
      </p>
    </section>
  );
}
