import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { BrowserRouter, Link, Route, Routes } from "react-router-dom";
import { ApiRequestError, getCurrentUser, login, logout } from "../services/api";
import type { CurrentUser, LoginInput } from "../services/api";
import { translations, type Language } from "../i18n/translations";
import { draftLabels } from "../i18n/drafts";
import { tokens } from "../theme/tokens";
import { fieldStyle, loginFormStyle } from "../theme/sharedStyles";
import { Button, Card } from "../components";
import { FiscalPeriodsPage, LandedCostsPage } from "../pages/OperationalLists";
import { ProductRoute } from "../pages/ProductPage";
import { DraftRoute } from "../pages/DraftWorkspace";
import { PartyAccessGate, PartiesPage } from "../pages/PartiesPage";
import { CatalogAccessGate, CatalogRoute } from "../pages/CatalogPage";
import { workspaceVisible } from "./workspaceVisibility";

type Session = { state: "checking" } | { state: "guest" } | { state: "unavailable" } | { state: "authenticated"; user: CurrentUser };

function LoginForm({ language, onSuccess, onCheck }: { language: Language; onSuccess: (user: CurrentUser) => void; onCheck: () => void }) {
  const t = translations[language];
  const [username, setUsername] = useState("");
  const [recovery, setRecovery] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const locked = useRef(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (locked.current) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    const input: LoginInput = { username, password: String(values.get("password") ?? "") };
    const code = String(values.get("verification") ?? "").trim();
    if (code) input[recovery ? "recovery_code" : "totp_code"] = code;
    form.reset(); // Do not retain passwords or verification codes in React state.
    locked.current = true;
    setBusy(true);
    setError(null);
    try { onSuccess(await login(input)); }
    catch (e) {
      const key = e instanceof ApiRequestError ? e.code : "";
      const message = key === "mfa_verification_required" ? t.mfaRequired :
        key === "mfa_enrollment_required" ? t.enrollment :
        key === "gm_recovery_local_only" ? t.localRecovery :
        key === "authentication_rate_limited" || (e instanceof ApiRequestError && e.status === 429) ? t.rate :
        key === "session_limit_or_registry_unavailable" ? t.sessionLimit :
        key === "invalid_credentials" ? t.invalid : t.unavailable;
      setError(message);
    } finally { locked.current = false; setBusy(false); }
  }
  return <Card><h1>{t.login}</h1><p>{t.mfaHelp}</p>
    <form onSubmit={submit} style={loginFormStyle}>
      <label>{t.username}<input style={fieldStyle} name="username" autoComplete="username" value={username} onChange={e => setUsername(e.target.value)} required disabled={busy}/></label>
      <label>{t.password}<input style={fieldStyle} name="password" type="password" autoComplete="current-password" required disabled={busy}/></label>
      <label><input type="checkbox" checked={recovery} onChange={e => setRecovery(e.target.checked)} disabled={busy}/> {t.useRecovery}</label>
      <label>{recovery ? t.recovery : t.mfa}<input key={String(recovery)} style={fieldStyle} name="verification" type="password" autoComplete="one-time-code" inputMode={recovery ? "text" : "numeric"} disabled={busy}/></label>
      {error && <p role="alert" style={{ color: tokens.colors.danger }}>{error}</p>}
      <Button type="submit" disabled={busy}>{busy ? t.loading : t.login}</Button>
      <Button type="button" variant="secondary" disabled={busy} onClick={onCheck}>{t.retry}</Button>
    </form></Card>;
}

export function App() {
  const [language, setLanguage] = useState<Language>("fa");
  const [session, setSession] = useState<Session>({ state: "checking" });
  const [check, setCheck] = useState(0);
  const [busy, setBusy] = useState(false);
  const [logoutError, setLogoutError] = useState(false);
  const lock = useRef(false);
  const t = translations[language];
  function recheck() {
    setLogoutError(false);
    setSession({ state: "checking" });
    setCheck(n => n + 1);
  }
  useEffect(() => {
    const controller = new AbortController();
    getCurrentUser(controller.signal).then(user => {
      if (!controller.signal.aborted) setSession({ state: "authenticated", user });
    }).catch(error => {
      if (controller.signal.aborted) return;
      setSession({ state: error instanceof ApiRequestError && [401, 403].includes(error.status) ? "guest" : "unavailable" });
    });
    return () => controller.abort();
  }, [check]);
  async function signOut() {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    setLogoutError(false);
    try { await logout(); setSession({ state: "guest" }); }
    catch { setLogoutError(true); }
    finally { lock.current = false; setBusy(false); }
  }
  return <BrowserRouter><main dir={t.dir} lang={language} style={{ minHeight: "100vh", background: tokens.colors.background, color: tokens.colors.text, fontFamily: "Tahoma, sans-serif", padding: tokens.spacing.lg }}>
    <header style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: tokens.spacing.md }}>
      <h1>{t.title}</h1><Button variant="secondary" onClick={() => setLanguage(language === "fa" ? "en" : "fa")}>{language === "fa" ? "English" : "دری"}</Button>
    </header>
    {session.state === "checking" ? <p role="status">{t.loading}</p> :
      session.state === "unavailable" ? <Card><p role="alert">{t.unavailable}</p><Button onClick={recheck}>{t.retry}</Button></Card> :
      session.state === "guest" ? <LoginForm language={language} onSuccess={user => setSession({ state: "authenticated", user })} onCheck={recheck}/> :
      !workspaceVisible(busy, logoutError) ? <Card>
        {busy ? <p role="status">{t.loading}</p> : <>
          <p role="alert">{t.logoutFailed}</p>
          <Button onClick={signOut}>{t.logout}</Button> <Button variant="secondary" onClick={recheck}>{t.retry}</Button>
        </>}
      </Card> : <PartyAccessGate>{partyAccess => <CatalogAccessGate>{catalogAccess => <>
        <Card>
          <div style={{ display: "flex", gap: tokens.spacing.md, flexWrap: "wrap", alignItems: "center" }}>
            <span>{t.signedIn}: <b dir="auto">{session.user.username}</b></span>
            <Button variant="secondary" onClick={recheck} disabled={busy}>{t.retry}</Button>
            <Button onClick={signOut} disabled={busy}>{t.logout}</Button>
          </div>
          <nav style={{ display: "flex", gap: tokens.spacing.md, flexWrap: "wrap", marginTop: tokens.spacing.md }}>
            <Link to="/">{t.home}</Link><Link to="/periods">{t.periods}</Link><Link to="/landed-costs">{t.landed}</Link>{partyAccess.state === "allowed" && <Link to="/parties">{t.parties}</Link>}
            {catalogAccess.purchases.state === "allowed" && <Link to="/purchases">{draftLabels[language].purchases}</Link>}
            {catalogAccess.sales.state === "allowed" && <Link to="/sales">{draftLabels[language].sales}</Link>}
            {catalogAccess.categories.state === "allowed" && <Link to="/categories">{t.categories}</Link>}
            {catalogAccess.uom.state === "allowed" && <Link to="/uom">{t.uom}</Link>}
            {catalogAccess.products.state === "allowed" && <Link to="/products">{t.products}</Link>}
            {catalogAccess.warehouses.state === "allowed" && <Link to="/warehouses">{t.warehouses}</Link>}<Link to="/about">{t.about}</Link>
          </nav>
        </Card>
        <div style={{ marginTop: tokens.spacing.md }}>
          <Routes>
            <Route path="/" element={<Card><h2>{t.welcome}</h2><p>{t.limited}</p></Card>}/>
            <Route path="/periods" element={<FiscalPeriodsPage language={language}/>}/>
            <Route path="/landed-costs" element={<LandedCostsPage language={language}/>}/>
            <Route path="/parties" element={partyAccess.state === "allowed" ?
              <PartiesPage language={language} onDenied={partyAccess.block}/> :
              <Card><h2>{t.parties}</h2><p role={partyAccess.state === "checking" ? "status" : "alert"}>
                {partyAccess.state === "checking" ? t.loading : partyAccess.state === "denied" ? t.denied : t.unavailable}
              </p><Button variant="secondary" disabled={partyAccess.state === "checking"} onClick={partyAccess.refresh}>{t.retry}</Button></Card>}/>
            <Route path="/categories" element={<CatalogRoute resource="categories" language={language} access={catalogAccess.categories}/>}/>
            <Route path="/uom" element={<CatalogRoute resource="uom" language={language} access={catalogAccess.uom}/>}/>
            <Route path="/products" element={<ProductRoute language={language} access={catalogAccess.products} referencesAllowed={catalogAccess.categories.state === "allowed" && catalogAccess.uom.state === "allowed"}/>}/>
            <Route path="/warehouses" element={<CatalogRoute resource="warehouses" language={language} access={catalogAccess.warehouses}/>}/>
            <Route path="/purchases" element={<DraftRoute key="purchases" domain="purchases" language={language} access={catalogAccess.purchases}/>}/>
            <Route path="/sales" element={<DraftRoute key="sales" domain="sales" language={language} access={catalogAccess.sales}/>}/>
            <Route path="/about" element={<Card><h2>{t.about}</h2><p>{t.subtitle}</p><p>{t.limited}</p></Card>}/>
            <Route path="*" element={<Card><Link to="/">{t.home}</Link></Card>}/>
          </Routes>
        </div>
      </>}</CatalogAccessGate>}</PartyAccessGate>}
  </main></BrowserRouter>;
}
