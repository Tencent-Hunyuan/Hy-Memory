import { ClientError, MAX_QUERY, type MemHub, type Memory, type Results, type Scene, scenes } from "./client";
import type { Labels } from "./text";

export interface HostActions {
  icon(el: HTMLElement, name: string): void;
  notify(text: string): void;
  insert(memory: Memory): void;
  save(): void;
  open(query: string): void;
}

export function element<K extends keyof HTMLElementTagNameMap>(
  parent: HTMLElement, name: K, css: string, text?: string,
) {
  const node = parent.ownerDocument.createElement(name);
  node.className = css;
  if (text !== undefined) node.textContent = text;
  parent.append(node);
  return node;
}

export function button(parent: HTMLElement, label: string, action: () => void, css = "") {
  const node = element(parent, "button", "hm-button " + css, label);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

export function errorText(t: Labels, error: unknown) {
  return t.errors[error instanceof ClientError ? error.kind : "request"];
}

function help(parent: HTMLElement, t: Labels) {
  const anchor = element(parent, "a", "hm-help", t.setup);
  anchor.href = "https://github.com/Tencent-Hunyuan/Hy-Memory/blob/main/memhub/docs/INSTALLATION.md";
  anchor.target = "_blank";
  anchor.rel = "noopener noreferrer";
}

// One explicitly initiated search per panel. Cancelling a slow page must not
// replace a newer query, including after changing the scene or closing a note.
export class MemoryPanel {
  private search?: HTMLInputElement;
  private scene: Scene = "all";
  private results: HTMLElement;
  private controller?: AbortController;
  private lastQuery = "";
  private readonly perPage: number;
  private readonly tabs = new Map<Scene, HTMLButtonElement>();

  constructor(
    private readonly root: HTMLElement, private readonly client: MemHub,
    private readonly t: Labels, private readonly host: HostActions,
    private readonly embedded?: string,
  ) {
    this.perPage = embedded === undefined ? 12 : 5;
    root.replaceChildren();
    root.classList.add("hm-panel");
    root.classList.toggle("hm-inline", embedded !== undefined);
    const top = element(root, "div", "hm-bar");
    this.icon(top, "brain-circuit");
    element(top, "strong", "hm-name", "Hy-Memory");
    element(top, "span", "hm-local", t.local);
    if (embedded !== undefined) {
      this.tool(top, "panel-right-open", t.expand, () => host.open(embedded));
      if (embedded) element(root, "div", "hm-keyword", embedded);
    } else {
      this.tool(top, "eye-off", t.hide, () => this.hide());
      this.tool(top, "plus", t.add, host.save);
      const form = element(root, "form", "hm-form");
      const field = element(form, "input", "hm-search");
      field.type = "search";
      field.autocomplete = "off";
      field.spellcheck = false;
      field.placeholder = t.searchHint;
      field.setAttribute("aria-label", t.searchHint);
      this.search = field;
      const submit = element(form, "button", "hm-submit");
      submit.type = "submit";
      submit.setAttribute("aria-label", t.search);
      submit.title = t.search;
      this.icon(submit, "search");
      form.addEventListener("submit", (e) => { e.preventDefault(); void this.load(); });
      const tabs = element(root, "div", "hm-scenes");
      for (const scene of scenes) {
        const item = button(tabs, t[scene], () => {
          this.scene = scene;
          this.syncTabs();
          void this.load();
        });
        this.tabs.set(scene, item);
      }
      this.syncTabs();
    }
    this.results = element(root, "div", "hm-results");
    this.results.setAttribute("aria-live", "polite");
    this.welcome();
  }

  private icon(parent: HTMLElement, glyph: string) {
    const holder = element(parent, "span", "hm-icon");
    this.host.icon(holder, glyph);
  }

  private tool(parent: HTMLElement, glyph: string, label: string, action: () => void) {
    const btn = button(parent, "", action, "hm-tool");
    btn.title = label;
    btn.setAttribute("aria-label", label);
    this.icon(btn, glyph);
  }

  private syncTabs() {
    this.tabs.forEach((el, scene) => el.setAttribute("aria-pressed", String(scene === this.scene)));
  }

  private welcome() {
    const box = element(this.results, "div", "hm-message");
    if (this.embedded === undefined) {
      element(box, "strong", "", this.t.welcome);
      element(box, "p", "", this.t.intro);
    } else {
      element(box, "p", "", this.t.inlineHint);
    }
    button(box, this.embedded !== undefined ? this.t.show : this.t.browse, () => void this.load(), "mod-cta");
    if (this.embedded === undefined && !this.root.querySelector(".hm-consent")) {
      element(this.root, "p", "hm-consent", this.t.consent);
    }
  }

  private hide() {
    this.controller?.abort();
    this.results.replaceChildren();
    if (this.search) this.search.value = "";
    this.lastQuery = "";
    this.scene = "all";
    this.syncTabs();
    this.welcome();
  }

  setQuery(value: string) {
    if (this.search) {
      this.search.value = value.replace(/\s+/g, " ");
      this.scene = "all";
      this.syncTabs();
      void this.load();
    }
  }

  async load(offset = 0, windowId?: string) {
    this.controller?.abort();
    const ctl = this.controller = new AbortController();
    const query = (this.embedded ?? this.search?.value ?? "").trim();
    if (query !== this.lastQuery) {
      offset = 0;
      windowId = undefined;
    }
    this.lastQuery = query;
    this.results.replaceChildren();
    if (Array.from(query).length > MAX_QUERY) {
      element(this.results, "p", "hm-muted", this.t.limit);
      return;
    }
    element(this.results, "p", "hm-muted", this.t.loading);
    try {
      const page = await this.client.search({ query, scene: this.scene, offset, windowId }, ctl.signal, this.perPage);
      if (ctl.signal.aborted) return;
      this.draw(page);
    } catch (error) {
      if (ctl.signal.aborted) return;
      this.results.replaceChildren();
      const box = element(this.results, "div", "hm-message");
      element(box, "strong", "", error instanceof ClientError && error.kind === "offline" ? this.t.notReady : "MemHub");
      element(box, "p", "", errorText(this.t, error));
      button(box, this.t.retry, () => void this.load(offset, windowId), "mod-cta");
      help(box, this.t);
    }
  }

  private draw(page: Results) {
    const t = this.t;
    this.results.replaceChildren();
    if (page.reset) element(this.results, "p", "hm-muted", t.refreshed);
    const bar = element(this.results, "div", "hm-bar hm-summary");
    const first = page.offset + 1;
    const end = page.offset + page.memories.length;
    const range = page.memories.length ? first + "–" + end + " / " : "";
    element(bar, "span", "hm-count", range + page.total + " " + t.resultCount);
    if (this.embedded !== undefined) this.tool(bar, "eye-off", t.hide, () => this.hide());
    this.tool(bar, "refresh-cw", t.reload, () => void this.load());
    if (!page.memories.length) {
      const box = element(this.results, "div", "hm-message");
      element(box, "strong", "", t.empty);
      element(box, "p", "", t.emptyHelp);
    }
    for (const memory of page.memories) this.card(memory);
    if (page.offset > 0 || (end < page.total && page.memories.length)) {
      const nav = element(this.results, "div", "hm-pager");
      const prev = button(nav, t.previous, () => void this.load(Math.max(0, page.offset - this.perPage), page.windowId));
      prev.disabled = page.offset === 0;
      const next = button(nav, t.next, () => void this.load(end, page.windowId));
      next.disabled = end >= page.total || !page.memories.length;
    }
  }

  private card(m: Memory) {
    const card = element(this.results, "article", "hm-card");
    const bar = element(card, "div", "hm-bar hm-meta");
    const scene = m.scene ?? "chat";
    element(bar, "span", "hm-chip hm-" + scene, this.t[scene]);
    if (m.source) element(bar, "span", "hm-source", m.source);
    const seconds = m.updated_at ?? m.memory_at ?? m.gmt_created;
    if (seconds && Number.isFinite(new Date(seconds * 1000).getTime())) {
      const date = new Date(seconds * 1000);
      element(bar, "time", "hm-date", date.toLocaleDateString()).dateTime = date.toISOString();
    }
    const text = element(card, "div", "hm-content", m.content);
    if (m.content.length > 225 || m.content.split("\n").length > 5) {
      text.classList.add("hm-folded");
      const toggle = button(card, this.t.more, () => {
        const folded = text.classList.toggle("hm-folded");
        toggle.textContent = folded ? this.t.more : this.t.less;
        toggle.setAttribute("aria-expanded", String(!folded));
      }, "hm-small");
      toggle.setAttribute("aria-expanded", "false");
    }
    if (m.tags.length) element(card, "div", "hm-tags", m.tags.slice(0, 4).map(x => "#" + x).join("  "));
    const actions = element(card, "div", "hm-actions");
    button(actions, this.t.copy, () => {
      const clipboard = card.ownerDocument.defaultView?.navigator.clipboard;
      if (!clipboard) return this.host.notify(this.t.noCopy);
      void clipboard.writeText(m.content)
        .then(() => this.host.notify(this.t.copied), () => this.host.notify(this.t.noCopy));
    }, "hm-small");
    if (this.embedded === undefined) {
      button(actions, this.t.insert, () => this.host.insert(m), "hm-small hm-insert");
    }
  }

  destroy() {
    this.controller?.abort();
    this.root.replaceChildren();
    this.root.classList.remove("hm-panel", "hm-inline");
  }
}
