import { useEffect, useState } from "react";
import { getCatalog, getCatalogIdentity } from "../services/api";
import type { CatalogIdentity } from "../services/api";
import { translations, type Language } from "../i18n/translations";
import { Button } from "./Button";
import { actionsStyle, fieldStyle, stackStyle, helpStyle } from "../theme/sharedStyles";

export function CatalogReference({ resource, value, onChange, label, language, optional = false, disabled = false }: {
  resource: "categories" | "uom"; value: string; onChange: (value: string) => void; label: string;
  language: Language; optional?: boolean; disabled?: boolean;
}) {
  const t = translations[language];
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [rows, setRows] = useState<CatalogIdentity[]>([]);
  const [selected, setSelected] = useState<CatalogIdentity | null>(null);
  const [count, setCount] = useState(0);
  const [error, setError] = useState(false);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    setRows([]); setCount(0); setLoading(true); setError(false);
    getCatalog(resource, { q: query, page, page_size: 25 }, controller.signal).then(data => {
      if (!controller.signal.aborted) { setRows(data.results); setCount(data.count); setLoading(false); }
    }).catch(() => { if (!controller.signal.aborted) { setError(true); setLoading(false); } });
    return () => controller.abort();
  }, [resource, page, query]);
  useEffect(() => {
    const controller = new AbortController();
    setSelected(null);
    if (value) getCatalogIdentity(resource, Number(value), controller.signal).then(row => {
      if (!controller.signal.aborted) setSelected(row);
    }).catch(() => {});
    return () => controller.abort();
  }, [resource, value]);
  const options = selected && !rows.some(r => r.id === selected.id) ? [selected, ...rows] : rows;
  return <div style={stackStyle}>
    <label>{label}<select aria-label={label} style={fieldStyle} value={value} required={!optional} disabled={disabled || error} onChange={e => onChange(e.target.value)}>
      <option value="">{optional ? t.noReference : t.chooseReference}</option>
      {value && !options.some(r => String(r.id) === value) && <option value={value}>{t.referenceId}: {value}</option>}
      {options.map(r => <option key={r.id} value={String(r.id)}>{language === "fa" ? r.name_fa || r.name : r.name} (#{r.id}){r.is_active ? "" : " — " + t.inactive}</option>)}
    </select></label>
    <div style={actionsStyle}><input aria-label={label + " — " + t.search} style={fieldStyle} maxLength={200} value={search} disabled={disabled} onChange={e => setSearch(e.target.value)}/>
      <Button type="button" variant="secondary" disabled={disabled} onClick={() => { setPage(1); setQuery(search.trim()); }}>{t.search}</Button>
      <Button type="button" variant="secondary" disabled={disabled || loading || page <= 1} onClick={() => setPage(p => p - 1)}>{t.previous}</Button>
      <Button type="button" variant="secondary" disabled={disabled || loading || page * 25 >= count} onClick={() => setPage(p => p + 1)}>{t.next}</Button>
    </div>
    {loading && <p role="status" style={helpStyle}>{t.loading}</p>}{error && <p role="alert">{t.referenceUnavailable}</p>}
  </div>;
}
