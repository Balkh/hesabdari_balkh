import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { ApiRequestError, getProducts, getCatalog, getCatalogIdentity, createCatalogIdentity, updateCatalogIdentity, setCatalogIdentityActive } from "../services/api";
import type { CatalogResource, CatalogInput, CatalogDetails, CatalogQuery, CatalogPageResult } from "../services/api";
import { getAssignedDocuments, getDraftForms, type DraftDomain } from "../services/draftApi";
import { translations, type Language } from "../i18n/translations";
import { Button, Card } from "../components";
import { WarehouseCheckQueue } from "./WarehouseCheckQueue";
import { WarehouseHandoverQueue } from "./WarehouseHandoverQueue";
import { WarehouseStockPanel } from "./WarehouseStockPanel";
import { WarehouseTransitPanel } from "./WarehouseTransitPanel";
import { actionsStyle, cellStyle, fieldStyle, gridStyle, stackStyle, tableScrollStyle, tableStyle, toolbarStyle, fieldsetStyle, helpStyle, noticeStyle } from "../theme/sharedStyles";

type AccessState = "checking" | "allowed" | "denied" | "unavailable";
export type Access = { state: AccessState; block: () => void; refresh: () => void };
const denied = (error: unknown) => error instanceof ApiRequestError && [401, 403].includes(error.status);
type WorkspaceResource = CatalogResource | "products" | "saleReviews" | "purchaseReviews" | DraftDomain;

export function useCatalogAccess(resource: WorkspaceResource): Access {
  const [state, setState] = useState<AccessState>("checking");
  const [version, setVersion] = useState(0);
  const pending = useRef<AbortController | null>(null);
  const block = useCallback(() => { pending.current?.abort(); setState("denied"); }, []);
  const refresh = useCallback(() => {
    pending.current?.abort(); setState("checking"); setVersion(n => n + 1);
  }, []);
  useEffect(() => {
    const controller = new AbortController(); pending.current = controller;
    const query = { page: 1, page_size: 1 };
    const probe = resource === "products" ? getProducts(query, controller.signal) :
      resource === "saleReviews" || resource === "purchaseReviews"
      ? getAssignedDocuments(resource === "saleReviews" ? "sales" : "purchases", query, controller.signal) :
      resource === "purchases" || resource === "sales" ? getDraftForms(resource, query, controller.signal) :
        getCatalog(resource, query, controller.signal);
    probe.then(() => {
      if (!controller.signal.aborted) setState("allowed");
    }).catch(error => {
      if (!controller.signal.aborted) setState(denied(error) ? "denied" : "unavailable");
    });
    return () => controller.abort();
  }, [resource, version]);
  return { state, block, refresh };
}

export function CatalogAccessGate({ children }: { children: (access: Record<WorkspaceResource, Access>) => ReactNode }) {
  const categories = useCatalogAccess("categories");
  const uom = useCatalogAccess("uom");
  const warehouses = useCatalogAccess("warehouses");
  const products = useCatalogAccess("products");
  const purchases = useCatalogAccess("purchases");
  const sales = useCatalogAccess("sales");
  const saleReviews = useCatalogAccess("saleReviews");
  const purchaseReviews = useCatalogAccess("purchaseReviews");
  return <>{children({ categories, uom, warehouses, products, purchases, sales, saleReviews, purchaseReviews })}</>;
}
export function CatalogRoute({ resource, language, access }: { resource: CatalogResource; language: Language; access: Access }) {
  const t = translations[language];
  if (access.state === "allowed") return <CatalogPage key={resource} resource={resource} language={language} onDenied={access.block}/>;
  return <Card><h2>{t[resource]}</h2><p role={access.state === "checking" ? "status" : "alert"}>
    {access.state === "checking" ? t.loading : access.state === "denied" ? t.denied : t.unavailable}
  </p><Button variant="secondary" disabled={access.state === "checking"} onClick={access.refresh}>{t.retry}</Button></Card>;
}
const initialQuery: CatalogQuery = { page: 1, page_size: 25 };
type Panel = { type: "none" } | { type: "loading" } | { type: "detail"; row: CatalogDetails } |
  { type: "create"; input: CatalogInput } | { type: "edit"; row: CatalogDetails; input: CatalogInput } |
  { type: "status"; row: CatalogDetails; reason: string };
type Load = { state: "loading" } | { state: "error" } | { state: "ready"; data: CatalogPageResult };
type Notice = "partySaved" | "partyUncertain" | "partyNoChange" | "identityInvalid" | "unavailable";
export function CatalogPage({ resource, language, onDenied }: { resource: CatalogResource; language: Language; onDenied: () => void }) {
  const t = translations[language];
  const [query, setQuery] = useState<CatalogQuery>(initialQuery);
  const [search, setSearch] = useState("");
  const [active, setActive] = useState<"" | "true" | "false">("");
  const [list, setList] = useState<Load>({ state: "loading" });
  const [panel, setPanel] = useState<Panel>({ type: "none" });
  const [version, setVersion] = useState(0);
  const [stockVersion, setStockVersion] = useState(0);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const listRequest = useRef<AbortController | null>(null);
  const detailRequest = useRef<AbortController | null>(null);
  const mutation = useRef<AbortController | null>(null);
  const locked = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => () => { detailRequest.current?.abort(); mutation.current?.abort(); }, []);
  useEffect(() => {
    const controller = new AbortController(); listRequest.current = controller;
    getCatalog(resource, query, controller.signal).then(data => {
      if (!controller.signal.aborted) setList({ state: "ready", data });
    }).catch(error => {
      if (controller.signal.aborted) return;
      setList({ state: "error" }); detailRequest.current?.abort(); setPanel({ type: "none" });
      if (denied(error)) onDenied();
    });
    return () => controller.abort();
  }, [resource, query, version, onDenied]);
  useEffect(() => { if (panel.type !== "none" && panel.type !== "loading") heading.current?.focus(); }, [panel.type]);
  function close() { detailRequest.current?.abort(); setPanel({ type: "none" }); }
  function reload(next: CatalogQuery = query) {
    listRequest.current?.abort(); close(); setList({ state: "loading" }); setQuery(next); setVersion(v => v + 1);
  }
  async function detail(id: number) {
    if (locked.current) return;
    close(); setNotice(null); setPanel({ type: "loading" });
    const controller = new AbortController(); detailRequest.current = controller;
    try {
      const row = await getCatalogIdentity(resource, id, controller.signal);
      if (!controller.signal.aborted) setPanel({ type: "detail", row });
    } catch (error) {
      if (controller.signal.aborted) return;
      close(); if (denied(error)) onDenied(); else setNotice("unavailable");
    }
  }
  function change(key: keyof CatalogInput, value: string) {
    setPanel(p => p.type === "create" || p.type === "edit" ? { ...p, input: { ...p.input, [key]: value } } : p);
  }
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (locked.current || !(panel.type === "create" || panel.type === "edit" || panel.type === "status")) return;
    const current = panel;
    let input: CatalogInput | undefined;
    if (current.type !== "status") {
      input = { name: current.input.name.trim(), name_fa: current.input.name_fa.trim() };
      if (!input.name || input.name.length > 200 || input.name_fa.length > 200) { setNotice("identityInvalid"); return; }
      if (current.type === "edit" && input.name === current.row.name && input.name_fa === current.row.name_fa) { setNotice("partyNoChange"); return; }
    } else if (current.reason.trim().length > 500) { setNotice("identityInvalid"); return; }
    locked.current = true; setBusy(true); setNotice(null);
    const controller = new AbortController(); mutation.current = controller;
    try {
      if (current.type === "create" && input) await createCatalogIdentity(resource, input, controller.signal);
      else if (current.type === "edit" && input) {
        const changes: Partial<CatalogInput> = {};
        if (input.name !== current.row.name) changes.name = input.name;
        if (input.name_fa !== current.row.name_fa) changes.name_fa = input.name_fa;
        await updateCatalogIdentity(resource, current.row.id, changes, controller.signal);
      } else if (current.type === "status") await setCatalogIdentityActive(resource, current.row.id, !current.row.is_active, current.reason.trim(), controller.signal);
      if (!controller.signal.aborted) { setNotice("partySaved"); reload({ ...query, page: 1 }); }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (denied(error)) { close(); setList({ state: "loading" }); onDenied(); }
      else if (error instanceof ApiRequestError && error.status === 400) setNotice("identityInvalid");
      else { setNotice("partyUncertain"); reload({ ...query, page: 1 }); }
    } finally { locked.current = false; if (!controller.signal.aborted) setBusy(false); }
  }
  const form = panel.type === "create" || panel.type === "edit" ? panel : null;
  const row = panel.type === "detail" ? panel.row : null;
  const pages = list.state === "ready" ? Math.min(100000, Math.max(1, Math.ceil(list.data.count / list.data.page_size))) : 1;
  return <div style={stackStyle}>
    <Card>
      <div style={toolbarStyle}><h2>{t[resource]}</h2>{list.state === "ready" && list.data.can_create && <Button disabled={busy} onClick={() => {
        close(); setNotice(null); setPanel({ type: "create", input: { name: "", name_fa: "" } });
      }}>{t.newIdentity}</Button>}</div>
      <form style={stackStyle} onSubmit={e => { e.preventDefault(); setNotice(null); reload({ ...initialQuery, q: search.trim(), active: active || undefined }); }}>
        <div style={gridStyle}>
          <label>{t.partySearch}<input style={fieldStyle} maxLength={200} dir="auto" value={search} onChange={e => setSearch(e.target.value)} disabled={busy}/></label>
          <label>{t.status}<select style={fieldStyle} value={active} onChange={e => setActive(e.target.value as typeof active)} disabled={busy}>
            <option value="">{t.all}</option><option value="true">{t.active}</option><option value="false">{t.inactive}</option>
          </select></label>
        </div>
        <div style={actionsStyle}><Button type="submit" disabled={busy}>{t.search}</Button>
          <Button type="button" variant="secondary" disabled={busy} onClick={() => { setSearch(""); setActive(""); setNotice(null); reload(initialQuery); }}>{t.resetFilters}</Button>
          <Button type="button" variant="secondary" disabled={busy} onClick={() => { setNotice(null); reload(); }}>{t.refresh}</Button></div>
      </form>
      <p style={helpStyle}>{t.catalogPermissionHelp}</p>
      {notice && <p role={notice === "partySaved" || notice === "partyNoChange" ? "status" : "alert"}
        style={noticeStyle(notice === "partySaved" ? "success" : notice === "partyNoChange" ? "muted" : "danger")}>{t[notice]}</p>}
      {list.state === "loading" ? <p role="status">{t.loading}</p> : list.state === "error" ? <p role="alert">{t.unavailable}</p> : <>
        <p role="status">{t.totalRecords}: <bdi>{list.data.count}</bdi></p>
        {list.data.results.length === 0 ? <p>{t.identityNoResults}</p> :
          <div style={tableScrollStyle}><table style={tableStyle}>
            <thead><tr>{[t.partyName, t.partyNameFa, t.status, t.details].map((label, i) => <th scope="col" style={cellStyle} key={i}>{label}</th>)}</tr></thead>
            <tbody>{list.data.results.map(item => <tr key={item.id}>
              <td style={cellStyle}><bdi>{item.name}</bdi></td><td style={cellStyle}><bdi>{item.name_fa || "—"}</bdi></td>
              <td style={cellStyle}><span style={noticeStyle(item.is_active ? "success" : "muted")}>{item.is_active ? t.active : t.inactive}</span></td>
              <td style={cellStyle}><Button variant="secondary" disabled={busy} aria-label={t.details + ": " + item.name} onClick={() => void detail(item.id)}>{t.details}</Button></td>
            </tr>)}</tbody>
          </table></div>}
        <div style={actionsStyle}><Button variant="secondary" disabled={busy || query.page <= 1} onClick={() => reload({ ...query, page: query.page - 1 })}>{t.previous}</Button>
          <span>{t.page} <bdi>{query.page} / {pages}</bdi></span>
          <Button variant="secondary" disabled={busy || query.page >= pages} onClick={() => reload({ ...query, page: query.page + 1 })}>{t.next}</Button></div>
      </>}
    </Card>
    {panel.type !== "none" && <Card>
      <div style={toolbarStyle}><h3 ref={heading} tabIndex={-1}>{form ? (form.type === "create" ? t.newIdentity : t.edit) : panel.type === "status" ? t.confirmStatus : t.details}</h3>
        <Button variant="secondary" disabled={busy} onClick={close}>{t.cancel}</Button></div>
      {panel.type === "loading" && <p role="status">{t.loading}</p>}
      {row && <><dl style={gridStyle}><div><dt>{t.partyName}</dt><dd><bdi>{row.name}</bdi></dd></div><div><dt>{t.partyNameFa}</dt><dd><bdi>{row.name_fa || "—"}</bdi></dd></div>
        <div><dt>{t.status}</dt><dd>{row.is_active ? t.active : t.inactive}</dd></div></dl>
        {(row.can_edit || row.can_set_active) && <div style={actionsStyle}>
          {row.can_edit && <Button onClick={() => { setNotice(null); setPanel({ type: "edit", row, input: { name: row.name, name_fa: row.name_fa } }); }}>{t.edit}</Button>}
          {row.can_set_active && <Button variant={row.is_active ? "danger" : "secondary"} onClick={() => { setNotice(null); setPanel({ type: "status", row, reason: "" }); }}>{row.is_active ? t.deactivate : t.activate}</Button>}
        </div>}
        {resource === "warehouses" && row.can_view_stock && <>
          <WarehouseStockPanel key={`stock-${row.id}`} warehouseId={row.id} language={language} refreshVersion={stockVersion} />
          <WarehouseTransitPanel key={`transit-${row.id}`} warehouseId={row.id} language={language}
            onStockReceived={() => setStockVersion(current => current + 1)} />
        </>}
        {resource === "warehouses" && row.can_issue_sale_checks &&
          <WarehouseCheckQueue key={`issue-${row.id}`} warehouseId={row.id} language={language} />}
        {resource === "warehouses" && row.can_confirm_sale_handovers &&
          <WarehouseHandoverQueue key={`handover-${row.id}`} warehouseId={row.id} language={language} />}</>}
      {form && <form style={stackStyle} onSubmit={save}><fieldset style={fieldsetStyle} disabled={busy}>
        <label>{t.partyName}<input style={fieldStyle} required maxLength={200} dir="auto" value={form.input.name} onChange={e => change("name", e.target.value)}/></label>
        <label>{t.partyNameFa}<input style={fieldStyle} maxLength={200} dir="auto" value={form.input.name_fa} onChange={e => change("name_fa", e.target.value)}/></label>
        </fieldset><Button type="submit" disabled={busy}>{busy ? t.loading : t.save}</Button></form>}
      {panel.type === "status" && <form style={stackStyle} onSubmit={save}><p>{t.confirmStatus} <bdi>{panel.row.name}</bdi></p>
        <label>{t.reason}<textarea style={fieldStyle} maxLength={500} disabled={busy} value={panel.reason} onChange={e => {
          const reason = e.target.value; setPanel(p => p.type === "status" ? { ...p, reason } : p);
        }}/></label><Button type="submit" variant={panel.row.is_active ? "danger" : "primary"} disabled={busy}>{t.confirm}</Button></form>}
    </Card>}
  </div>;
}
