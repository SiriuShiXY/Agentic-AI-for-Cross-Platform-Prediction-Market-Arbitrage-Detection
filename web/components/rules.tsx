// One market's settlement rules with where they came from. Shown on Pair Detail and on the pair
// review page, where a person compares the two texts before approving a pair.

import { Linkified, Meta, OriginBadge } from "@/components/ui";
import { EMPTY, VENUE_LABEL, formatQty, formatTime } from "@/lib/format";
import type { MarketDetail } from "@/lib/types";

export function RulesPanel({ detail }: { detail: MarketDetail }) {
  const market = detail.market;
  const rules = market.rules;
  return (
    <div className="panel">
      <div className="panel__head">
        <h3>{VENUE_LABEL[market.venue]}</h3>
        <OriginBadge origin={rules.data_origin} />
      </div>
      <p className="market-title">{market.title}</p>
      <Meta
        items={[
          { label: "Venue contract ID", value: <code className="wrap">{market.external_id}</code> },
          { label: "Event / series", value: market.event_ref ? <code className="wrap">{market.event_ref}</code> : EMPTY },
          { label: "Status · quote", value: `${market.status} · ${market.quote_currency}, pays ${formatQty(market.payout_per_contract)} per contract` },
          { label: "Trading closes", value: formatTime(market.close_at) },
          { label: "Observed at", value: formatTime(market.observation_at) },
          { label: "Expected payout", value: formatTime(market.expected_payout_at) },
          {
            label: "Outcome mapping",
            value: (
              <span className="mono">
                YES → {market.outcome_tokens.YES} · NO → {market.outcome_tokens.NO}
              </span>
            ),
          },
        ]}
      />
      <h4>Rule text</h4>
      <div className="rules-text">{rules.raw_rules}</div>
      <Meta
        items={[
          { label: "Resolution source", value: rules.resolution_source ? <Linkified text={rules.resolution_source} /> : EMPTY },
          {
            label: "Rule text from",
            value:
              rules.source_links.length > 0 ? (
                <span className="link-list">
                  {rules.source_links.map((link) =>
                    link.startsWith("http") ? (
                      <a key={link} href={link} target="_blank" rel="noreferrer noopener">
                        {link}
                      </a>
                    ) : (
                      <span key={link} className="mono">
                        {link}
                      </span>
                    ),
                  )}
                  {rules.data_origin === "SYNTHETIC" ? <span>(sample file, not a venue page)</span> : null}
                </span>
              ) : (
                EMPTY
              ),
          },
          { label: "Rule version (SHA-256)", value: <code className="wrap">{rules.rule_hash}</code> },
          { label: "Rules captured at", value: formatTime(rules.captured_at) },
        ]}
      />
    </div>
  );
}
