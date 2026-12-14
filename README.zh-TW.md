# orchd

[English](README.md)

orchd 管理多個 AI coding agent 任務：Orch 拆解工作並派工，worker 在獨立 Git worktree 執行單一任務，透過 ack、progress、ask、report 回報。任務、問題、交付與目標保存在本機 SQLite；worker 回報完成後仍需核對證據。

## 需求

- macOS 或原生 Windows；Python 3.11+、Git、[uv](https://docs.astral.sh/uv/)。
- [Claude Code](https://claude.com/claude-code)：已登入並支援背景 session；目前 transport 依賴 `--bg` 與實驗性的 messaging socket，CLI 更新可能影響相容性。
- [Codex CLI](https://github.com/openai/codex)：使用 Codex worker 時需要登入；Codex Desktop 為選用的對話入口。
- tmux：POSIX exec 背景 session。原生 Windows 使用 Codex app-server worker。Ghostty：macOS 選用的視窗 attach／viewer。GitHub CLI：選用的 tracker 與帳號路由。
- 安裝依賴包含 psutil 與 websocket-client。app-server worker 為選用功能，預設 worker 使用 exec。

先完成各供應商登入，再對自己的專案與 Orch home 接受 trust 提示。憑證保留在各 CLI 的登入設定。

## 外部訊息接收

Slack、LINE、Email 由各自的外部服務處理。需要來回對話時用 [orchd interface](docs/interface.md)，背景事件用 [orchd intake](docs/intake.md)。若仍依賴舊版內建 Channels，請先看[切換與回復步驟](docs/external-listeners.md)，再升級。

## 安裝與更新

```sh
uv tool install git+https://github.com/NatChung/orchd.git
uv tool update-shell
orchd doctor
```

`doctor` 是唯讀檢查，尚未 init 時會提醒建立 Orch home。從 checkout 開發可使用 `bin/orchd`。

```sh
orchd upgrade
```

upgrade 讀取 uv 安裝紀錄的來源，POSIX 安裝該來源預設 branch 的最新 commit；Windows 則保留原先選定的來源與 revision。它保留任務資料與個人設定，再自動執行家目錄規則 migration 並備份；managed 區塊、預覽、重試與舊版第一次更新的操作見[家目錄更新](docs/upgrade-migrations.md)。既有 session／MCP process 仍持有原本程式，請在方便時開始新 session；更新不是重新啟動 daemon 的指令。Checkout 安裝請在自己的 checkout 更新程式。

建立及持續維護自己的工程方法與 Orch 設定 repo，見 [自有 workflow 指南](docs/user-owned-workflows.md)及[可重用的 agent prompt](docs/prompts/create-user-workflow.md)。先確認目標電腦的 OS、權限與既有設定；不預設另一台 PC 的環境。

## 原生 Windows 與 PowerShell

先安裝 uv、Git，以及上方列出的供應商 CLI，並完成 CLI 登入。在 PowerShell 執行：

```powershell
# 在包含 Windows 更新修正的 checkout 裡執行：
.\scripts\install-windows.ps1 -Source (Get-Location).Path
uv tool update-shell
# 更新 PATH 後重新開啟 PowerShell。
orchd --help
orchd init
orchd config set projects-dir "$HOME\projects"
orchd binding
```

舊版 uv 安裝也用上面的腳本遷移一次：它在**新目錄**安裝，PowerShell 仍從原來的 uv bin 路徑啟動。請保留舊目錄，使用中的桌面聊天可能還會從裡面載入模組。聊天開著時，請勿在原目錄執行 `uv tool install --force` 或 `uv tool upgrade orchd`。

以後更新只需執行 `orchd upgrade`。若是從本機 checkout 安裝，請先更新該 checkout；要追蹤 Git branch，可將已審閱的 `git+https://…/orchd.git@branch` 傳給 `-Source`。若指定確切 commit，更新時仍會固定在該 commit。新指令使用新版，已啟動的 MCP 程序可繼續使用舊版，不必重開桌面 App 或換聊天。

每個專案是設定目錄下的一個 Git repo。綁定 Orch 後，可以從 PowerShell 派 Codex worker，再讀取回報：

```powershell
orchd dispatch --repo example-repo --model terra --backend app-server `
  --title "Read the README" --instructions "Read README.md and report its first heading." `
  --done-when "The first heading is included in the report." `
  --model-reason "Read-only repository check" --task-type investigation
orchd list
orchd inbox
```

dispatch 會回傳 `task_id`。`inbox` 會讀取並確認所屬 Orch 的未讀 worker 訊息，請保存需要留存的回報。
獨立 PowerShell 使用 Desktop 綁定的 Orch，也可以用 `--orch-id` 指定已登記的 Orch。
沒有可選用的 owner 時會明確回報錯誤。

使用 Codex Desktop 對話時，將實際的 `$HOME\orch\interface` 資料夾新增為專案，從該專案開啟聊天。
專案的 `.codex\config.toml` 指定 `gpt-6.1-terra`、`interface` 權限、唯讀、停用 shell 工具及無網路。
權限 profile 依專案情境解析，全域選單可能沒有列出 `interface`。確認已載入專案設定後，先查詢綁定的 Orch 狀態。
不需要更改全域預設權限。設定變更後重開聊天。指示同步方式見[入口設定](docs/entry.md)。

Windows 附件複製目前回報 `unsupported_platform`。Ghostty／macOS viewer 和 POSIX exec-worker transport 仍有平台限制。
Claude 背景 session 依賴已安裝 CLI 的實驗性 messaging transport。
部分 Codex Windows sandbox 版本對受限子程序讀取回報需要有效的 `:root` read access。
只使用 MCP 的入口會保留受限權限，改由專案 TOML 提供入口指示，以便啟動時避開該文件讀取操作。

## 從私人 repo 遷移

原本私人 repo 已改名為 [orchd-archive](https://github.com/NatChung/orchd-archive)。公開版使用乾淨的新歷史，請保留舊 clone，另開新目錄：

```sh
# 在舊 clone 內，把 remote 指向 archive。
git remote set-url origin https://github.com/NatChung/orchd-archive.git
# 離開舊 clone，在尚不存在的新目錄 clone 公開版。
git clone https://github.com/NatChung/orchd.git orchd-public
uv tool install --force --refresh git+https://github.com/NatChung/orchd.git
uv tool list
orchd --help
orchd upgrade
```

重新安裝才會更換 uv 的更新來源；單改 clone remote 不會改變安裝來源。不要把公開版新歷史 pull 進舊私人 clone，也不要依賴 GitHub 舊名稱轉址。公開版用 HTTPS，不需要 GitHub token。新版 upgrade 會偵測 archive 或舊 SSH 安裝來源並提示重新安裝指令；舊版需先手動重新安裝，才會取得這個提示。

用 upgrade 顯示的 commit 核對公開版 main；只看套件版本不夠，版本號可能不變。資料庫與個人設定保留。等進行中的任務結束後，再以新程式開始 session 或 MCP process；upgrade 不會重啟既有 process。

## 問題與貢獻

一般 bug 與改善放在[公開 issues](https://github.com/NatChung/orchd/issues)，使用假資料並遮蔽 log。含客戶資訊、個資、內部網址或敏感設定的內容，放在有存取控制的私人 tracker；既有私人使用者可使用 orchd-archive。任何 issue 都不要貼 secrets。交給 orchd 的工作留在本機任務紀錄，不開公開 issue。回報格式、五個 triage labels，以及 review 與 PR 流程見 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 設定

預設位置與可覆寫的環境變數：

| 用途 | 預設 | 選項 |
| --- | --- | --- |
| 資料庫與任務狀態 | `~/.local/share/orchd` | `ORCHD_HOME` |
| 個人設定 | `~/.config/orchd` | `ORCHD_CONFIG_DIR` |
| Orch 根目錄 | `~/orch` | `ORCHD_ROOT` |
| Orch home | `~/orch/home` | `ORCHD_ORCH_HOME` |
| Desktop 入口 | `~/orch/interface` | `ORCHD_INTERFACE_HOME` |
| Computer-use session 家目錄 | `~/orch/gpt-computer-use-worker` | 跟隨 `ORCHD_ROOT` |
| 專案目錄 | HOME 底下 checkout 的上層目錄，否則 `~/projects` | `config.toml` 的 `projects_dir`、`ORCHD_PROJECTS` |

以上是預設值。本 README、Orch home 的 `AGENTS.md` 與 `PROJECTS.md`，以及 [runbooks](docs/runbooks/) 提到 `~/projects`、`~/orch/home`、`~/orch/interface` 或 `~/.local/share/orchd` 時，若有設定覆寫，以對應的有效值為準。`orchd config show` 會列出有效的專案目錄與來源；worker worktree 放在 `<專案目錄>/.orchd-worktrees/`。覆寫請在 `orchd init` 前設定：init 依有效路徑建立各目錄、記錄給之後的 home 規則 migration 使用，並把 `ORCHD_HOME`、`ORCHD_CONFIG_DIR`、`ORCHD_PROJECTS` 帶進 Desktop MCP server（它們不繼承 shell 的環境變數）。

安裝套件後執行 `orchd init`，也會建立 computer-use session 家目錄、managed `AGENTS.md` 與 `reports/` 證據目錄。重跑 init 會備份並更新 managed 區塊，保留區塊外的自訂內容。Desktop 派工仍在設計階段，見[backend 設計](docs/design/computer-use-worker.md)。

`init.toml` 可設定 Orch home 額外讀取路徑與要停用的 apps；請依自己的工作範圍設定，範例不含實際 connector ID：

```toml
[home]
read = ["~/AGENTS.md", "~/agent-guidance"]
disabled_apps = []
```

選用 `gh-accounts.json` 可依 repo owner 路由 worker 的 GitHub CLI 帳號，不切換全域 active account：

```json
{"ExampleOwner": "example-personal", "*": "example-work"}
```

也可用 `ORCHD_GH_ACCOUNTS` 指定檔案。沒有 mapping 時沿用 gh 原本行為；既有 `GH_TOKEN` 保留。請把實際帳號、SSH keys、connector 與憑證設定放在本機。

`orchd doctor --profile example` 和 `python3 scripts/setup-wizard.py --profile example` 為選用的合成範例，不代表機器必須有四個 GitHub 帳號。一般使用者跑 `orchd doctor` 即可。自訂 profile 可用：

- doctor：`ORCHD_PROFILE_GH_ACCOUNTS`、`ORCHD_PROFILE_SSH_ALIASES`（逗號分隔）、`ORCHD_PROFILE_CREDENTIAL_DIR`。
- setup wizard：`ORCHD_PROFILE_ACCOUNTS_JSON`，格式 `{"example-personal": ["github-personal", "id_ed25519_personal"]}`；host alias 可為 null。
- 兩者的 connector 根目錄：`ORCHD_PROFILE_CONNECTOR_ROOT`。

doctor 僅檢查 credential 檔案存在性；wizard 列出手動步驟，不執行安裝、登入或設定寫入。

## 基本用法

```sh
orchd init
orchd binding
orchd list
```

在 Orch home（預設 `~/orch/home`；`init` 會印出實際路徑）手動接受 Claude trust，再於 Codex Desktop 開啟 Desktop 入口（預設 `~/orch/interface`）、選擇 init 建立的 interface 權限，先要求 status，再交辦工作。

`binding` 必須先跑 `init`；尚無綁定時會啟動 Orch，已有綁定但 Orch 離線時會報錯，需明確用 `orchd binding --new` 開新 Orch 並重新綁定。Claude 因閒置退出的 session 可原地 resume。

`orchd orch restart --dry-run` 只讀取並列出計畫，不實際執行。

日常記住 `orch restart`（重開 Orch，包含 adopt 與原有 Desktop 重新 bind）、`list`（任務）、`doctor`（檢查）與 `upgrade`（更新）即可。完整指令、全部旗標、worker 回報與重開／換電腦／升級流程，見[分組指令參考](docs/commands.zh-TW.md)。Worker 回報 done 仍待核對，部署與驗收另行確認。

另見 [CONTEXT.md](CONTEXT.md)、[架構決策](docs/adr/)、[入口](docs/entry.md)、[權限](docs/orch-permissions.md)、[目標與看板](docs/goals-board.md)與 [review／merge](docs/review-merge-policy.md)。

[Quota 觀測](docs/quota.md) 說明 `orchd quota`、MCP `quota_status`、官方 receipt 與 dispatch shadow 建議；建議不會改變實際選用的 model 或 backend。

## BREAKING CHANGE：升級指令

Orch 指令現在必須明確使用 `orch start|stop|restart|list|attach`。舊入口已移除，不保留 alias；請依下表更新腳本、shell alias、操作手冊與交接文件。既有旗標和動作語意維持不變。

| 升級前（已移除） | 升級後 |
| --- | --- |
| `orchd orch [--model ...] [--no-attach]` | `orchd orch start [--model ...] [--no-attach]` |
| `orchd orch-stop ID` | `orchd orch stop ID` |
| `orchd orch-restart [ID]` | `orchd orch restart [ID]` |
| `orchd orchs` | `orchd orch list` |
| `orchd attach ID` | `orchd orch attach ID` |

呼叫已移除的入口會回傳 exit code 2 並提示新名稱。未指定子指令時會印出 Orch 子指令說明並回傳 2，不會啟動 Orch；`--help` 仍回傳 0。

## 開發與檢查

```sh
uv venv
uv pip install -e .
.venv/bin/python -m unittest discover -s tests
.venv/bin/python -m compileall -q orchd scripts tests
uv build
```

CI（`.github/workflows/`）會執行測試、compile、build、以隔離目錄安裝 wheel，並以固定版本的 gitleaks 掃描；已安裝套件與 checkout 的差異、未 init 時 `doctor` 的預期結果與人工新機器驗收步驟見 [install verification](docs/install-verification.md)，公開前請依 [release checklist](docs/release-checklist.md) 檢查。自動測試主要使用 mock 與暫存環境。人工 app-server acceptance 可執行 `python3 scripts/app_server_e2e.py`，需要 tmux、已登入的 Codex 與暫存環境；這不代表所有 GUI、provider 或版本組合都已驗證。

修改請開 branch 與 pull request，由另一位 reviewer 核對。提交問題或 log 前先遮蔽秘密與私人資料。

## 授權

[MIT](LICENSE)。
