import type { Failure, Memory, SaveState } from "./client";

const en = {
  open: "Open memory sidebar", hide: "Hide memories", add: "Save a memory",
  useSelection: "Search for selected text", saveSelection: "Save selection to MemHub",
  embed: "Insert an embedded memory search", show: "Load memories", search: "Search",
  reload: "Refresh", next: "Next", previous: "Previous",
  searchHint: "Search local memories", browse: "Browse local memories", setup: "Setup instructions",
  welcome: "Your memories, next to your notes",
  intro: "Open MemHub on this computer, then load your memory library. This plugin never scans your vault.",
  consent: "Only your query is sent to the local MemHub runtime. Notes are not uploaded automatically.",
  expand: "Open this search in the sidebar",
  inlineHint: "Load on demand. Results are not saved in this note.",
  loading: "Loading from MemHub…", empty: "No matching memories", emptyHelp: "Try a shorter phrase or another category.",
  all: "All", chat: "Chat", working: "Work", coding: "Code",
  more: "Show full memory", less: "Collapse", copy: "Copy", insert: "Quote in note", copied: "Copied",
  inserted: "Inserted a quote", noEditor: "Open a Markdown note in editing mode, then try again.",
  noCopy: "Could not access the clipboard.", noSelection: "Select some text in a Markdown note first.",
  refreshed: "The search window expired. Showing the first page again.",
  title: "Save to MemHub", cancel: "Cancel", close: "Close", retry: "Retry", save: "Confirm and save",
  content: "Memory text", warning: "Check for secrets first. MemHub will share this memory with authorized apps and may process it using your configured model.",
  writing: "Submitting…", check: "Check status", reading: "Checking…",
  local: "Local",
  limit: "Search supports up to 512 characters. A memory can contain up to 12,000 characters.",
  resultCount: "Results", notReady: "MemHub is not connected",
  states: {
    ready: "Memory saved.", pending: "Accepted and queued for processing.",
    running: "MemHub is organizing this memory.", waiting_for_model: "Queued. Set up a model in MemHub.",
    waiting_for_permission: "Queued. Check permissions in MemHub.",
    no_memories: "Processed, but no memory was created.", failed: "Processing failed. Check the task in MemHub.",
  } satisfies Record<SaveState, string>,
  errors: {
    offline: "MemHub is not running. Open the desktop app or run memhub start.",
    access: "Local authorization is unavailable. Check MemHub and its runtime permissions.",
    timeout: "MemHub took too long. Retrying a save with unchanged text reuses the same request.",
    receipt: "The receipt is unavailable. Check the sidebar before saving again.",
    unsupported: "This operation is unavailable. Check your MemHub version.",
    invalid: "Could not verify the local MemHub service or its response.",
    request: "MemHub could not complete this request. Check its status and try again.",
    size: "The request or response is too large. Try a shorter search or selection.",
  } satisfies Record<Failure, string>,
};

const zh: typeof en = {
  open: "打开记忆侧栏", hide: "隐藏记忆", add: "新建记忆",
  useSelection: "用所选文字搜索记忆", saveSelection: "将选中文字保存到 MemHub",
  embed: "插入记忆查询卡片", show: "加载记忆", search: "搜索",  reload: "刷新",
  next: "下一页", previous: "上一页", searchHint: "搜索本机记忆", browse: "浏览本机记忆", setup: "查看安装说明",
  welcome: "在笔记旁查看记忆", intro: "先启动这台电脑上的 MemHub，再加载记忆库。插件不会扫描笔记库。",
  consent: "仅向本机 MemHub 发送查询内容，不会自动上传笔记。",
  expand: "在侧栏打开此查询", inlineHint: "点击后加载，结果不会写进笔记。",
  loading: "正在读取 MemHub…", empty: "没有找到匹配的记忆", emptyHelp: "试试缩短关键词，或切换分类。",
  all: "全部", chat: "聊天", working: "工作", coding: "代码",
  more: "展开全文", less: "收起", copy: "复制", insert: "引用到笔记", copied: "已复制",
  inserted: "已插入引用", noEditor: "请先在编辑模式下打开一篇 Markdown 笔记。",
  noCopy: "暂时无法使用剪贴板。", noSelection: "请先在笔记中选中文字。",
  refreshed: "检索已过期，已重新显示第一页。",
  title: "保存到 MemHub", cancel: "取消", close: "关闭", retry: "重试", save: "确认保存",
  content: "记忆内容", warning: "请先检查是否含有敏感信息。MemHub 会将这条记忆共享给已获授权的应用，并可能使用你配置的模型处理。",
  writing: "正在提交…", check: "查看处理进度", reading: "正在检查…",
  local: "本机",
  limit: "搜索上限 512 字，每条记忆上限 12,000 字。",
  resultCount: "条记忆", notReady: "未连接到 MemHub",
  states: {
    ready: "记忆已保存。", pending: "已接收，等待处理。",
    running: "MemHub 正在整理这条记忆。", waiting_for_model: "已接收，请在 MemHub 中配置模型。",
    waiting_for_permission: "已接收，请在 MemHub 中检查授权。",
    no_memories: "处理完成，没有生成新的记忆。", failed: "处理失败，请在 MemHub 中查看任务。",
  },
  errors: {
    offline: "MemHub 尚未运行。请打开桌面应用，或在终端运行 memhub start。",
    access: "本机授权不可用，请检查 MemHub 及运行目录的权限。",
    timeout: "MemHub 响应超时。原文不变时，重试保存会复用同一次请求。",
    receipt: "暂时查不到这次保存的回执。请先在侧栏搜索确认，避免重复提交。",
    unsupported: "当前操作不可用，请检查 MemHub 版本。",
    invalid: "无法确认本机 MemHub 的身份或响应格式。",
    request: "MemHub 无法完成请求，请检查服务状态后重试。",
    size: "内容过长，请缩短关键词或选中内容后重试。",
  },
};

export type Labels = typeof en;
export const labels = (lang: string): Labels => lang.startsWith("zh") ? zh : en;

function safeFence(text: string, marker: string) {
  let run = 0;
  let size = 3;
  for (const c of text) {
    run = c === marker ? run + 1 : 0;
    if (run >= size) size = run + 1;
  }
  return marker.repeat(size);
}

// Quoting a memory must not turn its Markdown, embeds or HTML into active note content.
export function quote(memory: Memory): string {
  const body = memory.content.replace(/\r\n?/g, "\n");
  const fence = safeFence(body, "~");
  const lines = [fence + "text", ...body.split("\n"), fence].map(line => "> " + line);
  return ["", "> [!quote] Hy-Memory", ...lines, ""].join("\n");
}

export function queryBlock(query: string): string {
  const text = query.replace(/\s+/g, " ").trim();
  const fence = safeFence(text, "`");
  return ["", fence + "hy-memory", text, fence, ""].join("\n");
}
