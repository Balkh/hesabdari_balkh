import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ApiRequestError, getProducts, getProduct, createProduct, updateProduct, setProductActive, editableProduct } from "../services/api";
import type { ProductSummary, ProductDetails, ProductPageResult, ProductReferenceLabel, CatalogQuery } from "../services/api";
import type { Access } from "./CatalogPage";
import { translations, type Language } from "../i18n/translations";
import { Button, Card } from "../components";
import { CatalogReference } from "../components/CatalogReference";
import { actionsStyle, cellStyle, fieldStyle, gridStyle, stackStyle, tableScrollStyle, tableStyle, toolbarStyle, fieldsetStyle, helpStyle, noticeStyle } from "../theme/sharedStyles";
import { emptyProductForm, productFormFrom, productInput, productChanges } from "./productForm";
import type { ProductForm } from "./productForm";

type Panel = { type: "none" | "loading" } | { type: "detail"; row: ProductSummary | ProductDetails } |
  { type: "create"; form: ProductForm } | { type: "edit"; row: ProductDetails; form: ProductForm } |
  { type: "status"; row: ProductSummary; reason: string };
type Notice = "partySaved" | "partyNoChange" | "partyUncertain" | "productInvalid" | "productConflict" | "unavailable";
const initial: CatalogQuery = { page: 1, page_size: 25 };
const denied = (e: unknown) => e instanceof ApiRequestError && [401, 403].includes(e.status);
const fields = [
  ["code", "productCode", 30, true], ["name", "partyName", 200, true], ["name_fa", "partyNameFa", 200, true],
  ["barcode", "barcode", 100, false], ["brand", "brand", 200, false],
  ["conversion_factor", "conversionFactor", 32, true], ["ref_purchase_price", "purchaseReference", 32, false],
  ["ref_sales_price", "salesReference", 32, false], ["min_stock", "minStock", 32, true],
  ["max_stock", "maxStock", 32, false], ["reorder_point", "reorderPoint", 32, false],
] as const;
export function ProductRoute({ language, access, referencesAllowed }: { language: Language; access: Access; referencesAllowed: boolean }) {
  const t = translations[language];
  if (access.state === "allowed") return <ProductPage language={language} onDenied={access.block} referencesAllowed={referencesAllowed}/>;
  return <Card><h2>{t.products}</h2><p role={access.state === "checking" ? "status" : "alert"}>{access.state === "checking" ? t.loading : access.state === "denied" ? t.denied : t.unavailable}</p>
    <Button variant="secondary" disabled={access.state === "checking"} onClick={access.refresh}>{t.retry}</Button></Card>;
}
export function ProductPage({ language, onDenied, referencesAllowed }: { language: Language; onDenied: () => void; referencesAllowed: boolean }) {
  const t = translations[language];
  const [query, setQuery] = useState<CatalogQuery>(initial);
  const [search, setSearch] = useState("");
  const [active, setActive] = useState<"" | "true" | "false">("");
  const [canFilterActive, setCanFilterActive] = useState(false);
  const [list, setList] = useState<ProductPageResult | null>(null);
  const [error, setError] = useState(false);
  const [panel, setPanel] = useState<Panel>({ type: "none" });
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState(false);
  const [version, setVersion] = useState(0);
  const listRequest = useRef<AbortController | null>(null);
  const detailRequest = useRef<AbortController | null>(null);
  const mutation = useRef<AbortController | null>(null);
  const locked = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => () => { detailRequest.current?.abort(); mutation.current?.abort(); }, []);
  useEffect(() => {
    const controller = new AbortController(); listRequest.current = controller;
    getProducts(query, controller.signal).then(data => {
      if (controller.signal.aborted) return;
      setList(data);
      setCanFilterActive(data.can_filter_active);
    }).catch(e => {
      if (controller.signal.aborted) return;
      setList(null); setCanFilterActive(false); detailRequest.current?.abort(); setPanel({ type: "none" });
      if (query.active && e instanceof ApiRequestError && e.status === 400) {
        setActive("");
        setQuery({ ...query, active: undefined, page: 1 });
        return;
      }
      setError(true);
      if (denied(e)) onDenied();
    });
    return () => controller.abort();
  }, [query, version, onDenied]);
  useEffect(() => { if (panel.type !== "none" && panel.type !== "loading") heading.current?.focus(); }, [panel.type]);
  function close() { detailRequest.current?.abort(); setPanel({ type: "none" }); }
  function reload(next = query) { listRequest.current?.abort(); close(); setList(null); setError(false); setQuery(next); setVersion(v => v + 1); }
  async function detail(id: number) {
    if (locked.current) return;
    close(); setNotice(null); setPanel({ type: "loading" });
    const controller = new AbortController(); detailRequest.current = controller;
    try { const row = await getProduct(id, controller.signal); if (!controller.signal.aborted) setPanel({ type: "detail", row }); }
    catch (e) { if (!controller.signal.aborted) { close(); if (denied(e)) onDenied(); else setNotice("unavailable"); } }
  }
  function change(key: keyof ProductForm, value: string) {
    setPanel(p => p.type === "create" || p.type === "edit" ? { ...p, form: { ...p.form, [key]: value } } : p);
  }
  async function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (locked.current || (panel.type !== "create" && panel.type !== "edit" && panel.type !== "status")) return;
    const current = panel;
    const input = current.type === "status" ? null : productInput(current.form);
    if (current.type !== "status" && (!input || !referencesAllowed)) { setNotice("productInvalid"); return; }
    const before = current.type === "edit" ? productInput(productFormFrom(current.row)) : null;
    const changes = before && input ? productChanges(before, input) : null;
    if (current.type === "edit" && (!changes || !Object.keys(changes).length)) { setNotice("partyNoChange"); return; }
    locked.current = true; setBusy(true); setNotice(null);
    const controller = new AbortController(); mutation.current = controller;
    try {
      if (current.type === "create" && input) await createProduct(input, controller.signal);
      else if (current.type === "edit" && changes) await updateProduct(current.row.id, changes, controller.signal);
      else if (current.type === "status" && typeof current.row.is_active === "boolean") await setProductActive(current.row.id, !current.row.is_active, current.reason.trim(), controller.signal);
      if (!controller.signal.aborted) { setNotice("partySaved"); reload({ ...query, page: 1 }); }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (denied(error)) { setList(null); close(); onDenied(); }
      else if (error instanceof ApiRequestError && error.status === 400) setNotice("productInvalid");
      else if (error instanceof ApiRequestError && error.status === 409) { setNotice("productConflict"); reload(); }
      else { setNotice("partyUncertain"); reload(); }
    } finally { locked.current = false; if (!controller.signal.aborted) setBusy(false); }
  }
  const form = panel.type === "create" || panel.type === "edit" ? panel.form : null;
  const row = panel.type === "detail" ? panel.row : null;
  const full = row && editableProduct(row) ? row : null;
  const referenceName = (label: ProductReferenceLabel | null | undefined, id?: number | null) =>
    (language === "fa" ? label?.name_fa || label?.name : label?.name) || id || "—";
  const detailFields = row ? [
    [t.productCode, row.code],
    [t.partyName, row.name],
    [t.partyNameFa, row.name_fa],
    [t.primaryUnit, referenceName(row.primary_uom_label, row.primary_uom_id)],
    [t.secondaryUnit, referenceName(row.secondary_uom_label, row.secondary_uom_id)],
    ...(row.category_id === undefined ? [] : [
      [t.productCategory, referenceName(row.category_label, row.category_id)],
      [t.status, row.is_active ? t.active : t.inactive],
    ]),
    ...(full ? [
      ...fields.slice(3).map(([key, label]) => [t[label], full[key] ?? "—"]),
      [t.description, full.description],
    ] : []),
  ] : [];
  const pages = list ? Math.max(1, Math.min(100000, Math.ceil(list.count / list.page_size))) : 1;
  const minimumOnly = !!list?.results.some(r => r.category_id === undefined);
  const columnLabels = [
    t.productCode, t.partyName, t.partyNameFa,
    ...(minimumOnly ? [] : [t.productCategory]),
    t.primaryUnit, t.secondaryUnit,
    ...(minimumOnly ? [] : [t.status]), t.details,
  ];
  return <div style={stackStyle}><Card>
    <div style={toolbarStyle}><h2>{t.products}</h2>{referencesAllowed && list?.can_create && <Button disabled={busy} onClick={() => { close(); setNotice(null); setPanel({ type: "create", form: emptyProductForm() }); }}>{t.newIdentity}</Button>}</div>
    <form style={stackStyle} onSubmit={e => { e.preventDefault(); setNotice(null); reload({ ...initial, q: search.trim(), active: canFilterActive && active ? active : undefined }); }}>
      <label>{t.partySearch}<input style={fieldStyle} maxLength={200} value={search} dir="auto" disabled={busy} onChange={e => setSearch(e.target.value)}/></label>
      {canFilterActive && <label>{t.status}<select name="active" style={fieldStyle} value={active} disabled={busy} onChange={e => setActive(e.target.value as typeof active)}>
        <option value="">{t.all}</option><option value="true">{t.active}</option><option value="false">{t.inactive}</option>
      </select></label>}
      <div style={actionsStyle}><Button type="submit" disabled={busy}>{t.search}</Button><Button type="button" variant="secondary" disabled={busy} onClick={() => { setSearch(""); setActive(""); setNotice(null); reload(initial); }}>{t.resetFilters}</Button><Button type="button" variant="secondary" disabled={busy} onClick={() => reload()}>{t.refresh}</Button></div>
    </form>
    <p style={helpStyle}>{t.catalogPermissionHelp}</p>
    {notice && <p role={notice === "partySaved" || notice === "partyNoChange" ? "status" : "alert"} style={noticeStyle(notice === "partySaved" ? "success" : notice === "partyNoChange" ? "muted" : "danger")}>{t[notice]}</p>}
    {error ? <p role="alert">{t.unavailable}</p> : !list ? <p role="status">{t.loading}</p> : <>
      <p role="status">{t.totalRecords}: <bdi>{list.count}</bdi></p>
      {list.results.length === 0 ? <p>{t.identityNoResults}</p> : <div style={tableScrollStyle}>
        <table style={tableStyle}>
          <thead><tr>{columnLabels.map((label, i) => <th key={i} scope="col" style={cellStyle}>{label}</th>)}</tr></thead>
          <tbody>{list.results.map(item => <tr key={item.id}>
            <td style={cellStyle}><bdi>{item.code}</bdi></td>
            <td style={cellStyle}><bdi>{item.name}</bdi></td>
            <td style={cellStyle}><bdi>{item.name_fa}</bdi></td>
            {!minimumOnly && <td style={cellStyle}><bdi>{referenceName(item.category_label, item.category_id)}</bdi></td>}
            <td style={cellStyle}><bdi>{referenceName(item.primary_uom_label, item.primary_uom_id)}</bdi></td>
            <td style={cellStyle}><bdi>{referenceName(item.secondary_uom_label, item.secondary_uom_id)}</bdi></td>
            {!minimumOnly && <td style={cellStyle}>{item.is_active ? t.active : t.inactive}</td>}
            <td style={cellStyle}><Button variant="secondary" disabled={busy} aria-label={t.details + ": " + item.name} onClick={() => void detail(item.id)}>{t.details}</Button></td>
          </tr>)}</tbody>
        </table>
      </div>}
      <div style={actionsStyle}><Button variant="secondary" disabled={busy || query.page <= 1} onClick={() => reload({...query,page:query.page-1})}>{t.previous}</Button><span>{t.page} <bdi>{query.page} / {pages}</bdi></span><Button variant="secondary" disabled={busy || query.page >= pages} onClick={() => reload({...query,page:query.page+1})}>{t.next}</Button></div>
    </>}
  </Card>{panel.type !== "none" && <Card><div style={toolbarStyle}><h3 ref={heading} tabIndex={-1}>{panel.type === "create" ? t.newIdentity : panel.type === "edit" ? t.edit : panel.type === "status" ? t.confirmStatus : t.details}</h3><Button variant="secondary" disabled={busy} onClick={close}>{t.cancel}</Button></div>
    {panel.type === "loading" && <p role="status">{t.loading}</p>}
    {row && <>
      <dl style={gridStyle}>{detailFields.map(([label, value], i) => <div key={i}><dt>{label}</dt><dd><bdi>{value}</bdi></dd></div>)}</dl>
      {((full && referencesAllowed) || row.can_set_active) ?
        <div style={actionsStyle}>
          {full && referencesAllowed && <Button onClick={() => { setNotice(null); setPanel({ type: "edit", row: full, form: productFormFrom(full) }); }}>{t.edit}</Button>}
          {row.can_set_active && <Button variant={row.is_active ? "danger" : "secondary"} onClick={() => { setNotice(null); setPanel({ type: "status", row, reason: "" }); }}>{row.is_active ? t.deactivate : t.activate}</Button>}
        </div> : <p style={helpStyle}>{t.partyReadOnly}</p>}</>}
    {form && <form style={stackStyle} onSubmit={save}><fieldset style={fieldsetStyle} disabled={busy}>
      {fields.map(([key,label,max,required]) => <label key={key}>{t[label]}<input name={key} style={fieldStyle} maxLength={max} required={required} dir={key === "name" || key === "name_fa" || key === "brand" ? "auto" : "ltr"} value={form[key]} onChange={e => change(key,e.target.value)}/></label>)}
      <CatalogReference resource="categories" value={form.category} onChange={v => change("category",v)} label={t.productCategory} language={language} disabled={busy}/>
      <CatalogReference resource="uom" value={form.primary_uom} onChange={v => change("primary_uom",v)} label={t.primaryUnit} language={language} disabled={busy}/>
      <CatalogReference resource="uom" value={form.secondary_uom} onChange={v => change("secondary_uom",v)} label={t.secondaryUnit} language={language} disabled={busy} optional/>
      <label>{t.description}<textarea style={fieldStyle} maxLength={500} value={form.description} onChange={e => change("description",e.target.value)}/></label>
      </fieldset><Button type="submit" disabled={busy || !referencesAllowed}>{busy ? t.loading : t.save}</Button></form>}
    {panel.type === "status" && <form style={stackStyle} onSubmit={save}><p>{t.confirmStatus} <bdi>{panel.row.name}</bdi></p><label>{t.reason}<textarea style={fieldStyle} maxLength={500} disabled={busy} value={panel.reason} onChange={e => { const reason=e.target.value; setPanel(p => p.type === "status" ? {...p,reason} : p); }}/></label><Button type="submit" disabled={busy}>{t.confirm}</Button></form>}
  </Card>}</div>;
}
