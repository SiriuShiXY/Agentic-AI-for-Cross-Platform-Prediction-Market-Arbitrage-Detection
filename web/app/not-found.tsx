import Link from "next/link";

export default function NotFound() {
  return (
    <section className="card empty" style={{ marginTop: 24 }}>
      <h2>Not found</h2>
      <p>
        There is no page at this address, or the pair or evaluation it names is not in the database. <code>make demo</code> rebuilds the database
        from scratch, so an older link may no longer lead anywhere.
      </p>
      <p>
        <Link href="/watchlist">← Back to the Watchlist</Link>
      </p>
    </section>
  );
}
