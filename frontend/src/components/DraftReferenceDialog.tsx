import { useCallback, useEffect, useId, useRef, useState } from "react";
import { translations, type Language } from "../i18n/translations";
import { draftLabels } from "../i18n/drafts";
import { getDraftReferences, type DraftDomain, type ReferenceKind, type ReferenceOption } from "../services/draftApi";
import { actionsStyle, fieldStyle, referenceDialogStyle, stackStyle, toolbarStyle } from "../theme/sharedStyles";
import { Button } from "./Button";

const size = 25;
export type ReferenceQuery = { page: number; page_size: number; q?: string };
type PickerProps = {
  label: string; language: Language; value: string;
  onChoose: (option: ReferenceOption | null) => void; onClose: () => void;
};

export function draftReferenceName(option: ReferenceOption, language: Language) {
  return [option.code, language === "fa" ? option.name_fa || option.name : option.name].filter(Boolean).join(" · ");
}

export function DraftReferenceDialog({ domain, kind, ...picker }: PickerProps & { domain: DraftDomain; kind: ReferenceKind }) {
  const fetchOptions = useCallback((query: ReferenceQuery, signal: AbortSignal) =>
    getDraftReferences(domain, kind, query, signal), [domain, kind]);
  return <ReferenceDialog {...picker} fetchOptions={fetchOptions} />;
}

export function ReferenceDialog({ label, language, value, onChoose, onClose, fetchOptions }: PickerProps & {
  fetchOptions: (query: ReferenceQuery, signal: AbortSignal) => Promise<{ count: number; results: ReferenceOption[] }>;
}) {
  const t = translations[language], d = draftLabels[language];
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState({ page: 1, page_size: size, q: "" });
  const [load, setLoad] = useState<{ count: number; results: ReferenceOption[] } | "error" | null>(null);

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    fetchOptions(query, controller.signal).then(rows => {
      if (!controller.signal.aborted) setLoad(rows);
    }).catch(() => { if (!controller.signal.aborted) setLoad("error"); });
    return () => controller.abort();
  }, [fetchOptions, query]);

  function loadPage(page: number, q = query.q) {
    setLoad(null);
    setQuery({ page, page_size: size, q });
  }

  return <dialog ref={dialog} style={referenceDialogStyle} aria-labelledby={heading}
    onCancel={event => { event.preventDefault(); onClose(); }}>
    <div style={stackStyle}>
      <div style={toolbarStyle}><h3 id={heading}>{label}</h3><Button variant="secondary" onClick={onClose}>{t.cancel}</Button></div>
      <form style={actionsStyle} onSubmit={event => { event.preventDefault(); loadPage(1, search.trim()); }}>
        <label>{t.search}<input autoFocus style={fieldStyle} maxLength={200} value={search} dir="auto"
          onChange={event => setSearch(event.target.value)} /></label>
        <Button type="submit">{t.search}</Button>
      </form>
      {value && <Button variant="secondary" onClick={() => onChoose(null)}>{d.clearSelection}</Button>}
      {load === null ? <p role="status">{t.loading}</p> : load === "error" ?
        <><p role="alert">{d.referenceError}</p><Button variant="secondary" onClick={() => loadPage(query.page)}>{t.retry}</Button></> :
        <>
          {load.results.length === 0 && <p>{t.empty}</p>}
          {load.results.map(option => <Button key={option.value} variant="secondary" onClick={() => onChoose(option)}>
            <bdi>{draftReferenceName(option, language)}</bdi>
          </Button>)}
          <div style={actionsStyle}>
            <Button variant="secondary" disabled={query.page === 1} onClick={() => loadPage(query.page - 1)}>{t.previous}</Button>
            <Button variant="secondary" disabled={query.page * size >= load.count} onClick={() => loadPage(query.page + 1)}>{t.next}</Button>
          </div>
        </>}
    </div>
  </dialog>;
}
