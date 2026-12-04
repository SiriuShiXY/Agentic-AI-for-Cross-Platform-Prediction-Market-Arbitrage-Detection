import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";

import { Clock } from "@/components/clock";
import { DailyUpdate } from "@/components/daily-update";
import { Nav } from "@/components/nav";

import "./globals.css";

export const metadata: Metadata = {
  title: { default: "Cross-Venue Arbitrage Scanner · Kalshi × Polymarket", template: "%s · Kalshi × Polymarket" },
  description: "Cross-venue arbitrage scanner: both venues' order books as they move, and the pairs a person has approved with their latest quotes.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <header className="topbar">
          <div className="container topbar__inner">
            <Link href="/live" className="brand">
              <span className="brand__mark" aria-hidden="true">
                K×P
              </span>
              <span>
                <span className="brand__name">Cross-Venue Arbitrage Scanner</span>
                <span className="brand__sub">Kalshi × Polymarket</span>
              </span>
            </Link>
            <Nav />
            <div className="topbar__right">
              <Clock />
              <span className="topbar__scope">Read-only · paper</span>
            </div>
          </div>
        </header>
        <DailyUpdate />
        <main className="container">{children}</main>
        <footer className="container footer">
          Public market data only. Nothing here places an order or connects to a trading account. Results are paper calculations on stored
          order-book snapshots; the Live page shows the venues&apos; books as they are and stores nothing. IEOR E4011 Team 4.
        </footer>
      </body>
    </html>
  );
}
