import { useEffect, useRef, useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import { translations, type Language } from "../i18n/translations";
import { ApiRequestError } from "../services/api";
import { getWarehouseCheckAllocations, issueWarehouseCheck, type WarehouseCheckAllocation } from "../services/draftApi";
import { actionsStyle, fieldStyle, stackStyle } from "../theme/sharedStyles";
import { normalizeDraftDigits } from "./draftForm";

type Queue = Awaited<ReturnType<typeof getWarehouseCheckAllocations>>;
type Selection = { row: WarehouseCheckAllocation; quantity: string };
const pageSize = 20;

export function WarehouseCheckQueue({ warehouseId, language }: { warehouseId: number; language: Language }) {
  const t = translations[language];
  const d = draftLabels[language];
  const format = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState({ page: 1, page_size: pageSize, q: "" });
  const [queue, setQueue] = useState<Queue | null>(null);
  const [error, setError] = useState<"denied" | "unavailable" | "checkUncertain" | "checkChanged" | "checkInputRejected" | null>(null);
  const [notice, setNotice] = useState("");
  const [selection, setSelection] = useState<Selection | null>(null);
  const [busy, setBusy] = useState(false);
  const listRequest = useRef<AbortController | null>(null);
  const mutation = useRef<AbortController | null>(null);
  const retry = useRef<{ signature: string; key: string } | null>(null);
  const quantityField = useRef<HTMLInputElement>(null);

  useEffect(() => () => mutation.current?.abort(), []);
  useEffect(() => { quantityField.current?.focus(); }, [selection?.row.id]);
  useEffect(() => {
    const controller = new AbortController();
    listRequest.current = controller;
    getWarehouseCheckAllocations(warehouseId, query, controller.signal).then(data => {
      if (!controller.signal.aborted) setQueue(data);
    }).catch(reason => {
      if (!controller.signal.aborted) setError(reason instanceof ApiRequestError && [401, 403].includes(reason.status)
        ? "denied" : "unavailable");
    });
    return () => controller.abort();
  }, [warehouseId, query]);

  function load(page: number, q: string) {
    listRequest.current?.abort();
    setQueue(null); setSelection(null); setError(null);
    setQuery({ page, page_size: pageSize, q });
  }

  async function issue() {
    if (!selection || mutation.current) return;
    const quantity = Number(selection.quantity);
    const row = selection.row;
    if (!/^[0-9]{1,10}$/.test(selection.quantity) || quantity < 1 || quantity > row.quantity - row.checked_quantity) {
      setError("checkInputRejected");
      return;
    }
    const controller = new AbortController();
    mutation.current = controller;
    setError(null); setNotice(""); setBusy(true);
    const signature = `${row.id}:${quantity}`;
    const key = retry.current?.signature === signature ? retry.current.key : crypto.randomUUID();
    retry.current = { signature, key };
    try {
      const number = await issueWarehouseCheck(warehouseId, row.id, quantity, key, controller.signal);
      if (controller.signal.aborted) return;
      retry.current = null;
      load(1, query.q); setNotice(number);
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiRequestError && [401, 403].includes(reason.status)) {
        listRequest.current?.abort(); setQueue(null); setSelection(null); setError("denied");
      } else if (reason instanceof ApiRequestError && reason.status === 409) {
        load(1, query.q); setError("checkChanged");
      } else if (reason instanceof ApiRequestError && reason.status === 400) setError("checkInputRejected");
      else setError("checkUncertain");
    } finally {
      mutation.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <section className="sale-posting warehouse-execution" aria-label={d.warehouseQueue}>
    <h4>{d.warehouseQueue}</h4>
    {error !== "denied" && <form style={stackStyle} onSubmit={event => { event.preventDefault(); setNotice(""); load(1, search.trim()); }}>
      <label>{d.searchNumber}<input style={fieldStyle} dir="auto" value={search} maxLength={200}
        disabled={busy} onChange={event => setSearch(event.target.value)} /></label>
      <Button type="submit" variant="secondary" disabled={busy}>{t.search}</Button>
    </form>}
    {error && <p role="alert">{error === "denied" || error === "unavailable" ? t[error] : d[error]}</p>}
    {notice && <p role="status">{d.checkedSuccessfully} <strong><bdi>{notice}</bdi></strong></p>}
    {!queue && !error && <p role="status">{t.loading}</p>}
    {queue?.results.length === 0 && <p>{d.noPendingChecks}</p>}
    {queue && queue.results.length > 0 && <ul className="warehouse-execution-list" role="list">
      {queue.results.map(row => {
        const remaining = row.quantity - row.checked_quantity;
        return <li key={row.id}>
          <div className="warehouse-execution-identity">
            <strong><bdi>{language === "fa" ? row.product_name_fa || row.product_name : row.product_name}</bdi></strong>
            <bdi>{row.product_code}</bdi>
          </div>
          <dl className="warehouse-execution-quantities">
            <div><dt>{d.checkSaleNumber}</dt><dd><bdi>{row.document_number}</bdi></dd></div>
            <div><dt>{d.remainingToCheck}</dt><dd><bdi>{format.format(remaining)}</bdi></dd></div>
          </dl>
          {selection?.row.id === row.id ? <form style={stackStyle} onSubmit={event => { event.preventDefault(); void issue(); }}>
            <label>{d.quantity}<input ref={quantityField} style={fieldStyle} inputMode="numeric" dir="ltr" required maxLength={10}
              disabled={busy || error === "checkUncertain"} value={selection.quantity} onChange={event =>
                setSelection({ row, quantity: normalizeDraftDigits(event.target.value) })} /></label>
            <div style={actionsStyle}><Button type="submit" disabled={busy}>{d.issueCheck}</Button>
              <Button type="button" variant="secondary" disabled={busy} onClick={() => setSelection(null)}>{t.cancel}</Button></div>
          </form> : <Button variant="secondary" disabled={busy} onClick={() => {
            setError(null); setNotice(""); setSelection({ row, quantity: String(remaining) });
          }}>{d.prepareCheck}</Button>}
        </li>;
      })}
    </ul>}
    {queue && (query.page > 1 || queue.count > query.page_size) && <div style={actionsStyle}>
      <Button variant="secondary" disabled={busy || query.page <= 1} onClick={() => load(query.page - 1, query.q)}>{t.previous}</Button>
      <span>{t.page} <bdi>{format.format(query.page)}</bdi></span>
      <Button variant="secondary" disabled={busy || query.page >= 100000 || query.page * query.page_size >= queue.count}
        onClick={() => load(query.page + 1, query.q)}>{t.next}</Button>
    </div>}
  </section>;
}
