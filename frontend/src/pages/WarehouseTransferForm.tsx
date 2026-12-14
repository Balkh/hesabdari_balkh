import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "../components";
import { draftReferenceName, ReferenceDialog, type ReferenceQuery } from "../components/DraftReferenceDialog";
import { translations, type Language } from "../i18n/translations";
import { warehouseStockLabels } from "../i18n/warehouseStock";
import { ApiRequestError } from "../services/api";
import type { ReferenceOption } from "../services/draftApi";
import { getTransferDestinations, postWarehouseTransfer, type StockItem } from "../services/warehouseStockApi";
import { actionsStyle, fieldStyle, gridStyle, stackStyle } from "../theme/sharedStyles";
import { displayDraftDate, normalizeDraftDigits } from "./draftForm";

type Notice = "denied" | "transferPeriod" | "transferInvalid" | "retryTransfer";

export function WarehouseTransferForm({ warehouseId, item, language, busy, onBusy, onCancel, onSaved }: {
  warehouseId: number; item: StockItem; language: Language; busy: boolean;
  onBusy: (busy: boolean) => void; onCancel: () => void; onSaved: (reference: string) => void;
}) {
  const d = warehouseStockLabels[language], t = translations[language];
  const [destination, setDestination] = useState<ReferenceOption | null>(null);
  const [selecting, setSelecting] = useState(false);
  const [quantity, setQuantity] = useState("");
  const [date, setDate] = useState("");
  const [reference, setReference] = useState("");
  const [reason, setReason] = useState("");
  const [notice, setNotice] = useState<Notice | null>(null);
  const pending = useRef<AbortController | null>(null);
  const retry = useRef<{ signature: string; key: string } | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const count = /^\d{1,10}$/.test(quantity) ? Number(quantity) : 0;
  const overStock = BigInt(count) > BigInt(item.on_hand);
  const valid = !!destination && count > 0 && count <= 2 ** 31 - 1 && !overStock && !!date &&
    !!reference.trim() && !!reason.trim();
  const fixed = busy || notice === "retryTransfer";

  useEffect(() => {
    heading.current?.focus();
    return () => pending.current?.abort();
  }, []);
  const fetchOptions = useCallback((query: ReferenceQuery, signal: AbortSignal) =>
    getTransferDestinations(warehouseId, query, signal), [warehouseId]);

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending.current || !valid || !destination) return;
    const input = { product_id: item.product_id, destination_id: Number(destination.value), quantity: count,
      movement_date: date, reference: reference.trim(), reason: reason.trim() };
    const signature = JSON.stringify(input);
    const key = retry.current?.signature === signature ? retry.current.key : crypto.randomUUID();
    retry.current = { signature, key };
    const controller = new AbortController();
    pending.current = controller;
    onBusy(true);
    setNotice(null);
    try {
      const receipt = await postWarehouseTransfer(warehouseId, input, key, controller.signal);
      if (!controller.signal.aborted) onSaved(receipt);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiRequestError) {
        if ([401, 403].includes(error.status)) { setNotice("denied"); return; }
        if (error.code === "warehouse_transfer_period") { setNotice("transferPeriod"); return; }
        if ([400, 409].includes(error.status)) { setNotice("transferInvalid"); return; }
      }
      setNotice("retryTransfer");
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) onBusy(false);
    }
  }

  return <section className="warehouse-movement-history warehouse-transfer-form" aria-label={d.transfer} style={stackStyle}>
    <h5 ref={heading} tabIndex={-1}>{d.transfer}</h5>
    <form style={stackStyle} onSubmit={submit}>
      <div style={actionsStyle}>
        <Button type="button" variant="secondary" disabled={fixed} onClick={() => setSelecting(true)}>{d.chooseDestination}</Button>
        {destination && <bdi>{draftReferenceName(destination, language)}</bdi>}
      </div>
      <div style={gridStyle}>
        <label>{d.quantity}<input name="transfer_quantity" style={fieldStyle} dir="ltr" inputMode="numeric" required
          maxLength={10} value={quantity} disabled={fixed} onChange={event => setQuantity(normalizeDraftDigits(event.target.value))} /></label>
        <label>{d.transferDate}<input name="transfer_date" style={fieldStyle} type="date" dir="ltr" required
          value={date} disabled={fixed} onChange={event => setDate(event.target.value)} />
          {language === "fa" && date && <small><bdi>{displayDraftDate(date, language)}</bdi></small>}</label>
      </div>
      {overStock && <p role="alert">{d.transferLimit}</p>}
      <label>{d.transferRef}<input name="transfer_reference" style={fieldStyle} dir="auto" maxLength={80} required
        value={reference} disabled={fixed} onChange={event => setReference(event.target.value)} /></label>
      <label>{d.transferReason}<textarea name="transfer_reason" style={fieldStyle} dir="auto" maxLength={500} required
        value={reason} disabled={fixed} onChange={event => setReason(event.target.value)} /></label>
      {notice && <p role="alert">{notice === "denied" ? t.denied : d[notice]}</p>}
      <div style={actionsStyle}>
        <Button type="submit" disabled={busy || !valid}>{notice === "retryTransfer" ? t.retry : d.confirmTransfer}</Button>
        <Button type="button" variant="secondary" disabled={busy} onClick={onCancel}>{t.cancel}</Button>
      </div>
    </form>
    {selecting && <ReferenceDialog label={d.destination} language={language} value={destination?.value ?? ""}
      fetchOptions={fetchOptions} onChoose={option => { setDestination(option); setSelecting(false); }}
      onClose={() => setSelecting(false)} />}
  </section>;
}
