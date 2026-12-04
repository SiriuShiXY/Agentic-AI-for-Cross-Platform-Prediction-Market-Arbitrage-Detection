"use client";

// The "Ask the Seeker" box on the Watchlist. One sentence with one blank:
//
//   Give me some pairs of the contracts that are <relation> [a few more words] and add them to my watchlist for approval
//
// The sentence goes to the agent that runs in Langflow; the agent calls the Seeker Pairs tool to
// find the relations and to put the ones that can be tracked on the watchlist as candidates, and
// writes the answer. Which contracts the pairs are found among - a recorded data folder and its
// window, or what the venues list today - is the Seeker's run the desk works on, named under the
// form. A question is submitted and then asked about until it has ended, so nothing here waits on
// one long request and a run has no time limit. Asking approves nothing: what was added appears
// under "Candidates awaiting review" and waits for a person.

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import type { Desk, DeskJob } from "@/lib/types";

interface Turn {
  id: string;
  prompt: string;
  jobId: string | null;
  status: DeskJob["status"] | "sending";
  text: string | null;
  error: string | null;
  steps: DeskJob["steps"];
  tokens: number | null;
  model: string | null;
  startedAt: number;
  seconds: number | null;
}

const STORE = "seeker-desk";
const KEPT = 8; // turns remembered in this tab
const WAITING: Array<Turn["status"]> = ["sending", "queued", "in_progress"];

function detailOf(body: unknown, fallback: string): string {
  if (body && typeof body === "object" && "detail" in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail) && detail.length > 0 && typeof detail[0] === "object" && detail[0] && "msg" in detail[0]) {
      return String((detail[0] as { msg: unknown }).msg);
    }
  }
  return fallback;
}

/** The agent writes plain text with two marks, **bold** and `code`; show those and nothing else. */
function formatted(text: string): React.ReactNode[] {
  return text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/g).map((part, index) => {
    if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) return <strong key={index}>{part.slice(2, -2)}</strong>;
    if (part.length > 2 && part.startsWith("`") && part.endsWith("`")) return <code key={index}>{part.slice(1, -1)}</code>;
    return part;
  });
}

export function SeekerDesk({ desk }: { desk: Desk }) {
  const [relation, setRelation] = useState(desk.relations[0]?.value ?? "equivalent");
  const [extra, setExtra] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [now, setNow] = useState(() => Date.now());
  const session = useRef<string | null>(null);
  const loaded = useRef(false);
  const router = useRouter();

  // What this tab asked before a reload, so that an answer still on its way is not lost.
  useEffect(() => {
    try {
      const saved = JSON.parse(window.sessionStorage.getItem(STORE) ?? "null") as { session: string | null; turns: Turn[] } | null;
      if (saved) {
        session.current = saved.session;
        setTurns(saved.turns.filter((turn) => turn.status !== "sending"));
      }
    } catch {
      // Nothing usable was stored.
    }
    loaded.current = true;
  }, []);

  useEffect(() => {
    if (!loaded.current) return;
    try {
      window.sessionStorage.setItem(STORE, JSON.stringify({ session: session.current, turns: turns.slice(-KEPT) }));
    } catch {
      // Storage is full or switched off: the page works without it.
    }
  }, [turns]);

  const pending = turns.find((turn) => WAITING.includes(turn.status));
  const pendingJob = pending?.jobId ?? null;

  // Ask about the running job until it has ended.
  useEffect(() => {
    if (!pendingJob) return;
    let stopped = false;
    const ask = async () => {
      let job: DeskJob | null = null;
      let failure: string | null = null;
      try {
        const response = await fetch(`/desk/jobs/${encodeURIComponent(pendingJob)}`, { cache: "no-store" });
        const body: unknown = await response.json().catch(() => null);
        if (response.ok) job = body as DeskJob;
        else if (response.status !== 502 && response.status !== 503) failure = detailOf(body, `The job could not be read (HTTP ${response.status}).`);
      } catch {
        // The web app or the API was out of reach for a moment: ask again on the next tick.
      }
      if (stopped || (!job && !failure)) return;
      // The agent may have added candidates: show the list as it is now.
      if (job && job.status === "completed") router.refresh();
      setTurns((all) =>
        all.map((turn) => {
          if (turn.jobId !== pendingJob) return turn;
          if (failure) return { ...turn, status: "failed", error: failure, seconds: (Date.now() - turn.startedAt) / 1000 };
          const ended = job !== null && job.status !== "queued" && job.status !== "in_progress";
          return { ...turn, status: job!.status, text: job!.text, error: job!.error, steps: job!.steps, tokens: job!.tokens, model: job!.model, seconds: ended ? (Date.now() - turn.startedAt) / 1000 : null };
        }),
      );
    };
    void ask();
    const timer = setInterval(() => void ask(), 1500);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [pendingJob, router]);

  // A running clock beside the question that is being answered.
  useEffect(() => {
    if (!pending) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [pending]);

  const words = desk.relations.find((choice) => choice.value === relation)?.words ?? relation;
  const [before, after = ""] = desk.template.split("{what}");
  const sentence = desk.template.replace("{what}", `${words}${extra.trim() ? ` ${extra.trim()}` : ""}`);

  async function send(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || !desk.ready) return;
    const id = `${Date.now()}`;
    const startedAt = Date.now();
    setTurns((all) => [...all, { id, prompt: sentence, jobId: null, status: "sending", text: null, error: null, steps: [], tokens: null, model: null, startedAt, seconds: null }]);
    let update: Partial<Turn>;
    try {
      const response = await fetch("/desk/ask", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ relation, extra: extra.trim(), session_id: session.current }),
      });
      const body: unknown = await response.json().catch(() => null);
      if (response.ok && body && typeof body === "object" && "job_id" in body) {
        const accepted = body as { job_id: string; session_id: string; prompt: string };
        session.current = accepted.session_id;
        update = { jobId: accepted.job_id, prompt: accepted.prompt, status: "queued" };
      } else {
        update = { status: "failed", error: detailOf(body, `The question was not accepted (HTTP ${response.status}).`), seconds: (Date.now() - startedAt) / 1000 };
      }
    } catch {
      update = { status: "failed", error: "The web app could not be reached.", seconds: (Date.now() - startedAt) / 1000 };
    }
    setTurns((all) => all.map((turn) => (turn.id === id ? { ...turn, ...update } : turn)));
  }

  return (
    <section className="card desk">
      <div className="card__head">
        <h2>Ask the Seeker</h2>
        <span className="desk__scope">Fed topic only</span>
        <span className="muted">one fixed request to the agent in Langflow · it answers from the Seeker&apos;s run over the Fed and interest-rate contracts, lists the pairs it read from both rule texts and adds the ones that can be tracked as candidates · approving stays with you</span>
      </div>

      {!desk.ready && desk.problem && (
        <div className="notice notice--warn">
          <strong>Not ready</strong>
          <span>{desk.problem}</span>
        </div>
      )}

      <form className="desk__form" onSubmit={send}>
        <span className="desk__fixed">{before.trim()}</span>
        <select className="desk__select" value={relation} onChange={(event) => setRelation(event.target.value)} aria-label="Relation">
          {desk.relations.map((choice) => (
            <option key={choice.value} value={choice.value}>
              {choice.words}
            </option>
          ))}
        </select>
        <input
          className="desk__extra"
          type="text"
          value={extra}
          onChange={(event) => setExtra(event.target.value)}
          maxLength={120}
          placeholder="optional: across the two venues, strict, about June, top 3"
          aria-label="More words"
        />
        {after.trim() && <span className="desk__fixed">{after.trim()}</span>}
        <button className="button" type="submit" disabled={Boolean(pending) || !desk.ready}>
          {pending ? "Working" : "Send"}
        </button>
      </form>
      <p className="desk__hint muted">
        <span className="mono">{sentence}</span>
        <span> · {desk.relations.find((choice) => choice.value === relation)?.meaning}</span>
      </p>
      {desk.source && (
        <p className="desk__hint muted">
          <span>Pairs are found among: {desk.source}</span>
          {desk.run_at && <span> · Seeker run of {desk.run_at.slice(0, 16).replace("T", " ")} UTC</span>}
        </p>
      )}

      {turns.length > 0 && (
        <div className="desk__log">
          {turns
            .slice()
            .reverse()
            .map((turn) => {
              const waiting = WAITING.includes(turn.status);
              const seconds = waiting ? Math.max(0, (now - turn.startedAt) / 1000) : turn.seconds;
              return (
                <article key={turn.id} className="desk__turn">
                  <p className="desk__prompt">
                    <span className="desk__mark">›</span>
                    {turn.prompt}
                  </p>
                  <p className={`desk__status${waiting ? " desk__status--busy" : turn.status === "completed" ? "" : " desk__status--bad"}`}>
                    <span>{waiting ? "the agent is working" : turn.status.replace("_", " ")}</span>
                    {seconds !== null && <span className="mono">{seconds.toFixed(waiting ? 0 : 1)} s</span>}
                    {turn.steps?.length > 0 && <span>tools: {turn.steps.map((step) => step.tool).join(" → ")}</span>}
                    {turn.tokens != null && (
                      <span className="mono">
                        {turn.tokens.toLocaleString("en-US")} tokens{turn.model ? ` · ${turn.model}` : ""}
                      </span>
                    )}
                  </p>
                  {turn.error && <p className="desk__error">{turn.error}</p>}
                  {turn.text && <div className="desk__answer">{formatted(turn.text)}</div>}
                </article>
              );
            })}
          <button className="button desk__clear" type="button" onClick={() => setTurns((all) => all.filter((turn) => WAITING.includes(turn.status)))}>
            Clear
          </button>
        </div>
      )}
    </section>
  );
}
