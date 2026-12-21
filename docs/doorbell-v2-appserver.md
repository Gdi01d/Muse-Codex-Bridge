# 門鈴 v2：app-server 最小探針

## 範圍與執行

日期：2026-12-21。議題 #29，Python stdlib only，實測 CLI `codex-cli 0.160.0`。

```powershell
python scripts/doorbell_appserver_probe.py --timeout 120
python -B -m unittest discover -s tests -p test_doorbell_appserver_probe.py -v
```

每次執行會建立一個新會話並保留，並非冪等的常駐門鈴。不要因輸出逾時盲目重跑。
未接入事件領單、持久化 pending、發送台帳或自動恢復；不可當作生產派工器。

## 協定設計

- 啟動既有 `codex.cmd app-server --stdio`（Windows 不改 PowerShell 執行政策）；其他平台尋找 `codex`。
- UTF-8 JSON lines，request id 配對；等待 response 時暫存通知，避免漏掉提早到達的 completion。
- `initialize` → `initialized` → `thread/start` → `thread/name/set` → `turn/start`。
- 固定 cwd `D:\Orca\orca-codex-sample`、模型 `gpt-6.2-sol`，thread config `model_reasoning_effort=low`，turn `effort=low`。不改環境變數、認證或持久配置。
- 命名 `[ChiefCat] 可見性探針`；提示只回一句問候，禁止工具、讀檔、修改與委派。不處理任何審批或工具互動要求，回傳 RPC method-not-found；這不是權限沙箱。
- 收集相符 thread/turn 的 `item/completed` agentMessage，等候 `turn/completed`，再分頁 `thread/list` 比對 id。
- 顯式包含 cli/vscode/exec/appServer/unknown 來源：本機 app-server 建立的會話實際標為 vscode，不能只篩 appServer。
- 全程 deadline，範圍 0 < timeout <= 600 秒；超時非零退出。finally 關閉 stdin，最多另等兩次各 3 秒後終止子程序。不自動刪除會話。
- 不回顯 stderr 或任意服務錯誤內容，以免洩漏配置；結果保留已建立的 thread id。JSON 輸出使用 ASCII escape 避免 Windows console 編碼誤讀。

協定參數依本機 `codex app-server generate-json-schema` 產物核對；官方文件連線本次無可用回應，沒有用記憶替代版本驗證。

## 真跑證據

只執行一次建會話探針：

- thread id：`01a297dc-720a-7141-8c10-2eaccfb54a87`
- turn id：`01a297dc-7600-7870-bd8b-a03597985dbe`
- turn status：`completed`
- agentMessage 通知收到兩筆，一筆空白、一筆 ChiefCat 問候；初次控制台顯示中文亂碼，未據此認定中文字元完整正確。
- 初版限來源 appServer，`listed=false`，退出碼 1。此為篩選錯誤，不是 turn 失敗。
- 隨後僅 initialize + thread/list 重查同一 id，未另建會話或重發 turn：`listed=true`，`source=vscode`，名稱為 `[ChiefCat] 可見性探針`。
- 已修正來源篩選及 JSON console 輸出；修正版本有單元測試，但未再次執行建會話流程，以免產生重複探針。

## 邊界與回滾

thread/list 可查、命名成功，不等於 Codex 本體 UI 側邊欄可見、分類、回看或介入已驗證；仍需主人在本體 UI 按上述名稱確認。未測跨進程 UI 刷新及共用會話儲存行為。

沒有改常駐、轉發、部署、認證或環境配置，沒有 push/merge/comment。程式回滾僅移除本單新增腳本、對應測試及本文；保留的測試會話須由主人決定是否在 UI 歸檔，本探針不刪除用戶資料。

## 測試結果

- 對應測試：5/5 通過（deadline、RPC 通知暫存、拒絕 server request、分頁查找、找不到 thread）。
- 全套預設編碼：27 個測試，2 failures + 2 errors（舊測試的字串斷言與 GBK 解碼）。
- `python -X utf8 -B -m unittest discover -s tests -v`：27 個測試，3 failures：兩個舊授權錯誤字串斷言，以及舊成功流程的 send 次數 2 != 1。未改既有程式或測試，也未聲稱全套通過；未在乾淨基線重跑，無法將這些失敗認定為已證明的基線問題。
- 修正來源篩選後，對應 5 個測試再次全數通過。未重新真跑修正版端到端。

# v2 本地隊列整合（議題 1797845839630）

日期：2026-12-21；改動基線 `8618c86d89bb56e17ac3988e2fd871824cf674b0`。

## 新版實作

- `doorbell_appserver.py` 共用 UTF-8 stdio client 及 dispatch。固定模型 `gpt-6.2-sol` / effort `low`，不替換模型或變更認證。Windows 子程序使用 CREATE_NO_WINDOW。
- 本地隊列走新路徑；GitHub 派工的 execute/report 不變。
- `POST /task` 可傳 `project`（非空字串）；同項目固定一條 thread，命名 `[ChiefCat] 項目名`。未傳 project 時使用工作區路徑作項目鍵，不按每單標題新建 thread。
- 項目對應寫入狀態目錄 `appserver-projects.json`；新建 thread id 在 turn/start 前持久化。既有項目每次建立新的 app-server 程序並 thread/resume；不重新覆寫既有上下文。這只保留上下文，沒有證明模型計費 cache 命中。
- 接收檔先寫 .tmp，原子 rename 發布，時間戳加 UUID 避免同毫秒覆寫。
- caller 持有既有 queue.lock；任務先寫 local-pending（規格 hash、時間、項目、retries=0）。若執行中斷，pending 阻止自動重播，需要人工核對 thread/turn；不以超時當作未執行。
- 完成後先關閉 app-server、確認子程序退出，再原子寫入 local-done。含 thread_id、turn_id、turn_status、listed、report、appserver_exited。之後才移除本單 queue 檔。已存在 done 的相同檔名只清理 queue，不重跑。
- 每單期限 1800 秒；逾時不重試。Windows 程序若不正常退出，關閉邏輯針對自己啟動的程序樹終止，避免只結束 cmd 包裝留下 writer。此逾時分支未真實故障注入。
- 不自動核准 server request。未增加依賴或更改接收器原有監聽位址、權限及網路配置；原本無認證的接收介面安全性不在本次變更範圍內。

## 真跑（隔離狀態、真實模型及 HTTP）

透過 127.0.0.1 臨時 HTTP receiver POST 兩單，使用正式 poll_local_queue 路徑與 queue.lock，未向既有正式待辦插單。

- 證據目錄：`%LOCALAPPDATA%\Temp\chiefcat-v2-verify-f92rxjlb`
- project：`v2-verify-1797845839630`
- thread：`01a297fd-76d3-7c81-8ab6-82f489aa2b33`
- 第一 turn：`01a297fd-7b08-7420-8790-fb899d3300bb`
- 第二 turn：`01a297fd-b810-7d20-a2e8-f15cdd74d2bd`
- 兩次 `completed`、`listed=true`、`exit_code=0`、`report=你好`、`appserver_exited=true`；不同 app-server 程序 resume 同一 thread 成功。
- local-done 兩份結果存在；queue_lock_reacquired=true；總耗時 37.185 秒。
- 測試提示以 UTF-8 JSON 傳送；不再把中文 PowerShell pipe 當作可靠的 Unicode 輸入通道。

## 自啟及 resident 狀態

已更新 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ChiefCatDoorbell.bat`：以絕對 pythonw 路徑，同時 start resident（interval 10、backoff 30）及 queue server，無 /min 控制台。

原 bat 備份：同路徑加 `.issue-1797845839630.bak`。
新版 bat SHA-256：`8F882A5CB27B7F1DD787D97031F298EE2E2F52256C388BFB47D35FC565476F5A`。

resident 原有 git pull --ff-only 保留，新增退出碼日誌（不記錄遠端 URL 或任意 stderr），並對 active worker 持鎖等待而不打斷。嘗試停止舊 resident 並以 hidden 方式重啟的整條工具命令被執行政策拒絕，未生效，未改用其他工具繞過。

**因此尚未驗證新版 resident 載入、實際自更新成功、正式 queue server 啟動、Windows 登入自啟；不能宣稱正式版已全面上線。** 沒有終止目前執行本單的 worker。

## 測試及未驗證邊界

- 新增／探針相關測試 8/8 通過。
- 全套 30 項：27 通過、3 失敗。從基線 8618c86 將舊腳本及舊測試提取到隔離暫存目錄重跑 20 項，重現完全相同的三個失敗：test_label_is_not_authorization、test_naming_worker_without_dispatch_mention_is_not_authorization（舊錯誤字串斷言）、test_success_persisted_before_cli_and_comment_then_no_replay（舊發送次數斷言）。未為過測修改這些無關測試。
- thread/list 可見不等於本體側邊欄可見。主人在 UI 介入後再 resume 的流程、模型 cache 命中率及真正開機登入未驗證。
- 未新增可保證跨 HTTP 重送去重的外部 idempotency key：每次 POST 都是新任務，呼叫端超時仍須查結果，不可盲重送。
- 舊 resident 仍在執行目前工作；重啟被政策擋住，需操作員完成後續切換與正式環境實測。

## 回滾

Startup：將 `.issue-1797845839630.bak` 複製回原 bat。程式用本單 commit 的反向提交還原（共享 main 不 reset/強推）；不刪除 local-pending、local-done、項目對應或會話。pending 只在核對實際 thread/turn 後由主人處理。重啟受政策限制，若需切換回舊版常駐也由操作員執行。
