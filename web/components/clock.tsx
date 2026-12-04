"use client";

// The time in the top bar. Every time on these pages is UTC, and so is this one.

import { useEffect, useState } from "react";

export function Clock() {
  // Empty until the page is in the browser, so that the server's second never shows through.
  const [now, setNow] = useState<string | null>(null);

  useEffect(() => {
    const tick = () => setNow(new Date().toISOString().slice(11, 19));
    tick();
    const timer = setInterval(tick, 1000);
    return () => clearInterval(timer);
  }, []);

  return (
    <span className="clock" title="Every time on these pages is UTC">
      {now ?? "--:--:--"} <span>UTC</span>
    </span>
  );
}
