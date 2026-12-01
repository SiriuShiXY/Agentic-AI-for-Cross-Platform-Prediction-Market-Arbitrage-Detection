import Link from "next/link";

export default function NotFound() {
  return (
    <section className="card empty" style={{ marginTop: 24 }}>
      <h2>Record not found</h2>
      <p>
        This run or evaluation is not in the database. <code>make demo</code> rebuilds the database from scratch, so a run from an older link may no
        longer exist.
      </p>
      <p>
        <Link href="/">← Back to Scanner</Link>
      </p>
    </section>
  );
}
