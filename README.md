# GPT ⇄ QQ 中继

把 QQ 里收到的消息转给 ChatGPT 网页版，再把 ChatGPT 的回复发回 QQ。群友或指定好友在 QQ 里 @机器人 就能用 ChatGPT。

![程序界面（示例数据）](docs/screenshot.png)

左边是控制台，右边内嵌 ChatGPT 网页，回复生成过程能实时看到。

## 能做什么

- 私聊直接问，群里 @机器人 或用指定前缀提问。
- 发图片让 ChatGPT 识图；让它画图，画的过程中每隔约 15 秒往 QQ 报一次进度，画完发原图。
- 带表格、图表、配图、选项的回复，截成 2 倍清晰度的长图发到 QQ，可同时附上文字版。
- 超过 1500 字的文字回复打包成一条合并转发。
- 每个私聊、每个群各对应一个独立的 ChatGPT 对话；QQ 里发 `/new` 开新对话。
- 一个窗口搞定：双击 exe，自动在后台启动 NapCat、连上 ChatGPT，NapCat 的日志和登录二维码也显示在控制台里。

## 工作方式

```
QQ 用户 ⇄ NapCat（机器人 QQ 小号）⇄ 本程序 ⇄ ChatGPT 网页（你的账号）
```

- QQ 侧：通过 [NapCat](https://github.com/NapNeko/NapCatQQ) 的 OneBot v11 WebSocket（默认 `ws://127.0.0.1:3001`）收发消息。
- ChatGPT 侧：用 WebView2（Windows 自带的 Edge 内核）内嵌 chatgpt.com，再用 Playwright 通过调试端口操作页面、读取回复。没有调用 OpenAI API。

## 需要准备

- Windows 10 / 11（64 位），带 WebView2 运行库（Win11 自带）
- 能打开 chatgpt.com 的网络，和一个 ChatGPT 账号
- 一个 QQ 小号当机器人（别用常用号）

## 安装和使用

1. 下载本程序：到本仓库的 [Releases 页面](https://github.com/hana1164/gpt-qq-bridge/releases/latest) 下载 `GPT-QQ.exe`（GitHub 会去掉文件名里的中文，和 `GPT-QQ中继.exe` 是同一个程序），或者按下面“自己打包”的步骤生成。
2. 下载 NapCat：到 [NapCat Releases](https://github.com/NapNeko/NapCatQQ/releases) 下载 `NapCat.Shell.Windows.Node.zip`（本项目用 v4.18.42 测试过），解压到 exe 旁边，文件夹命名为 `NapCat`：
   ```
   某个文件夹\
     GPT-QQ中继.exe
     NapCat\
       node.exe
       index.js
       napcat\ ...
   ```
3. 把本仓库的 `docs/napcat-onebot11.json` 复制到 `NapCat\napcat\config\onebot11.json`。这一步给 NapCat 开一个 3001 端口的 WebSocket 服务。不复制也行，那就要自己去 NapCat 后台的“网络配置”里新建一个端口为 3001 的 WebSocket 服务器。
4. 双击 `GPT-QQ中继.exe`：
   - 在窗口右边登录 ChatGPT；
   - 在左边 NapCat 面板点“登录二维码”，用机器人小号扫码；
   - 在“设置”里填允许使用的 QQ 号、群号和机器人 QQ 号，点保存，再点“停止”“启动”。
5. 顶部三个灯全绿就能用了。

详细步骤、每个设置项的含义和常见报错处理，见 [操作手册（PDF）](docs/操作手册SOP.pdf)。

## 从源码运行

用 Python 3.14 测试过。

```bat
pip install -r requirements.txt
python src\app.py
```

运行数据（ChatGPT 登录状态、设置、对话记录、日志）存在项目根目录的 `data\` 里，已被 `.gitignore` 排除。NapCat 默认在项目根目录的 `NapCat\` 里找。

## 自己打包

```bat
build.bat
```

生成 `dist\GPT-QQ中继.exe`。

## 代码结构

| 文件 | 作用 |
|---|---|
| `src/app.py` | 程序入口：控制台网页服务、单实例、窗口启动和退出 |
| `src/desktop.py` | 原生窗口：WinForms + 两个 WebView2（左控制台、右 ChatGPT） |
| `src/core.py` | 中继逻辑：读写 ChatGPT 页面、截图、QQ 收发、NapCat 进程管理 |
| `src/web/index.html` | 控制台界面 |

ChatGPT 网页改版时，最常要改的是 `src/core.py` 开头的 `SEL_*` 选择器和 `SNAPSHOT_JS`。

## 注意

- **数据安全**：`data\` 里有你的 ChatGPT 登录状态，`NapCat\napcat\config\` 里有机器人账号配置。分享程序时不要带上这两处。
- **账号风险**：用程序自动操作 ChatGPT 网页可能违反 OpenAI 的使用条款；用第三方框架登录个人 QQ 号可能被风控或封号。请用小号，自行承担风险。
- **消息会发给 ChatGPT**：使用者发给机器人的文字和图片会提交给 ChatGPT，并留在该账号的对话记录里。
- **NapCat 的许可证**：NapCat 用的是它自己的 Limited Redistribution License，**禁止商业用途**。本仓库不包含 NapCat 的代码，使用时请遵守它的许可。

## 许可证

本仓库的代码使用 [MIT 许可证](LICENSE)。NapCat 不在其中，适用它自己的许可证。
