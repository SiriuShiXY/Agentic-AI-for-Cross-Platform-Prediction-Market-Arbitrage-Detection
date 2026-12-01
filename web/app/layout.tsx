import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";

import "./globals.css";

export const metadata: Metadata = {
  title: { default: "Scanner · Kalshi × Polymarket", template: "%s · Kalshi × Polymarket" },
  description: "Cross-venue arbitrage scanner: stored scan runs, evaluations and their calculation details (read-only).",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <header className="topbar">
          <div className="container topbar__inner">
            <Link href="/" className="brand">
              <span className="brand__mark" aria-hidden="true">
                K×P
              </span>
              <span>
                <span className="brand__name">Cross-Venue Arbitrage Scanner</span>
                <span className="brand__sub">Kalshi × Polymarket</span>
              </span>
            </Link>
            <span className="topbar__scope">Milestone 1 · read-only data · paper simulation</span>
          </div>
        </header>
        <main className="container">{children}</main>
        <footer className="container footer">
          These pages only display results already stored in the database. They run no calculation and connect to no trading interface. IEOR E4011
          Team 4.
        </footer>
      </body>
    </html>
  );
}
