import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { ApiRequestError, createParty, getParties, getParty, setPartyActive, updateParty } from "../services/api";
import type { PartyDetail, PartyInput, PartyPageResult, PartyQuery, PartySummary } from "../services/api";
import { translations, type Language } from "../i18n/translations";
import { Button, Card } from "../components";
import { tokens } from "../theme/tokens";
import { changedPartyInput, cleanPartyInput, editableParty, emptyParty, validPartyInput } from "./partyForm";

type AccessState = "checking" | "allowed" | "denied" | "unavailable";
type PartyAccess = { state: AccessState; block: () => void; refresh: () => void };
const denied = (error: unknown) => error instanceof ApiRequestError && [401, 403].includes(error.status);

// Mounted only inside the authenticated, visible workspace. A one-shot actual
// list request gates navigation; no role inference, permission cache, or polling.
export function PartyAccessGate({ children }: { children: (access: PartyAccess) => ReactNode }) {
  const [state, setState] = useState<AccessState>("checking");
  const [version, setVersion] = useState(0);
  const pending = useRef<AbortController | null>(null);
  const block = useCallback(() => {
    pending.current?.abort();
    setState("denied");
  }, []);
  const refresh = useCallback(() => {
    pending.current?.abort();
    setState("checking");
    setVersion(n => n + 1);
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    pending.current = controller;
    getParties({ page: 1, page_size: 1 }, controller.signal).then(() => {
      if (!controller.signal.aborted) setState("allowed");
    }).catch(error => {
      if (!controller.signal.aborted) setState(denied(error) ? "denied" : "unavailable");
    });
    return () => controller.abort();
  }, [version]);
  return <>{children({ state, block, refresh })}</>;
}

const fieldStyle = { padding: tokens.spacing.sm, border: "1px solid " + tokens.colors.border,
  borderRadius: tokens.radius.sm, width: "100%", boxSizing: "border-box" as const,
  color: tokens.colors.text, background: tokens.colors.surface, font: "inherit" };
const gridStyle = { display: "grid", gap: tokens.spacing.md,
  gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 220px), 1fr))" };
const actionsStyle = { display: "flex", flexWrap: "wrap" as const, gap: tokens.spacing.sm, alignItems: "center" };
const cellStyle = { padding: tokens.spacing.sm, textAlign: "start" as const, borderBottom: "1px solid " + tokens.colors.border };
const defaultQuery: PartyQuery = { page: 1, page_size: 25 };
type ListState = { state: "loading" } | { state: "error" } | { state: "ready"; data: PartyPageResult };
type Panel = { type: "none" } | { type: "loading" } | { type: "detail"; row: PartyDetail } |
  { type: "create"; input: PartyInput } | { type: "edit"; row: PartyDetail; initial: PartyInput; input: PartyInput } |
  { type: "status"; row: PartyDetail; reason: string };
type Notice = "partySaved" | "partyInvalid" | "partyUncertain" | "partyNoChange" | "unavailable";

function roleLabel(row: PartySummary, t: (typeof translations)[Language]) {
  return row.is_customer && row.is_supplier ? t.bothRoles : row.is_customer ? t.customer : t.supplier;
}

export function PartiesPage({ language, onDenied }: { language: Language; onDenied: () => void }) {
  const t = translations[language];
  const [query, setQuery] = useState<PartyQuery>(defaultQuery);
  const [search, setSearch] = useState("");
  const [role, setRole] = useState<"" | NonNullable<PartyQuery["role"]>>("");
  const [active, setActive] = useState<"" | NonNullable<PartyQuery["active"]>>("");
  const [list, setList] = useState<ListState>({ state: "loading" });
  const [version, setVersion] = useState(0);
  const [panel, setPanel] = useState<Panel>({ type: "none" });
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState(false);
  const listRequest = useRef<AbortController | null>(null);
  const detailRequest = useRef<AbortController | null>(null);
  const mutation = useRef<AbortController | null>(null);
  const locked = useRef(false);
  const focusHeading = useRef<HTMLHeadingElement>(null);

  useEffect(() => () => {
    detailRequest.current?.abort();
    mutation.current?.abort();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    listRequest.current = controller;
    getParties(query, controller.signal).then(data => {
      if (!controller.signal.aborted) setList({ state: "ready", data });
    }).catch(error => {
      if (controller.signal.aborted) return;
      setList({ state: "error" });
      setPanel({ type: "none" });
      detailRequest.current?.abort();
      if (denied(error)) onDenied();
    });
    return () => controller.abort();
  }, [query, version, onDenied]);
  useEffect(() => {
    if (panel.type !== "none" && panel.type !== "loading") focusHeading.current?.focus();
  }, [panel.type]);

  function closePanel() {
    detailRequest.current?.abort();
    setPanel({ type: "none" });
  }
  function reload(next: PartyQuery = query) {
    listRequest.current?.abort();
    closePanel();
    setList({ state: "loading" });
    setQuery(next);
    setVersion(n => n + 1);
  }
  function applyFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setNotice(null);
    reload({ page: 1, page_size: query.page_size, q: search.trim(), role: role || undefined, active: active || undefined });
  }
  function resetFilters() {
    setSearch(""); setRole(""); setActive(""); setNotice(null);
    reload(defaultQuery);
  }
  async function openDetail(id: number) {
    if (locked.current) return;
    closePanel();
    setNotice(null);
    const controller = new AbortController();
    detailRequest.current = controller;
    setPanel({ type: "loading" });
    try {
      const row = await getParty(id, controller.signal);
      if (!controller.signal.aborted) setPanel({ type: "detail", row });
    } catch (error) {
      if (controller.signal.aborted) return;
      setPanel({ type: "none" });
      if (denied(error)) onDenied();
      else setNotice("unavailable");
    }
  }
  function startCreate() {
    closePanel(); setNotice(null); setPanel({ type: "create", input: emptyParty() });
  }
  function startEdit(row: PartyDetail) {
    const initial = editableParty(row);
    if (initial) { setNotice(null); setPanel({ type: "edit", row, initial, input: { ...initial } }); }
  }
  function changeInput<K extends keyof PartyInput>(key: K, value: PartyInput[K]) {
    setPanel(current => current.type === "create" || current.type === "edit" ?
      { ...current, input: { ...current.input, [key]: value } } : current);
  }
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (locked.current || !["create", "edit", "status"].includes(panel.type)) return;
    const current = panel;
    if ((current.type === "create" || current.type === "edit") && !validPartyInput(current.input)) {
      setNotice("partyInvalid"); return;
    }
    const changes = current.type === "edit" ? changedPartyInput(current.initial, current.input) : null;
    if (changes && Object.keys(changes).length === 0) { setNotice("partyNoChange"); return; }
    if (current.type === "status" && current.reason.trim().length > 500) { setNotice("partyInvalid"); return; }
    locked.current = true;
    setBusy(true); setNotice(null);
    const controller = new AbortController();
    mutation.current = controller;
    try {
      if (current.type === "create") await createParty(cleanPartyInput(current.input), controller.signal);
      else if (current.type === "edit" && changes) await updateParty(current.row.id, changes, controller.signal);
      else if (current.type === "status") await setPartyActive(current.row.id, !current.row.is_active, current.reason.trim(), controller.signal);
      if (!controller.signal.aborted) {
        setNotice("partySaved");
        reload({ ...query, page: 1 });
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (denied(error)) {
        closePanel(); setList({ state: "loading" }); onDenied();
      } else if (error instanceof ApiRequestError && error.status === 400) {
        setNotice("partyInvalid");
      } else {
        // A network/5xx response can be ambiguous after dispatch: do not retry
        // or leave an armed mutation form. Refresh to reconcile first.
        setNotice("partyUncertain");
        reload({ ...query, page: 1 });
      }
    } finally {
      locked.current = false;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const form = panel.type === "create" || panel.type === "edit" ? panel : null;
  const detail = panel.type === "detail" ? panel.row : null;
  const pageCount = list.state === "ready" ? Math.min(100000, Math.max(1, Math.ceil(list.data.count / list.data.page_size))) : 1;
  return <div style={{ display: "grid", gap: tokens.spacing.md }}>
    <Card>
      <div style={{ ...actionsStyle, justifyContent: "space-between" }}>
        <h2>{t.parties}</h2>
        <Button onClick={startCreate} disabled={busy || list.state !== "ready"}>{t.createParty}</Button>
      </div>
      <form onSubmit={applyFilters} style={{ display: "grid", gap: tokens.spacing.md }}>
        <div style={gridStyle}>
          <label>{t.partySearch}<input style={fieldStyle} value={search} maxLength={200} dir="auto"
            onChange={e => setSearch(e.target.value)} disabled={busy}/></label>
          <label>{t.partyRole}<select style={fieldStyle} value={role} onChange={e => setRole(e.target.value as typeof role)} disabled={busy}>
            <option value="">{t.all}</option><option value="customer">{t.customer}</option>
            <option value="supplier">{t.supplier}</option><option value="both">{t.bothRoles}</option>
          </select></label>
          <label>{t.partyStatus}<select style={fieldStyle} value={active} onChange={e => setActive(e.target.value as typeof active)} disabled={busy}>
            <option value="">{t.all}</option><option value="true">{t.active}</option><option value="false">{t.inactive}</option>
          </select></label>
        </div>
        <div style={actionsStyle}>
          <Button type="submit" disabled={busy}>{t.search}</Button>
          <Button type="button" variant="secondary" onClick={resetFilters} disabled={busy}>{t.resetFilters}</Button>
          <Button type="button" variant="secondary" onClick={() => { setNotice(null); reload(); }} disabled={busy}>{t.refresh}</Button>
        </div>
      </form>
      <p style={{ color: tokens.colors.muted, fontSize: tokens.typography.small }}>{t.partyPermissionHelp}</p>
      {notice && <p role={notice === "partySaved" || notice === "partyNoChange" ? "status" : "alert"}
        style={{ color: notice === "partySaved" ? tokens.colors.success : notice === "partyNoChange" ? tokens.colors.muted : tokens.colors.danger }}>{t[notice]}</p>}
      {list.state === "loading" ? <p role="status">{t.loading}</p> :
        list.state === "error" ? <p role="alert">{t.unavailable}</p> : <>
          <p role="status">{t.totalRecords}: <bdi>{list.data.count}</bdi></p>
          {list.data.results.length === 0 ? <p>{t.partyNoResults}</p> :
            <div style={{ overflowX: "auto" }}>
              <table style={{ width: "100%", borderCollapse: "collapse" }}>
                <thead><tr>{[t.partyName, t.partyNameFa, t.partyRole, t.partyStatus, t.details].map((label, index) =>
                  <th scope="col" style={cellStyle} key={index}>{label}</th>)}</tr></thead>
                <tbody>{list.data.results.map(row => <tr key={row.id}>
                  <td style={cellStyle}><bdi>{row.name}</bdi></td><td style={cellStyle}><bdi>{row.name_fa || "—"}</bdi></td>
                  <td style={cellStyle}>{roleLabel(row, t)}</td><td style={cellStyle}>
                    <span style={{ color: row.is_active ? tokens.colors.success : tokens.colors.muted }}>{row.is_active ? t.active : t.inactive}</span>
                  </td><td style={cellStyle}><Button variant="secondary" disabled={busy} onClick={() => void openDetail(row.id)}
                    aria-label={t.details + ": " + row.name}>{t.details}</Button></td>
                </tr>)}</tbody>
              </table>
            </div>}
          <div style={{ ...actionsStyle, marginTop: tokens.spacing.md }}>
            <Button variant="secondary" disabled={busy || query.page <= 1} onClick={() => reload({ ...query, page: query.page - 1 })}>{t.previous}</Button>
            <span>{t.page} <bdi>{query.page} / {pageCount}</bdi></span>
            <Button variant="secondary" disabled={busy || query.page >= pageCount} onClick={() => reload({ ...query, page: query.page + 1 })}>{t.next}</Button>
          </div>
        </>}
    </Card>
    {panel.type !== "none" && <Card>
      <div style={{ ...actionsStyle, justifyContent: "space-between" }}>
        <h3 ref={focusHeading} tabIndex={-1}>{form ? (form.type === "create" ? t.createParty : t.edit) :
          panel.type === "status" ? (panel.row.is_active ? t.deactivate : t.activate) : t.details}</h3>
        <Button variant="secondary" onClick={closePanel} disabled={busy}>{t.cancel}</Button>
      </div>
      {panel.type === "loading" && <p role="status">{t.loading}</p>}
      {detail && <>
        <dl style={gridStyle}>
          <div><dt>{t.partyName}</dt><dd><bdi>{detail.name}</bdi></dd></div>
          <div><dt>{t.partyNameFa}</dt><dd><bdi>{detail.name_fa || "—"}</bdi></dd></div>
          <div><dt>{t.partyRole}</dt><dd>{roleLabel(detail, t)}</dd></div>
          <div><dt>{t.partyStatus}</dt><dd>{detail.is_active ? t.active : t.inactive}</dd></div>
          {editableParty(detail) ? <>
            <div><dt>{t.phone}</dt><dd><bdi>{detail.phone || "—"}</bdi></dd></div>
            <div><dt>{t.address}</dt><dd><bdi>{detail.address || "—"}</bdi></dd></div>
            <div><dt>{t.note}</dt><dd><bdi>{detail.note || "—"}</bdi></dd></div>
          </> : null}
        </dl>
        {!editableParty(detail) && <p>{t.partyReadOnly}</p>}
        <div style={actionsStyle}>
          {editableParty(detail) && <Button onClick={() => startEdit(detail)}>{t.edit}</Button>}
          <Button variant={detail.is_active ? "danger" : "secondary"} onClick={() => { setNotice(null); setPanel({ type: "status", row: detail, reason: "" }); }}>
            {detail.is_active ? t.deactivate : t.activate}</Button>
        </div>
      </>}
      {form && <form onSubmit={save} style={{ display: "grid", gap: tokens.spacing.md }}>
        <fieldset disabled={busy} style={{ border: 0, padding: 0, margin: 0, minWidth: 0, ...gridStyle }}>
          <label>{t.partyName}<input style={fieldStyle} required maxLength={200} dir="auto" value={form.input.name} onChange={e => changeInput("name", e.target.value)}/></label>
          <label>{t.partyNameFa}<input style={fieldStyle} maxLength={200} dir="auto" value={form.input.name_fa} onChange={e => changeInput("name_fa", e.target.value)}/></label>
          <label>{t.phone}<input style={fieldStyle} type="tel" maxLength={50} dir="auto" value={form.input.phone} onChange={e => changeInput("phone", e.target.value)}/></label>
          <label>{t.address}<textarea style={fieldStyle} maxLength={500} dir="auto" value={form.input.address} onChange={e => changeInput("address", e.target.value)}/></label>
          <label>{t.note}<textarea style={fieldStyle} maxLength={500} dir="auto" value={form.input.note} onChange={e => changeInput("note", e.target.value)}/></label>
          <div><span>{t.partyRole}</span><div style={actionsStyle}>
            <label><input type="checkbox" checked={form.input.is_customer} onChange={e => changeInput("is_customer", e.target.checked)}/> {t.customer}</label>
            <label><input type="checkbox" checked={form.input.is_supplier} onChange={e => changeInput("is_supplier", e.target.checked)}/> {t.supplier}</label>
          </div></div>
        </fieldset>
        <Button type="submit" disabled={busy}>{busy ? t.loading : t.save}</Button>
      </form>}
      {panel.type === "status" && <form onSubmit={save} style={{ display: "grid", gap: tokens.spacing.md }}>
        <p>{t.confirmStatus} <bdi>{panel.row.name}</bdi></p>
        <label>{t.reason}<textarea style={fieldStyle} maxLength={500} value={panel.reason} disabled={busy}
          onChange={e => { const reason = e.target.value; setPanel(current => current.type === "status" ? { ...current, reason } : current); }}/></label>
        <Button type="submit" variant={panel.row.is_active ? "danger" : "primary"} disabled={busy}>{busy ? t.loading : t.confirm}</Button>
      </form>}
    </Card>}
  </div>;
}
