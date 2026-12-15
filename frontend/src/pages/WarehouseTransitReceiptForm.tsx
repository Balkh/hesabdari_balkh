import { useEffect, useId, useRef, useState } from "react";
import { Button } from "../components";
import { translations, type Language } from "../i18n/translations";
import { warehouseTransitLabels } from "../i18n/warehouseTransit";
import { ApiRequestError } from "../services/api";
import { postWarehouseTransitReceipt, type PostedTransitReceipt, type TransitLot } from "../services/warehouseStockApi";
import { actionsStyle, fieldStyle, gridStyle, referenceDialogStyle, stackStyle } from "../theme/sharedStyles";
import { displayDraftDate, normalizeDraftDigits } from "./draftForm";

type Notice = "denied" | "receiptPeriod" | "receiptUnavailable" | "receiptUncertain";

export function WarehouseTransitReceiptForm({ warehouseId, lot, language, onClose, onSaved }: {
  warehouseId: number; lot: TransitLot; language: Language; onClose: () => void;
  onSaved: (receipt: PostedTransitReceipt) => void;
}) {
  const d = warehouseTransitLabels[language], t = translations[language];
  const heading = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const pending = useRef<AbortController | null>(null);
  const attempt = useRef<{ quantity: number; date: string; key: string } | null>(null);
  const [quantity, setQuantity] = useState("");
  const [date, setDate] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const count = /^\d{1,10}$/.test(quantity) ? Number(quantity) : 0;
  const valid = count > 0 && count <= lot.original_quantity && !!date && date >= lot.ownership_date;
  const locked = busy || notice === "receiptUncertain";
  const name = language === "fa" ? lot.name_fa || lot.name : lot.name;
  const unit = language === "fa" ? lot.unit_fa || lot.unit : lot.unit;

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => {
      pending.current?.abort();
      element?.close();
    };
  }, []);

  function close() {
    if (!pending.current) {
      dialog.current?.close();
      onClose();
    }
  }

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending.current || !valid) return;
    const previous = attempt.current;
    const key = previous?.quantity === count && previous.date === date ? previous.key : crypto.randomUUID();
    attempt.current = { quantity: count, date, key };
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setNotice(null);
    try {
      const receipt = await postWarehouseTransitReceipt(warehouseId, lot.id, { quantity: count, receipt_date: date }, key, controller.signal);
      if (!controller.signal.aborted) {
        dialog.current?.close();
        onSaved(receipt);
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiRequestError) {
        if ([401, 403].includes(error.status)) { setNotice("denied"); return; }
        if (error.code === "transit_receipt_period") { setNotice("receiptPeriod"); return; }
        if ([400, 409].includes(error.status)) { setNotice("receiptUnavailable"); return; }
      }
      setNotice("receiptUncertain");
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <dialog ref={dialog} className="warehouse-transit-receipt-form" style={referenceDialogStyle} aria-labelledby={heading}
    onCancel={event => { event.preventDefault(); close(); }}>
    <form style={stackStyle} onSubmit={submit}>
      <h3 id={heading}>{d.receive}</h3>
      <div><strong><bdi>{name}</bdi></strong> · <bdi>{lot.code}</bdi></div>
      <div style={gridStyle}>
        <label>{d.receiveQuantity} <bdi>{unit}</bdi><input autoFocus name="transit_receive_quantity" style={fieldStyle}
          dir="ltr" inputMode="numeric" required maxLength={10} value={quantity} disabled={locked}
          onChange={event => setQuantity(normalizeDraftDigits(event.target.value))} /></label>
        <label>{d.receiptDate}<input name="transit_receive_date" type="date" style={fieldStyle} dir="ltr" required
          min={lot.ownership_date} value={date} disabled={locked} onChange={event => setDate(event.target.value)} />
          {language === "fa" && date && <small><bdi>{displayDraftDate(date, language)}</bdi></small>}</label>
      </div>
      {(notice || count > lot.original_quantity) && <p role="alert">
        {notice === "denied" ? t.denied : d[notice ?? "receiptUnavailable"]}
      </p>}
      <div style={actionsStyle}>
        <Button type="submit" disabled={busy || !valid}>{notice === "receiptUncertain" ? t.retry : d.confirmReceive}</Button>
        <Button type="button" variant="secondary" disabled={busy} onClick={close}>{t.cancel}</Button>
      </div>
    </form>
  </dialog>;
}
