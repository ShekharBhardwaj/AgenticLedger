import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { authStatus, AuthStatus, connectionStatus, health, shareInfo, shareQr, signOut, staleLinkKey, whoami, WhoAmI } from "./api";
import { ListChecks, Route as RouteIcon, Search, TrendingDown } from "lucide-react";
import { savingsUrl } from "./navigation";
import Guide from "./views/Guide";

import GatewayPanel from "./views/GatewayPanel";
import EvaluationsView from "./views/EvaluationsView";
import ReportsView from "./views/ReportsView";
import RunsView from "./views/RunsView";
import SessionsView from "./views/SessionsView";
import SettingsView from "./views/SettingsView";
import { Icon } from "./LedgerVisuals";
import { StopBanner } from "./StopControls";
import CommandPalette from "./CommandPalette";

const Operations = lazy(() => import("./views/Operations"));

type Tab = "overview" | "security" | "runs" | "sessions" | "evaluations" | "reports" | "settings" | "guide" | "gateway";

/** The approved geometric mark, shared with agentic-ledger.dev. */
function Logo() {
  return <img src="/app/assets/raccoon.svg" width="34" height="34" alt="" />;
}

/** Plain-words answer to "what is this key?" for the ⚿ panel. */
function describeKey(w: WhoAmI): { text: string; tone: "ok" | "warn" } {
  if (!w.auth) {
    // No configured key: open on the ledger's own machine, guarded from
    // everywhere else by the auto-generated pairing key. Say which side
    // of that line THIS browser is on — the panel confused people when
    // it answered generically.
    if (w.source === "pairing-key") {
      return {
        text: "Paired device: this browser holds the pairing key, so it can "
              + "see everything. To un-pair every device at once, run "
              + "`agenticledger share --rotate` on the ledger's machine.",
        tone: "ok",
      };
    }
    return {
      text: "You are on the ledger's own machine, so no key is needed "
            + "here. The dashboard works with or without one. Keys only "
            + "matter when opening this dashboard from another device: "
            + "run `agenticledger share` in a terminal for the pairing "
            + "link.",
      tone: "ok",
    };
  }
  if (w.team) {
    return {
      text: `This is team “${w.team}”’s card. It lets agents through the relay, but it can’t open the dashboard. Paste a viewer or admin key here instead.`,
      tone: "warn",
    };
  }
  if (!w.dashboard) return { text: `This key’s role (${w.role}) can’t open the dashboard.`, tone: "warn" };
  if (w.source === "sso") {
    const scope = w.projects && w.projects.length ? ` · projects: ${w.projects.join(", ")}` : "";
    return { text: `Signed in as ${w.name ?? "someone"} · ${w.role}${scope}`, tone: "ok" };
  }
  if (w.source === "master") return { text: "Master key · full admin access", tone: "ok" };
  return { text: `${w.name ?? "unnamed key"} · ${w.role}`, tone: "ok" };
}

/** ⚿ — dashboard access key. A small panel (not a browser popup): paste a
 *  key, the server says what it is, then save. */
function KeyPanel() {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const [status, setStatus] = useState<{ text: string; tone: "ok" | "warn" } | null>(null);
  const stored = localStorage.getItem("agenticledger.key");
  // Sign in with the company identity provider, when the server offers it,
  // and sign out when this browser holds a sign-in.
  const [sso, setSso] = useState<AuthStatus | null>(null);
  const [signedIn, setSignedIn] = useState(false);
  useEffect(() => { authStatus().then(setSso).catch(() => {}); }, []);

  // A fresh browser on a keyed server would otherwise just see empty views —
  // open the panel unprompted when the server wants a key we don't have
  // (or the one we have has gone stale).
  useEffect(() => {
    if (staleLinkKey) { setOpen(true); return; }
    whoami(stored).catch(() => setOpen(true));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (open) setValue(stored ?? "");
  }, [open, stored]);

  useEffect(() => {
    if (!open) return;
    setStatus(null);
    if (staleLinkKey) {
      // The old link format is not honored; say so instead of silently
      // showing empty views to someone who scanned last month's QR.
      setStatus({
        text: "This link put the key in the address, which is no longer "
              + "accepted (addresses end up in logs). Run `agenticledger share` "
              + "on the ledger's machine for a fresh pairing link, or paste the key here.",
        tone: "warn",
      });
      return;
    }
    // Identify whatever is in effect right now (stored key, or open server).
    whoami(stored)
      .then((w) => { setStatus(describeKey(w)); setSignedIn(w.source === "sso"); })
      .catch((e) => setStatus(stored
        ? { text: `Saved key: ${e.message}`, tone: "warn" }
        : { text: sso?.enabled
            ? `This server needs a sign-in or a key. Sign in with ${sso.provider}, or paste a key.`
            : sso?.accounts?.length ? "This server needs a sign-in or a key. Sign in above, or paste a key."
            : "This server needs a key. Paste one to unlock the dashboard.", tone: "warn" }));
  }, [open, stored, sso]);

  const save = () => {
    const key = value.trim();
    if (!key) {
      localStorage.removeItem("agenticledger.key");
      location.reload();
      return;
    }
    whoami(key)
      .then((w) => {
        const d = describeKey(w);
        setStatus(d);
        // auth describes server configuration. A remote browser (including
        // a Docker bridge) still needs its validated pairing key on every request.
        if (!w.dashboard || d.tone === "warn" || (!w.auth && w.source !== "pairing-key")) return;
        localStorage.setItem("agenticledger.key", key);
        setTimeout(() => location.reload(), 900);
      })
      .catch((e) => setStatus({ text: e.message, tone: "warn" }));
  };

  // "Pair a device": the server draws a QR of the pairing link. Tunnel
  // link when `agenticledger share` is running, wifi link otherwise.
  const [pair, setPair] = useState<{ svg: string; url: string; kind: string } | null>(null);
  const [pairErr, setPairErr] = useState<string | null>(null);
  const [pairLocal, setPairLocal] = useState(false);
  useEffect(() => { if (!open) { setPair(null); setPairErr(null); } }, [open]);
  const loadPair = () => {
    setPairErr(null);
    shareInfo()
      .then(async (info) => {
        const kind = info.tunnel_url ? "tunnel" : "wifi";
        const url = info.tunnel_url ?? info.wifi_url;
        if (!url) {
          setPairLocal(Boolean(info.local_only));
          setPairErr(info.local_only
            ? "The ledger is listening on this machine only, so a link would not open on another device."
            : "No network address found. Is this machine online?");
          return;
        }
        setPair({ svg: await shareQr(kind as "wifi" | "tunnel"), url, kind });
      })
      // Say what went wrong. A request that never got an answer is the
      // ledger being down, not a missing permission.
      .catch((e: unknown) => setPairErr(e instanceof TypeError
        ? "The ledger did not answer. It may have stopped; check that it is running, then reload this page."
        : `Pairing failed: ${e instanceof Error ? e.message : String(e)}`));
  };

  return (
    <div className="key-wrap">
      <button
        className={`key-btn ${stored ? "set" : ""}`}
        aria-label="Dashboard access key"
        title={stored ? "Dashboard access key: one is saved. Click to inspect, change, or clear"
          : "Dashboard access key: only needed when opening this dashboard from another device, or on a keyed server"}
        onClick={() => setOpen(!open)}
      >
        <Icon name="key" />
      </button>
      {open && (
        <div className="key-pop">
          <div className="key-pop-title">Dashboard access</div>
          {sso?.enabled && !signedIn && (
            <a className="link-btn sso-btn" href={sso.login ?? "/auth/login"}
               title="Sign in through your company identity provider; your groups decide your role">
              Sign in with {sso.provider}
            </a>
          )}
          {!signedIn && sso?.accounts?.map(way => (
            <a key={way.id} className="link-btn sso-btn" href={way.login}
               title="For people who joined with this account. The first time, open your invite link instead">
              Sign in with {way.name}
            </a>
          ))}
          {signedIn && (
            <button className="link-btn sso-btn"
                    onClick={() => { signOut().finally(() => location.reload()); }}>
              Sign out
            </button>
          )}
          <input
            type="password"
            placeholder="paste key…"
            value={value}
            autoFocus
            onChange={(e) => { setValue(e.target.value); setStatus(null); }}
            onKeyDown={(e) => { if (e.key === "Enter") save(); }}
          />
          {status && <div className={`key-status ${status.tone}`}>{status.text}</div>}
          <div className="key-actions">
            <button className="link-btn" onClick={save}>Save</button>
            {stored && (
              <button
                className="link-btn"
                onClick={() => { localStorage.removeItem("agenticledger.key"); location.reload(); }}
              >
                Clear
              </button>
            )}
            <button className="link-btn" onClick={() => setOpen(false)}>Close</button>
            <span className="spacer" />
            <button className="link-btn" onClick={loadPair}>Pair a device</button>
          </div>
          {pairErr && (
            <div className="key-status warn">
              {pairErr}
              {pairLocal && (
                <div style={{ marginTop: 8 }}>
                  To open it to your network, change <b>listening on</b> in{" "}
                  <a href="#/settings/config" style={{ color: "inherit", textDecoration: "underline" }}
                     onClick={() => setOpen(false)}>Settings</a> and restart from there.
                  Other devices then need the access key, which the pairing link carries.
                </div>
              )}
            </div>
          )}
          {pair && (
            <div className="pair-box">
              <div className="pair-qr" dangerouslySetInnerHTML={{ __html: pair.svg }} />
              <div className="pair-note">
                {pair.kind === "tunnel"
                  ? "Scan with your phone's camera. It works from anywhere, over https."
                  : "Scan with your phone's camera. Same wifi only. For anywhere-access over https, run `agenticledger share` in a terminal first, then press Pair again."}
                {" "}The code carries the access key: show it only to your own devices.
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/** About menu: version, links, and the local-first sentence — everything
 *  the old permanent footer said, available on demand instead of spending
 *  80px of every phone screen (premium-dashboard spec, section 5). */
function AboutMenu({ version }: { version: string | null }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="key-wrap">
      <button className="key-btn" title="About AgenticLedger" aria-label="About AgenticLedger"
              aria-haspopup="menu" aria-expanded={open}
              onClick={() => setOpen(!open)}>
        <Icon name="info" />
      </button>
      {open && (
        <div className="key-pop about-pop" role="menu">
          <div className="key-pop-title">AgenticLedger.</div>
          {version && (
            <div className="about-version mono">
              v{version.split("+")[0]}
              {version.includes(".dev") && <span className="version-dev">dev</span>}
            </div>
          )}
          <div className="about-line">
            Inspect agent activity and compare model results.
          </div>
          <a href="#/guide" role="menuitem" onClick={() => setOpen(false)}>Dashboard guide</a>
          <a href="https://agentic-ledger.dev" target="_blank" rel="noreferrer" role="menuitem">agentic-ledger.dev</a>
          <a href="https://github.com/ShekharBhardwaj/AgenticLedger#readme" target="_blank" rel="noreferrer" role="menuitem">Documentation</a>
          <a href="https://github.com/ShekharBhardwaj/AgenticLedger" target="_blank" rel="noreferrer" role="menuitem">GitHub</a>
          <a href="https://github.com/ShekharBhardwaj/AgenticLedger/issues" target="_blank" rel="noreferrer" role="menuitem">Report an issue</a>
          <div className="key-actions">
            <button className="link-btn" onClick={() => setOpen(false)}>Close</button>
          </div>
        </div>
      )}
    </div>
  );
}

/** Hash routing (premium spec, section 5): the URL preserves the
 *  investigation. Hash routes need no server rewrites, opaque ids stay
 *  encoded, and ordinary copied links never carry credentials. */
type Route = { tab: Tab; runId?: string; sessionId?: string; callId?: string };

function parseRoute(): Route {
  const h = window.location.hash.replace(/^#\/?/, "");
  const [head, id, kind, sub] = h.split("/").map((part) => part.split("?")[0]);
  if (head === "traces" || head === "sessions") {
    // #/traces/<id>/calls/<action_id> reopens one call, expanded (#122).
    // #/sessions/... is the old spelling; links to it keep working.
    return { tab: "sessions", sessionId: id ? decodeURIComponent(id) : undefined,
             callId: kind === "calls" && sub ? decodeURIComponent(sub) : undefined };
  }
  if (head === "evaluations") return { tab: "evaluations" };
  if (head === "overview" || head === "security") return { tab: head };
  if (head === "gateway" || (head === "settings" && id === "gateway")) return { tab: "gateway" };
  if (head === "guide") return { tab: "guide" };
  if (head === "reports") return { tab: "reports" };
  if (head === "settings") return { tab: "settings" };
  if (head === "runs") return { tab: "runs", runId: id ? decodeURIComponent(id) : undefined };
  return { tab: "runs" };
}

function routeHash(r: Route): string {
  if (r.tab === "runs") return r.runId ? `#/runs/${encodeURIComponent(r.runId)}` : "#/runs";
  if (r.tab === "sessions") {
    if (!r.sessionId) return "#/traces";
    const base = `#/traces/${encodeURIComponent(r.sessionId)}`;
    return r.callId ? `${base}/calls/${encodeURIComponent(r.callId)}` : base;
  }
  return `#/${r.tab}`;
}

export default function App() {
  const initial = parseRoute();
  const [tab, setTabState] = useState<Tab>(initial.tab);
  const [route, setRoute] = useState(window.location.hash);
  const [focusSession, setFocusSession] = useState<string | null>(initial.sessionId ?? null);
  const [focusCall, setFocusCall] = useState<string | null>(initial.callId ?? null);
  const [live, setLive] = useState(false);
  const [version, setVersion] = useState<string | null>(null);
  const savings = tab === "evaluations" && new URLSearchParams(route.split("?")[1]).get("view") === "savings";
  const [demo, setDemo] = useState<string>();
  const [instance, setInstance] = useState<string | null>(null);
  useEffect(() => connectionStatus(setLive), []);
  useEffect(() => {
    health().then((h) => {
      setVersion(h.version);
      setDemo(h.demo_dataset);
      setInstance(h.instance ?? null);
      // The tab wears the name too — two dashboards side by side must
      // be tellable apart from the tab bar alone.
      if (h.instance) document.title = `AgenticLedger · ${h.instance}`;
    }).catch(() => {});
  }, []);

  const [focusRun, setFocusRun] = useState<string | null>(initial.runId ?? null);

  const lastRun = useRef<string | null>(initial.runId ?? null);
  const lastSession = useRef<string | null>(initial.sessionId ?? null);
  const navigate = (r: Route, push = true) => {
    const hash = routeHash(r);
    if (window.location.hash !== hash) {
      if (push) window.history.pushState(null, "", hash);
      else window.history.replaceState(null, "", hash);
    }
    setTabState(r.tab);
    setRoute(window.location.hash);
    setFocusRun(r.tab === "runs" ? r.runId ?? null : null);
    setFocusSession(r.tab === "sessions" ? r.sessionId ?? null : null);
    setFocusCall(r.tab === "sessions" ? r.callId ?? null : null);
  };
  // Switching tabs restores the tab's last selection instead of dropping
  // it (returning from Settings must not lose the run you were reading).
  const setTab = (t: Tab) => navigate({
    tab: t,
    runId: t === "runs" ? lastRun.current ?? undefined : undefined,
    sessionId: t === "sessions" ? lastSession.current ?? undefined : undefined,
  });
  const openSession = (sessionId: string) => navigate({ tab: "sessions", sessionId });
  const openRun = (runId: string) => {
    lastRun.current = runId || null;
    navigate({ tab: "runs", runId: runId || undefined });
  };

  // Back/Forward restore the route; selection state follows the URL.
  useEffect(() => {
    const onPop = () => {
      const r = parseRoute();
      setTabState(r.tab);
      setRoute(window.location.hash);
      setFocusRun(r.tab === "runs" ? r.runId ?? null : null);
      setFocusSession(r.tab === "sessions" ? r.sessionId ?? null : null);
      setFocusCall(r.tab === "sessions" ? r.callId ?? null : null);
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  // Views report their selection so links, reload, and Back stay truthful.
  const onRunSelected = (id: string | null) => {
    lastRun.current = id;
    navigate({ tab: "runs", runId: id ?? undefined });
  };
  const onSessionSelected = (id: string | null) => {
    lastSession.current = id;
    navigate({ tab: "sessions", sessionId: id ?? undefined });
  };
  // An expanded call rides in the address, without a history entry per
  // click, so the link in the bar reopens exactly what is on screen.
  const onCallFocused = (sessionId: string, callId: string | null) => {
    navigate({ tab: "sessions", sessionId, callId: callId ?? undefined }, false);
  };

  // One bar over everything: Cmd+K or Ctrl+K from anywhere.
  const [paletteOpen, setPaletteOpen] = useState(false);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  return (
    <>
      <a href="#main-content" className="skip-link" onClick={event => {
        event.preventDefault();
        document.getElementById("main-content")?.focus();
      }}>Skip to content</a>
      <header className="topbar">
        <button className="brand" title="Home: Runs"
                onClick={() => openRun("")}>
          <Logo />
          <h1>
            Agentic<span>Ledger.</span>
          </h1>
        </button>
        {instance && (
          <span className="instance-chip"
                title={`This is the "${instance}" instance: a separate ledger with its own database, not your everyday one.`}>
            {instance}
          </span>
        )}
        <nav className="tabs" aria-label="Views">
          <button className={tab === "overview" ? "tab active" : "tab"} aria-current={tab === "overview" ? "page" : undefined} onClick={() => setTab("overview")}>Overview</button>
          <button className={`tab ${tab === "runs" ? "active" : ""}`} aria-current={tab === "runs" ? "page" : undefined} onClick={() => setTab("runs")}>
            <Icon name="activity" />Runs
          </button>
          <button className={`tab ${tab === "sessions" ? "active" : ""}`} aria-current={tab === "sessions" ? "page" : undefined} onClick={() => setTab("sessions")}>
            <Icon name="sessions" />Traces
          </button>
          <button className={`tab ${tab === "evaluations" && !savings ? "active" : ""}`} aria-current={tab === "evaluations" && !savings ? "page" : undefined} onClick={() => setTab("evaluations")}>
            <ListChecks size={16} aria-hidden />Evaluations
          </button>
          <button className={`tab ${savings ? "active" : ""}`} aria-current={savings ? "page" : undefined}
                  onClick={() => { location.hash = savingsUrl; }}>
            <TrendingDown size={16} aria-hidden />Savings
          </button>
          <button className={`tab ${tab === "reports" ? "active" : ""}`} aria-current={tab === "reports" ? "page" : undefined} onClick={() => setTab("reports")}>
            <Icon name="reports" />Reports
          </button>
          <button className={`tab ${tab === "gateway" ? "active" : ""}`} aria-current={tab === "gateway" ? "page" : undefined}
                  onClick={() => setTab("gateway")}>
            <RouteIcon size={16} aria-hidden />Gateway
          </button>
          <button className={tab === "security" ? "tab active" : "tab"} aria-current={tab === "security" ? "page" : undefined} onClick={() => setTab("security")}>Security</button>
        </nav>
        <span className="spacer" />
        <button className="palette-open" onClick={() => setPaletteOpen(true)}
                title="Search pages, settings, runs, traces, agents and calls"
                aria-label="Search the ledger">
          <Search size={15} aria-hidden />
          <span className="palette-open-text">Search</span>
          <kbd>{navigator.platform.includes("Mac") ? "⌘K" : "Ctrl K"}</kbd>
        </button>
        <AboutMenu version={version} />
        <button
          className={`key-btn settings-button ${tab === "settings" ? "set" : ""}`}
          title="Settings and administration" aria-label="Settings" aria-current={tab === "settings" ? "page" : undefined}
          onClick={() => setTab("settings")}
        >
          <Icon name="settings" /><span>Settings</span>
        </button>
        <KeyPanel />
        <span className="connection-label">{live ? "Live updates" : "Reconnecting"}</span>
        <span
          className={`live-dot ${live ? "" : "down"}`}
          role="status"
          title={live ? "Live updates connected" : "Reconnecting"}
        ><span className="sr-only">{live ? "Live updates connected" : "Reconnecting"}</span></span>
      </header>
      <StopBanner />
      <main id="main-content" tabIndex={-1}>
      {tab === "overview" || tab === "security" ? (
        <Suspense fallback={<p>Loading gateway…</p>}><Operations key={tab} security={tab === "security"} /></Suspense>
      ) : tab === "runs" ? (
        <RunsView demo={demo} onOpenSession={openSession} focusRun={focusRun}
                  onSelectedChange={onRunSelected} />
      ) : tab === "evaluations" ? (
        <EvaluationsView key={route} route={route} />
      ) : tab === "reports" ? (
        <ReportsView />
      ) : tab === "settings" ? (
        <SettingsView route={route} />
      ) : tab === "gateway" ? (
        <GatewayPanel />
      ) : tab === "guide" ? (
        <Guide demo={demo} />
      ) : (
        <SessionsView focusSession={focusSession} focusCall={focusCall} onOpenRun={openRun}
                      onSelectedChange={onSessionSelected} onCallFocused={onCallFocused} />
      )}
      </main>
      {paletteOpen && <CommandPalette onClose={() => setPaletteOpen(false)}
                      onGoTab={(t) => { if (t.startsWith("#")) location.hash = t; else setTab(t as Tab); }}
                      onOpenRun={openRun}
                      onOpenTrace={openSession}
                      onOpenCall={(sid, aid) => navigate({ tab: "sessions", sessionId: sid, callId: aid })} />}
    </>
  );
}
