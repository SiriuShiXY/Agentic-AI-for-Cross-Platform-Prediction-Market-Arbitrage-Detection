"use client";

// The page links of the top bar. A client component only because the current page has to be
// read from the address: the link that leads to where the reader is gets aria-current.

import Link from "next/link";
import { usePathname } from "next/navigation";

const NAV: Array<{ href: string; label: string; covers: string[]; live?: boolean }> = [
  { href: "/live", label: "Live", covers: ["/live"], live: true },
  // A pair is reviewed from the Watchlist, and the working behind one of its quotes is opened from it.
  { href: "/watchlist", label: "Watchlist", covers: ["/watchlist", "/pairs", "/runs"] },
];

export function Nav() {
  const pathname = usePathname() ?? "/";
  return (
    <nav className="nav" aria-label="Pages">
      {NAV.map((item) => {
        const current = item.covers.some((prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`));
        return (
          <Link key={item.href} href={item.href} aria-current={current ? "page" : undefined}>
            {item.live && <span className="nav__live" aria-hidden="true" />}
            {item.label}
          </Link>
        );
      })}
    </nav>
  );
}
