import { useRef, useState } from "react";
import type { MouseEvent, ReactNode } from "react";
import { Link, NavLink } from "react-router-dom";
import { Button } from "../components";
import { translations, type Language } from "../i18n/translations";

export type WorkspaceLink = { path: string; label: string };
export type WorkspaceSection = { label?: string; links: WorkspaceLink[] };

export function Brand({ language }: { language: Language }) {
  return <div className="brand">
    <span className="brand-mark" aria-hidden="true"><i /><i /><i /><i /></span>
    <span>{translations[language].title}</span>
  </div>;
}

export function WorkspaceFrame({ language, username, sections, languageControl, onCheck, onSignOut, children }: {
  language: Language; username: string; sections: WorkspaceSection[]; languageControl: ReactNode;
  onCheck: () => void; onSignOut: () => void; children: ReactNode;
}) {
  const t = translations[language];
  const [menuOpen, setMenuOpen] = useState(false);
  const menuButton = useRef<HTMLButtonElement>(null);
  const content = useRef<HTMLDivElement>(null);

  function followLink(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    setMenuOpen(false);
    content.current?.focus();
  }

  return <div className="workspace-frame">
    <a className="skip-link" href="#workspace-content" onClick={event => {
      event.preventDefault(); content.current?.focus();
    }}>{t.skipToContent}</a>
    <aside className="workspace-rail">
      <div className="rail-header">
        <Brand language={language} />
        <Button ref={menuButton} className="rail-toggle" variant="secondary" aria-expanded={menuOpen}
          aria-controls="workspace-navigation" onClick={() => setMenuOpen(open => !open)}>{t.menu}</Button>
      </div>
      <nav className="rail-navigation" id="workspace-navigation" data-open={menuOpen} aria-label={t.navigation}
        onKeyDown={event => {
          if (event.key === "Escape" && menuOpen) { setMenuOpen(false); menuButton.current?.focus(); }
        }}>
        {sections.filter(section => section.links.length > 0).map(section => <div key={section.label ?? "home"} className="rail-section">
          {section.label && <p>{section.label}</p>}
          <ul>{section.links.map(link => <li key={link.path}>
            <NavLink to={link.path} end onClick={followLink}>{link.label}</NavLink>
          </li>)}</ul>
        </div>)}
      </nav>
    </aside>
    <div className="workspace-body">
      <header className="workspace-bar">
        <div className="workspace-user"><span>{t.signedIn}</span><bdi>{username}</bdi></div>
        <div className="workspace-utilities">
          {languageControl}
          <Button variant="secondary" onClick={onCheck}>{t.retry}</Button>
          <Button variant="secondary" onClick={onSignOut}>{t.logout}</Button>
        </div>
      </header>
      <div ref={content} className="workspace-content" id="workspace-content" tabIndex={-1}>{children}</div>
    </div>
  </div>;
}

export function WorkspaceHome({ language, links }: { language: Language; links: WorkspaceLink[] }) {
  const t = translations[language];
  return <div className="workspace-home">
    <section className="workspace-banner architectural-surface">
      <div><h2>{t.welcome}</h2><p>{t.subtitle}</p></div>
    </section>
    <div className="workspace-shortcuts">
      {links.map(link => <Link key={link.path} to={link.path}>{link.label}</Link>)}
    </div>
  </div>;
}
