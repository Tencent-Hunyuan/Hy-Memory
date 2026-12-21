# Hy-Memory for Obsidian

在 Obsidian 桌面端的右侧栏浏览本机 MemHub 记忆。你可以把一条记忆引用到 Markdown 笔记，在笔记中放置按需加载的查询卡片，也可以先检查和编辑选中的文字，再手动保存到 MemHub。

## 本地安装

1. 使用 Obsidian 桌面版 1.12.3 或更高版本。本版支持 macOS 和 Linux，要求 Obsidian 与 MemHub 由同一个系统用户运行。
2. 按 [MemHub 安装说明](../../memhub/docs/INSTALLATION.md) 安装并启动本机服务。已安装 CLI 时可运行 `memhub status` 查看状态，用 `memhub start` 启动。需要支持 v2 记忆库和手动新增接口的版本。
3. 在仓库根目录使用 Node.js 22 或 24 构建插件。构建会引用 `memhub/packages` 中的运行时发现代码和接口类型。

```bash
cd plugins/obsidian
npm ci
npm run check
```

4. 将生成的 `dist/hy-memory` 文件夹复制到目标库的 `.obsidian/plugins/` 下。确认 `hy-memory/` 内直接包含 `manifest.json`、`main.js` 和 `styles.css`。如果修改过库的配置文件夹名称，请使用实际的配置目录。
5. 在 Obsidian 的「设置 → 第三方插件」中重新加载插件列表，启用 **Hy-Memory**。如果列表尚未更新，重新打开该笔记库。

## 使用

- **查记忆**　点击左侧的脑形图标，或在命令面板中执行 `Hy-Memory: 打开记忆侧栏`。点「浏览本机记忆」查看最近的内容，或输入关键词按回车。支持聊天、工作和代码分类。也可以选中文字后右键搜索。眼睛图标会清除当前面板中的搜索和结果。
- **插入引用**　在编辑中的 Markdown 笔记里定位光标，点击记忆卡片的「引用到笔记」。引用会放在当前行或选区末行的下方，空行会被直接使用。原文保留，引用中的 Markdown 以文本显示。若要同步或分享笔记，请一并检查引用的内容。
- **保存选区**　选中文字，右键选择「将选中文字保存到 MemHub」。确认预览中的内容，必要时删掉敏感信息，然后点「确认保存」。点击侧栏的加号也能手动输入一条记忆。搜索词上限为 512 个字符，保存上限为 12,000 个字符。
- **查看进度**　「已接收」表示 MemHub 已受理任务。在弹窗中点「查看处理进度」，直到看到「记忆已保存」或其他处理结果。服务可能要求配置模型或授权。如果 MemHub 已清理任务详情，插件会按本次请求编号核对已生成的手动记忆。查不到回执和对应记忆时，请先在侧栏搜索确认，避免重复保存。关闭弹窗不会撤回已提交的内容。在同一个弹窗内以相同内容重试，会复用原请求编号。

### 内嵌查询

选中关键词后执行 `Hy-Memory: 插入记忆查询卡片`，或在笔记中写入以下代码块。

````markdown
```hy-memory
产品评审
```
````

在阅读视图中点击「加载记忆」才会执行查询。留空关键词可浏览最近的记忆。笔记中只保存查询词，结果仅在当前视图显示。分享笔记时，查询词本身也会被分享。读者点击加载时，使用的是读者自己电脑上的 MemHub。

## 数据与权限

- 插件不会扫描笔记库、自动保存笔记或在打开笔记时执行查询。复制、引用和保存分别由用户触发。
- 插件使用 MemHub 的运行时发现模块读取 `~/.one-memory` 下的服务信息和仅属主可读的令牌。如果指定了 `ONE_MEMORY_DATA_DIR`，请确保 Obsidian 进程也能读取这个环境变量。验证服务身份后仅请求 `127.0.0.1`，不跟随重定向。插件不在库内保存令牌、查询历史或结果缓存。
- 保存请求只包含确认的文字、请求编号和 `all-apps` 范围，使用 MemHub 默认的本机用户。MemHub 可将记忆提供给已获授权的应用，并可能按用户配置调用外部模型。请先确认内容适合共享。
- 服务未运行时，先启动 MemHub 再点击「重试」。如果服务身份或权限校验失败，请检查两个应用的运行账户、数据目录和版本。保持令牌文件的私有权限，无需在插件里粘贴密钥。
- 要卸载插件，先在目标库中停用 Hy-Memory，再移除该库配置目录中的 `plugins/hy-memory`。已插入的 Markdown 和已送达 MemHub 的内容会保留。

## Development

Run `npm ci` and `npm run check` from `plugins/obsidian` in this repository. The check runs TypeScript, tests against a disposable loopback service, and the production bundle. The tests use a temporary directory and require no personal MemHub instance or model key.

The bundle uses the Obsidian host API, Node.js built-ins and the existing MemHub runtime discovery module. All npm dependencies are development-only. The direct dependencies and their licenses are listed below. The lockfile records transitive dependencies.

| Package | Locked version | Purpose | License |
| --- | --- | --- | --- |
| `@types/node` | 22.20.8 | Node.js types | MIT |
| `esbuild` | 0.27.7 | Bundler | MIT |
| `obsidian` | 1.12.3 | Host API types | MIT |
| `tsx` | 4.23.16 | TypeScript test runner | MIT |
| `typescript` | 5.9.3 | Type checking | Apache-2.0 |

### Manual verification

For a manual smoke test, use a separate vault and synthetic text. Verify that opening a note with a `hy-memory` block makes no request until you click **Load memories**. Confirm that **Quote in note** preserves the selected line, cancelling the save dialog sends nothing, and checking a submitted request never submits it again.

To check the full save flow, search for a unique test phrase and verify there are no matches. Select that phrase in the editor, confirm the preview, and check the processing status. Once processing completes, search again and quote the matching card in a note. Expect one new memory and one quote, with the original paragraph unchanged.
