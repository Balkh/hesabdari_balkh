import { useEffect, useId, useRef, useState } from "react";
import { Button } from "../components";
import { translations, type Language } from "../i18n/translations";
import { warehouseStockLabels } from "../i18n/warehouseStock";
import { ApiRequestError } from "../services/api";
import { getWarehouseTransfer, type WarehouseTransfer } from "../services/warehouseStockApi";
import { referenceDialogStyle, stackStyle, toolbarStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";

export function WarehouseTransferDetails({ warehouseId, productId, movementId, language, onClose }: {
  warehouseId: number; productId: number; movementId: number; language: Language; onClose: () => void;
}) {
  const d = warehouseStockLabels[language], t = translations[language];
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const [result, setResult] = useState<WarehouseTransfer | "denied" | "unavailable" | null>(null);
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    getWarehouseTransfer(warehouseId, productId, movementId, controller.signal).then(detail => {
      if (!controller.signal.aborted) setResult(detail);
    }).catch(error => {
      if (!controller.signal.aborted) {
        setResult(error instanceof ApiRequestError && [401, 403].includes(error.status) ? "denied" : "unavailable");
      }
    });
    return () => controller.abort();
  }, [warehouseId, productId, movementId]);

  function close() {
    dialog.current?.close();
    onClose();
  }

  return <dialog ref={dialog} className="warehouse-transfer-detail" style={referenceDialogStyle} aria-labelledby={heading}
    onCancel={event => { event.preventDefault(); close(); }}>
    <div style={stackStyle}>
      <div style={toolbarStyle}>
        <h3 id={heading}>{d.transferDetails}</h3>
        <Button variant="secondary" autoFocus onClick={close}>{d.closeDetails}</Button>
      </div>
      {result === null ? <p role="status">{t.loading}</p> : typeof result === "string" ? <p role="alert">{t[result]}</p> :
        <dl className="warehouse-transfer-summary">
          <div><dt>{d.source}</dt><dd><bdi>{language === "fa" ? result.source.name_fa || result.source.name : result.source.name}</bdi></dd></div>
          <div><dt>{d.destination}</dt><dd><bdi>{language === "fa" ? result.destination.name_fa || result.destination.name : result.destination.name}</bdi></dd></div>
          <div><dt>{d.transferredQuantity}</dt><dd><bdi>{number.format(result.quantity)}</bdi></dd></div>
          <div><dt>{d.day}</dt><dd><time dateTime={result.movement_date}><bdi>{displayDraftDate(result.movement_date, language)}</bdi></time></dd></div>
          <div className="warehouse-transfer-detail-wide"><dt>{d.transferRef}</dt><dd><bdi>{result.reference}</bdi></dd></div>
          {!!result.reason && <div className="warehouse-transfer-detail-wide"><dt>{d.transferReason}</dt><dd><bdi>{result.reason}</bdi></dd></div>}
        </dl>}
    </div>
  </dialog>;
}
