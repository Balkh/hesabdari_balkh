import { useEffect, useRef, useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import { translations, type Language } from "../i18n/translations";
import { ApiRequestError } from "../services/api";
import { confirmWarehouseHandover, getWarehouseHandovers, type WarehouseHandoverCheck } from "../services/draftApi";
import { actionsStyle, fieldStyle, stackStyle } from "../theme/sharedStyles";

type Queue = Awaited<ReturnType<typeof getWarehouseHandovers>>;
type Notice = "denied" | "unavailable" | "handoverConflict" | "partyUncertain";
const pageSize = 20;

export function WarehouseHandoverQueue({ warehouseId, language }: { warehouseId: number; language: Language }) {
  const t = translations[language];
  const d = draftLabels[language];
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");
  const [query, setQuery] = useState({ page: 1, page_size: pageSize, q: "" });
  const [search, setSearch] = useState("");
  const [queue, setQueue] = useState<Queue | null>(null);
  const [error, setError] = useState<Notice | null>(null);
  const [saved, setSaved] = useState("");
  const [selected, setSelected] = useState<number | null>(null);
  const [attested, setAttested] = useState(false);
  const [busy, setBusy] = useState(false);
  const listRequest = useRef<AbortController | null>(null);
  const mutation = useRef<AbortController | null>(null);
  const retry = useRef<{ id: number; key: string } | null>(null);
  const attestation = useRef<HTMLInputElement>(null);

  useEffect(() => () => mutation.current?.abort(), []);
  useEffect(() => { attestation.current?.focus(); }, [selected]);
  useEffect(() => {
    const controller = new AbortController();
    listRequest.current = controller;
    getWarehouseHandovers(warehouseId, query, controller.signal).then(data => {
      if (!controller.signal.aborted) setQueue(data);
    }).catch(reason => {
      if (!controller.signal.aborted) setError(reason instanceof ApiRequestError && [401, 403].includes(reason.status)
        ? "denied" : "unavailable");
    });
    return () => controller.abort();
  }, [warehouseId, query]);

  function load(page: number, q: string) {
    listRequest.current?.abort();
    setQueue(null); setSelected(null); setAttested(false); setError(null);
    setQuery({ page, q, page_size: pageSize });
  }

  async function confirm(row: WarehouseHandoverCheck) {
    if (!attested || selected !== row.id || mutation.current) return;
    const controller = new AbortController();
    mutation.current = controller;
    const key = retry.current?.id === row.id ? retry.current.key : crypto.randomUUID();
    retry.current = { id: row.id, key };
    setBusy(true); setError(null); setSaved("");
    try {
      await confirmWarehouseHandover(warehouseId, row.id, key, controller.signal);
      if (controller.signal.aborted) return;
      retry.current = null;
      load(1, query.q); setSaved(row.number);
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiRequestError && [401, 403].includes(reason.status)) {
        listRequest.current?.abort(); setQueue(null); setSelected(null); setError("denied");
      } else if (reason instanceof ApiRequestError && reason.status === 409) {
        load(1, query.q); setError("handoverConflict");
      } else setError("partyUncertain");
    } finally {
      mutation.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <section className="sale-posting warehouse-execution" aria-label={d.handoverQueue}>
    <h4>{d.handoverQueue}</h4>
    {error !== "denied" && <form style={stackStyle} onSubmit={event => {
      event.preventDefault(); setSaved(""); load(1, search.trim());
    }}>
      <label>{d.handoverSearch}<input style={fieldStyle} dir="auto" value={search} maxLength={200} disabled={busy}
        onChange={event => setSearch(event.target.value)} /></label>
      <Button type="submit" variant="secondary" disabled={busy}>{t.search}</Button>
    </form>}
    {error && <p role="alert">{error === "handoverConflict" ? d[error] : t[error]}</p>}
    {saved && <p role="status">{d.handoverSaved} <strong><bdi>{saved}</bdi></strong></p>}
    {!queue && !error && <p role="status">{t.loading}</p>}
    {queue?.results.length === 0 && <p>{d.noPendingHandovers}</p>}
    {queue && queue.results.length > 0 && <ul className="warehouse-execution-list" role="list">
      {queue.results.map(row => <li key={row.id}>
        <div className="warehouse-execution-identity">
          <strong><bdi>{language === "fa" ? row.product_name_fa || row.product_name : row.product_name}</bdi></strong>
          <bdi>{row.product_code}</bdi>
        </div>
        <dl className="warehouse-execution-quantities">
          <div><dt>{d.checkNumber}</dt><dd><bdi>{row.number}</bdi></dd></div>
          <div><dt>{d.checkSaleNumber}</dt><dd><bdi>{row.document_number}</bdi></dd></div>
          <div><dt>{d.quantity}</dt><dd><bdi>{number.format(row.quantity)}</bdi></dd></div>
        </dl>
        {selected === row.id ? <form style={stackStyle} onSubmit={event => { event.preventDefault(); void confirm(row); }}>
          <label className="commercial-approval-check"><input ref={attestation} type="checkbox" required disabled={busy}
            checked={attested} onChange={event => setAttested(event.target.checked)} />{d.handoverAttestation}</label>
          <div style={actionsStyle}><Button type="submit" disabled={!attested || busy}>{d.confirmHandover}</Button>
            <Button type="button" variant="secondary" disabled={busy} onClick={() => setSelected(null)}>{t.cancel}</Button></div>
        </form> : <Button variant="secondary" disabled={busy} onClick={() => {
          setSelected(row.id); setAttested(false); setSaved(""); setError(null);
        }}>{d.handoverReview}</Button>}
      </li>)}
    </ul>}
    {queue && (query.page > 1 || queue.count > query.page_size) && <div style={actionsStyle}>
      <Button variant="secondary" disabled={busy || query.page <= 1} onClick={() => load(query.page - 1, query.q)}>{t.previous}</Button>
      <span>{t.page} <bdi>{number.format(query.page)}</bdi></span>
      <Button variant="secondary" disabled={busy || query.page >= 100000 || query.page * query.page_size >= queue.count}
        onClick={() => load(query.page + 1, query.q)}>{t.next}</Button>
    </div>}
  </section>;
}
