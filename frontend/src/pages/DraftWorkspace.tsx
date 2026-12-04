import { useEffect, useRef, useState } from "react";
import { ApiRequestError } from "../services/api";
import {
  completeDraftForm, editDraftDocument, getDraftDocument, getDraftDocuments,
  getDraftForm, getDraftForms, getSubmittedSales, saveDraftForm, submitSaleDraft,
} from "../services/draftApi";
import type { DraftDomain, DraftDocument, SavedForm } from "../services/draftApi";
import { translations, type Language } from "../i18n/translations";
import { draftLabels } from "../i18n/drafts";
import { Button, Card } from "../components";
import { actionsStyle, cellStyle, fieldStyle, helpStyle, noWrapStyle, noticeStyle, stackStyle, tableScrollStyle, tableStyle, toolbarStyle } from "../theme/sharedStyles";
import type { Access } from "./CatalogPage";
import { DraftEditor } from "./DraftEditor";
import { displayDraftDate, draftChanges, draftIsComplete, draftPayload, readDraftValues } from "./draftForm";
import type { DraftValues } from "./draftForm";

const size = 25;
const denied = (error: unknown) => error instanceof ApiRequestError && [401, 403].includes(error.status);
type Payload = ReturnType<typeof draftPayload>;
type Loaded =
  | { kind: "forms"; value: Awaited<ReturnType<typeof getDraftForms>> }
  | { kind: "documents" | "submitted"; value: Awaited<ReturnType<typeof getDraftDocuments>> };
type Editor =
  | { kind: "form"; saved?: Pick<SavedForm, "id" | "revision" | "can_edit" | "can_complete" | "references">; values: DraftValues; baseline: Payload }
  | { kind: "document"; document: DraftDocument; values: DraftValues | null; baseline: Payload };
type Notice = "saved" | "completed" | "edited" | "submittedSuccess" | "invalid" | "conflict" | "denied" | "unavailable" | "uncertain" | "noChange";

export function DraftRoute({ domain, language, access }: { domain: DraftDomain; language: Language; access: Access }) {
  const t = translations[language], d = draftLabels[language];
  if (access.state === "allowed") return <DraftWorkspace domain={domain} language={language} onDenied={access.block} />;
  return <Card><h2>{d[domain]}</h2>
    <p role={access.state === "checking" ? "status" : "alert"}>{
      access.state === "checking" ? t.loading : access.state === "denied" ? t.denied : t.unavailable
    }</p>
    <Button variant="secondary" disabled={access.state === "checking"} onClick={access.refresh}>{t.retry}</Button>
  </Card>;
}

function DraftWorkspace({ domain, language, onDenied }: { domain: DraftDomain; language: Language; onDenied: () => void }) {
  const t = translations[language], d = draftLabels[language];
  const [tab, setTab] = useState<Loaded["kind"]>("forms");
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [list, setList] = useState<Loaded | "error" | null>(null);
  const [editor, setEditor] = useState<Editor | "loading" | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState(false);
  const detailRequest = useRef<AbortController>(null);
  const mutationRequest = useRef<AbortController>(null);
  const retry = useRef<{ signature: string; key: string } | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => () => { detailRequest.current?.abort(); mutationRequest.current?.abort(); }, []);
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    if (tab === "forms") {
      getDraftForms(domain, { page, page_size: size }, signal).then(value => {
        if (!signal.aborted) setList({ kind: "forms", value });
      }).catch(onListError);
    } else {
      const filters = { page, page_size: size, q: query };
      const request = tab === "submitted" ? getSubmittedSales(filters, signal) : getDraftDocuments(domain, filters, signal);
      request.then(value => {
        if (!signal.aborted) setList({ kind: tab, value });
      }).catch(onListError);
    }
    function onListError(error: unknown) {
      if (signal.aborted) return;
      setEditor(null);
      detailRequest.current?.abort();
      setList("error");
      if (denied(error)) onDenied();
    }
    return () => controller.abort();
  }, [domain, tab, page, query, refresh, onDenied]);

  const panel = editor && editor !== "loading" ? editor : null;
  const editorIdentity = panel?.kind === "document" ? "document" + panel.document.id : panel?.kind;
  useEffect(() => { if (editorIdentity) heading.current?.focus(); }, [editorIdentity]);

  function refreshList() {
    setList(null);
    setRefresh(version => version + 1);
  }
  function selectTab(next: Loaded["kind"]) {
    setTab(next); setPage(1); setQuery(""); setSearch(""); refreshList();
  }
  function formPanel(saved: SavedForm): Editor {
    const values = readDraftValues(domain, saved.form);
    return { kind: "form", saved, values, baseline: draftPayload(domain, values) };
  }
  function documentPanel(document: DraftDocument): Editor {
    const fields = document.edit_fields ?? document.review_fields;
    const values = fields ? readDraftValues(domain, fields) : null;
    return { kind: "document", document, values, baseline: values ? draftPayload(domain, values, true) : null };
  }

  async function open(kind: "form" | "document", id: number) {
    if (mutationRequest.current) return;
    detailRequest.current?.abort();
    const controller = new AbortController();
    detailRequest.current = controller;
    setEditor("loading");
    setNotice(null);
    try {
      let next: Editor;
      if (kind === "form") {
        const result = await getDraftForm(domain, id, controller.signal);
        next = result.draft_id
          ? documentPanel(await getDraftDocument(domain, result.draft_id, controller.signal)) : formPanel(result);
      } else next = documentPanel(await getDraftDocument(domain, id, controller.signal));
      if (!controller.signal.aborted) setEditor(next);
    } catch (error) {
      if (!controller.signal.aborted) { setEditor(null); setNotice(denied(error) ? "denied" : "unavailable"); }
    }
  }
  function closeEditor() {
    detailRequest.current?.abort();
    setEditor(null);
  }

  const payload = panel?.values ? draftPayload(domain, panel.values, panel.kind === "document") : null;
  const dirty = JSON.stringify(panel?.baseline) !== JSON.stringify(payload);
  const ready = payload !== null && draftIsComplete(domain, payload);

  async function mutate(signature: string, action: (key: string, signal: AbortSignal) => Promise<void>) {
    if (mutationRequest.current) return;
    const controller = new AbortController();
    mutationRequest.current = controller;
    const key = retry.current?.signature === signature ? retry.current.key : crypto.randomUUID();
    retry.current = { signature, key };
    setBusy(true);
    setNotice(null);
    try {
      await action(key, controller.signal);
      retry.current = null;
    } catch (error) {
      if (controller.signal.aborted) return;
      if (denied(error)) { closeEditor(); setNotice("denied"); refreshList(); }
      else if (error instanceof ApiRequestError && error.status === 400) setNotice("invalid");
      else if (error instanceof ApiRequestError && error.status === 409) setNotice("conflict");
      else setNotice("uncertain");
    } finally {
      mutationRequest.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  function save() {
    if (!panel || !payload) { setNotice("invalid"); return; }
    if (panel.kind === "form") {
      const saved = panel.saved;
      if (saved && !dirty) { setNotice("noChange"); return; }
      void mutate(JSON.stringify(["form", saved?.id, saved?.revision, payload]), async (key, signal) => {
        const result = await saveDraftForm(domain, payload, saved, key, signal);
        if (signal.aborted) return;
        setEditor({ ...panel, saved: {
          ...result, can_edit: saved?.can_edit ?? false, can_complete: false, references: saved?.references ?? {},
        }, baseline: payload });
        setNotice("saved");
        refreshList();
        try {
          const latest = await getDraftForm(domain, result.id, signal);
          if (!signal.aborted) setEditor(formPanel(latest));
        } catch (error) {
          if (!signal.aborted && denied(error)) { closeEditor(); setNotice("denied"); }
        }
      });
      return;
    }
    if (!panel.document.edit_fields || !ready || !panel.baseline) { setNotice("invalid"); return; }
    const changes = draftChanges(domain, panel.baseline, payload);
    if (!Object.keys(changes).length) { setNotice("noChange"); return; }
    const id = panel.document.id;
    void mutate(JSON.stringify(["document", id, changes]), async (key, signal) => {
      await editDraftDocument(domain, id, changes, key, signal);
      if (signal.aborted) return;
      setEditor({ kind: "document", document: panel.document, values: null, baseline: null });
      setNotice("edited");
      refreshList();
      try {
        const latest = await getDraftDocument(domain, id, signal);
        if (!signal.aborted) setEditor(documentPanel(latest));
      } catch (error) {
        if (!signal.aborted && denied(error)) { closeEditor(); setNotice("denied"); }
      }
    });
  }

  function complete() {
    if (panel?.kind !== "form" || !panel.saved || !panel.saved.can_complete || dirty || !ready) return;
    const { id, revision } = panel.saved;
    void mutate(JSON.stringify(["complete", id, revision]), async (key, signal) => {
      const documentId = await completeDraftForm(domain, id, revision, key, signal);
      if (signal.aborted) return;
      closeEditor();
      selectTab("documents");
      setNotice("completed");
      try {
        const result = await getDraftDocument(domain, documentId, signal);
        if (!signal.aborted) setEditor(documentPanel(result));
      } catch { /* The documents list remains available after successful creation. */ }
    });
  }

  function submitForReview() {
    if (panel?.kind !== "document" || domain !== "sales" || dirty || !ready) return;
    const { id, review_version: version } = panel.document;
    if (!version) return;
    void mutate(JSON.stringify(["review", id, version]), async (key, signal) => {
      await submitSaleDraft(id, version, key, signal);
      if (signal.aborted) return;
      closeEditor();
      selectTab("submitted");
      setNotice("submittedSuccess");
      try {
        const result = await getDraftDocument("sales", id, signal);
        if (!signal.aborted) setEditor(documentPanel(result));
      } catch { /* The submitted list remains available after successful submission. */ }
    });
  }

  function updateEditor(values: DraftValues) {
    setEditor(current => current && current !== "loading" ? { ...current, values } : current);
  }

  const canSave = panel?.kind === "form" ? panel.saved?.can_edit ?? true : !!panel?.document.edit_fields && !!panel.values;
  const noticeText = notice === "denied" ? t.denied : notice === "unavailable" ? t.unavailable :
    notice === "uncertain" ? t.partyUncertain : notice === "noChange" ? t.partyNoChange : notice && d[notice];
  const success = notice === "saved" || notice === "completed" || notice === "edited" ||
    notice === "submittedSuccess" || notice === "noChange";
  const document = panel?.kind === "document" ? panel.document : undefined;
  const saved = panel?.kind === "form" ? panel.saved : undefined;

  return <div style={stackStyle}>
    <Card>
      <div style={toolbarStyle}><h2>{d[domain]}</h2>
        {list && list !== "error" && list.kind === "forms" && list.value.can_create &&
          <Button disabled={busy} onClick={() => {
            closeEditor(); setNotice(null); setEditor({ kind: "form", values: { header: {}, lines: [] }, baseline: null });
          }}>{d.newForm}</Button>}
      </div>
      <div style={actionsStyle}>
        <Button variant={tab === "forms" ? "primary" : "secondary"} aria-pressed={tab === "forms"}
          disabled={busy} onClick={() => selectTab("forms")}>{d.forms}</Button>
        <Button variant={tab === "documents" ? "primary" : "secondary"} aria-pressed={tab === "documents"}
          disabled={busy} onClick={() => selectTab("documents")}>{d.documents}</Button>
        {domain === "sales" && <Button variant={tab === "submitted" ? "primary" : "secondary"} aria-pressed={tab === "submitted"}
          disabled={busy} onClick={() => selectTab("submitted")}>{d.submitted}</Button>}
        <Button variant="secondary" disabled={busy} onClick={refreshList}>{t.refresh}</Button>
      </div>
      {tab !== "forms" && <form style={actionsStyle} onSubmit={event => {
        event.preventDefault(); setQuery(search.trim()); setPage(1); refreshList();
      }}>
        <label>{d.searchNumber}<input style={fieldStyle} value={search} maxLength={200} dir="auto"
          onChange={event => setSearch(event.target.value)} /></label>
        <Button type="submit" disabled={busy}>{t.search}</Button>
      </form>}
      {noticeText && <p role={success ? "status" : "alert"} style={noticeStyle(success ? "success" : "danger")}>{noticeText}</p>}
      {list === null ? <p role="status">{t.loading}</p> : list === "error" ? <p role="alert">{t.unavailable}</p> :
        <>
          {list.value.results.length === 0 ? <p>{t.empty}</p> : <div style={tableScrollStyle}><table style={tableStyle}>
            <thead><tr>{(list.kind === "forms" ? [d.form, d.updated, t.status, t.details] :
              [t.number, language === "fa" ? d.jalaliDate : t.dateGregorian, t.currency, t.details])
              .map(label => <th key={label} style={cellStyle} scope="col">{label}</th>)}</tr></thead>
            <tbody>{list.kind === "forms" ? list.value.results.map(row => <tr key={row.id}>
              <td style={cellStyle}><bdi>#{row.id}</bdi></td>
              <td style={cellStyle}><bdi>{displayDraftDate(row.updated_at, language)}</bdi></td>
              <td style={cellStyle}>{row.completed_at ? d.converted : d.pending}</td>
              <td style={cellStyle}><Button variant="secondary" style={noWrapStyle} disabled={busy} onClick={() => void open("form", row.id)}
                aria-label={d.openForm + " " + row.id}>{d.openForm}</Button></td>
            </tr>) : list.value.results.map(row => <tr key={row.id}>
              <td style={cellStyle}><bdi style={noWrapStyle}>{row.document_number}</bdi></td>
              <td style={cellStyle}><bdi>{displayDraftDate(row.document_date, language)}</bdi></td>
              <td style={cellStyle}><bdi>{row.currency_code}</bdi></td>
              <td style={cellStyle}><Button variant="secondary" style={noWrapStyle} disabled={busy} onClick={() => void open("document", row.id)}
                aria-label={d.openDocument + " " + row.document_number}>{d.openDocument}</Button></td>
            </tr>)}</tbody>
          </table></div>}
          {list.value.count > size && <div style={actionsStyle}>
            <Button variant="secondary" disabled={busy || page <= 1} onClick={() => { setPage(page - 1); setList(null); }}>{t.previous}</Button>
            <bdi>{page}</bdi>
            <Button variant="secondary" disabled={busy || page >= 100000 || page * size >= list.value.count}
              onClick={() => { setPage(page + 1); setList(null); }}>{t.next}</Button>
          </div>}
        </>}
    </Card>
    {editor === "loading" && <Card><p role="status">{t.loading}</p></Card>}
    {panel && <Card>
      <div style={toolbarStyle}>
        <h3 ref={heading} tabIndex={-1}>{document ? <bdi>{document.document_number}</bdi> : saved ? d.form + " #" + saved.id : d.newForm}</h3>
        <div style={actionsStyle}>
          {(document || saved) && <Button variant="secondary" disabled={busy} onClick={() => {
            if (document) void open("document", document.id);
            else if (saved) void open("form", saved.id);
          }}>{d.reload}</Button>}
          <Button variant="secondary" disabled={busy} onClick={closeEditor}>{t.cancel}</Button>
        </div>
      </div>
      {document && <p>{document.status === "SUBMITTED" ? d.submitted : t.draft} ·
        <bdi>{displayDraftDate(document.document_date, language)}</bdi> · <bdi>{document.currency_code}</bdi></p>}
      {panel.values && <DraftEditor domain={domain} language={language} values={panel.values} onChange={updateEditor}
        onSave={save} saveLabel={panel.kind === "form" ? d.saveForm : d.saveDocument} canSave={canSave} busy={busy}
        references={saved?.references ?? document?.references}
        extraActions={<>
          {saved?.can_complete && <Button type="button" variant="secondary" disabled={busy || dirty || !ready}
            onClick={complete}>{d.completeForm}</Button>}
          {document?.review_version && <Button type="button" variant="secondary" disabled={busy || dirty || !ready}
            onClick={submitForReview}>{d.submitSale}</Button>}
        </>} />}
      {panel.kind === "form" && canSave && (!saved || (saved.can_complete && (dirty || !ready))) &&
        <p style={helpStyle}>{d.saveBeforeComplete}</p>}
    </Card>}
  </div>;
}
