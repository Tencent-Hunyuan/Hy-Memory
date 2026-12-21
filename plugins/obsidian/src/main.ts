import { randomUUID } from "node:crypto";
import {
  App, Editor, getLanguage, ItemView, MarkdownRenderChild, MarkdownView,
  Modal, Notice, Plugin, setIcon, WorkspaceLeaf,
} from "obsidian";
import { MAX_NOTE, MAX_QUERY, MemHub, type Memory, type SaveState } from "./client";
import { button, element, errorText, MemoryPanel } from "./panel";
import { labels, type Labels, queryBlock, quote } from "./text";

const VIEW = "hy-memory-library";

// Insert after the last selected line, preserving text on both sides of the selection.
function insertBlock(editor: Editor, block: string) {
  const endOfSelection = editor.getCursor("to");
  const line = endOfSelection.ch === 0 && editor.somethingSelected()
    ? Math.max(0, endOfSelection.line - 1) : endOfSelection.line;
  const end = editor.getLine(line).length;
  const text = end ? block : block.slice(1);
  editor.replaceRange(text, { line, ch: end });
  editor.setCursor({ line: line + text.split("\n").length - 1, ch: 0 });
}

class LibraryView extends ItemView {
  panel?: MemoryPanel;
  constructor(leaf: WorkspaceLeaf, private readonly plugin: HyMemoryPlugin) {
    super(leaf);
    this.icon = "brain-circuit";
  }

  getViewType() { return VIEW; }
  getDisplayText() { return "Hy-Memory"; }

  async onOpen() {
    this.panel = this.plugin.panel(this.contentEl);
  }

  async onClose() {
    this.panel?.destroy();
    this.panel = undefined;
  }
}

class QueryCard extends MarkdownRenderChild {
  private panel?: MemoryPanel;
  constructor(el: HTMLElement, private readonly plugin: HyMemoryPlugin, private readonly query: string) {
    super(el);
  }
  onload() { this.panel = this.plugin.panel(this.containerEl, this.query); }
  onunload() { this.panel?.destroy(); }
}

class SaveDialog extends Modal {
  private readonly ctl = new AbortController();

  constructor(app: App, private readonly client: MemHub, private readonly t: Labels,
    private readonly value: string, private readonly done: () => void) {
    super(app);
  }

  onOpen() {
    const { t, client, contentEl } = this;
    this.titleEl.textContent = t.title;
    contentEl.classList.add("hm-dialog");
    const note = element(contentEl, "textarea", "hm-note");
    note.placeholder = t.content;
    note.setAttribute("aria-label", t.content);
    note.value = this.value;
    const counter = element(contentEl, "div", "hm-muted");
    element(contentEl, "p", "hm-warning", t.warning);
    const message = element(contentEl, "p", "hm-state");
    message.setAttribute("role", "status");
    const actions = element(contentEl, "div", "hm-actions");
    const cancel = button(actions, t.cancel, () => this.close());
    const confirm = button(actions, t.save, () => void submit(), "mod-cta");
    const signal = this.ctl.signal;
    let submitted: { id: string; text: string } | undefined;
    let receipt: SaveState | undefined;
    const validate = () => {
      const length = Array.from(note.value).length;
      counter.textContent = length.toLocaleString() + " / " + MAX_NOTE.toLocaleString();
      confirm.disabled = !note.value.trim() || length > MAX_NOTE;
      counter.classList.toggle("hm-over", length > MAX_NOTE);
    };
    note.addEventListener("input", () => {
      validate();
      message.textContent = "";
      confirm.textContent = t.save;
    });
    validate();
    note.focus();
    const submit = async () => {
      if (signal.aborted || confirm.disabled) return;
      const text = note.value;
      if (!submitted || submitted.text !== text) submitted = { id: randomUUID(), text };
      confirm.disabled = true;
      note.readOnly = true;
      cancel.textContent = t.close;
      message.textContent = receipt ? t.reading : t.writing;
      try {
        const next = receipt ? await client.status(submitted.id, signal) :
          await client.save(text, submitted.id, signal);
        if (signal.aborted) return;
        receipt = next;
        message.textContent = t.states[next];
        message.classList.toggle("hm-over", next === "failed");
        const finished = ["ready", "failed", "no_memories"].includes(next);
        confirm.hidden = finished;
        confirm.disabled = finished;
        confirm.textContent = t.check;
      } catch (err) {
        if (signal.aborted) return;
        message.textContent = errorText(t, err);
        confirm.disabled = false;
        confirm.textContent = t.retry;
        note.readOnly = !!receipt;
      }
    };
  }

  onClose() {
    this.ctl.abort();
    this.contentEl.replaceChildren();
    this.done();
  }
}

export default class HyMemoryPlugin extends Plugin {
  private readonly client = new MemHub();
  private readonly t = labels(getLanguage());
  private dialog?: SaveDialog;

  onload() {
    const t = this.t;
    this.registerView(VIEW, leaf => new LibraryView(leaf, this));
    this.addRibbonIcon("brain-circuit", t.open, () => void this.open());
    this.addCommand({ id: "open", name: t.open, callback: () => void this.open() });
    this.addCommand({ id: "add", name: t.add, callback: () => this.save("") });
    for (const action of ["search", "save"] as const) {
      this.addCommand({
        id: action + "-selection", name: action === "search" ? t.useSelection : t.saveSelection,
        editorCheckCallback: (checking, editor) => {
          if (!editor.somethingSelected()) return false;
          if (!checking) this.selection(action, editor);
          return true;
        },
      });
    }
    this.addCommand({
      id: "embed", name: t.embed,
      editorCallback: (editor) => {
        const query = editor.getSelection();
        if (Array.from(query).length > MAX_QUERY) return this.notice(t.limit);
        insertBlock(editor, queryBlock(query));
      },
    });
    this.registerEvent(this.app.workspace.on("editor-menu", (menu, editor) => {
      if (!editor.somethingSelected()) return;
      menu.addItem(item => item.setTitle(t.useSelection).setIcon("search")
        .onClick(() => this.selection("search", editor)));
      menu.addItem(item => item.setTitle(t.saveSelection).setIcon("brain-circuit")
        .onClick(() => this.selection("save", editor)));
    }));
    this.registerMarkdownCodeBlockProcessor("hy-memory", (source, el, ctx) => {
      // Notes are untrusted. A query stays inert until the reader asks to run it.
      ctx.addChild(new QueryCard(el, this, source.trim()));
    });
  }

  onunload() {
    this.dialog?.close();
  }

  private notice(text: string) { new Notice(text); }

  private selection(action: "search" | "save", editor: Editor) {
    const text = editor.getSelection();
    if (!text.trim()) return this.notice(this.t.noSelection);
    if (action === "save") this.save(text);
    else if (Array.from(text).length > MAX_QUERY) this.notice(this.t.limit);
    else void this.open(text.trim());
  }

  private save(text: string) {
    if (this.dialog) return;
    this.dialog = new SaveDialog(this.app, this.client, this.t, text, () => { this.dialog = undefined; });
    this.dialog.open();
  }

  private async open(query?: string) {
    const ws = this.app.workspace;
    const leaf = await ws.ensureSideLeaf(VIEW, "right", { active: true, reveal: true });
    if (query !== undefined && leaf.view instanceof LibraryView) leaf.view.panel?.setQuery(query);
  }

  private insert(memory: Memory) {
    const ws = this.app.workspace;
    // Resolve the editor at click time. A sidebar can outlive many closed notes.
    const view = ws.getActiveViewOfType(MarkdownView) ?? ws.getMostRecentLeaf()?.view;
    if (!(view instanceof MarkdownView) || !view.file || view.getMode() !== "source" ||
        !view.containerEl.isShown()) {
      return this.notice(this.t.noEditor);
    }
    const editor = view.editor;
    insertBlock(editor, quote(memory));
    editor.focus();
    this.notice(this.t.inserted + " · " + view.file.basename);
  }

  panel(root: HTMLElement, embedded?: string) {
    return new MemoryPanel(root, this.client, this.t, {
      icon: setIcon, notify: text => this.notice(text),
      insert: memory => this.insert(memory), save: () => this.save(""),
      open: query => void this.open(query),
    }, embedded);
  }
}
