# 上下文壓縮計數與設定

`scripts/doorbell_context.py` 是獨立的本機狀態模組，不接服務、不判斷事件，也不自動換對話。
只有主代理已獨立確認 **compaction completed** 後，才能呼叫 `observe(root, thread_id, event_id)`。
自述、預估、開始壓縮、普通訊息都不是事件。本模組不能替呼叫者驗證證據。

## API（全部回傳 dict）

- `snapshot(root, thread_id)`：回傳 settings、known_total、observed、count、reminders、count_basis。
- `configure(root, settings)`：部分更新全域設定，回傳 settings；不補發過去提醒。
- `calibrate(root, thread_id, count)`：手動設定可信基準，known_total 改為 true；不重設 observed 或事件去重，也不補發已過門檻。
- `observe(root, thread_id, event_id)`：原子去重並在 auto 模式增加 count、observed；另回 duplicate。

沒有歷史基準時 known_total=false，count 只是開始觀測後的次數（observed_since），**不是歷史真總數**。
observed 是 auto 模式實際接受的獨立事件數，校準不會清零。校準後 count_basis=calibrated_total。
manual 模式只接受手動校準；observe 仍消耗事件 ID 防止切回 auto 後重播，但不增加 observed/count。

預設 enabled=true、interval=5、strong_at=10、counting_mode="auto"、thresholds=null。
counting_mode 也可為 "manual"。thresholds 必須是最多 1000 個嚴格遞增的正整數陣列；指定後覆蓋 interval，空陣列停用一般提醒。
strong_at 是獨立的強提醒門檻，預設第 10 次，仍只建議、不強制換對話。
同一數值門檻每 thread 最多提醒一次；強提醒與一般門檻重合只留一筆。
enabled=false 只關提醒，不關計數；重啟不補發停用期間跨過的門檻。
計數範圍 0..1,000,000，interval/strong_at/thresholds 值範圍 1..1,000,000；拒絕布林充當整數。
thread/event ID 必須非空白、最多 1024 字元；每 thread 最多保留 100,000 個事件 ID，滿時拒絕新增，不默默刪除去重紀錄。

## 持久化與復原

root/context-counts/settings.json 儲存設定；每 thread 使用 SHA-256 雜湊檔名的 `.outbox.json`。
單一 outbox 文件包含計數、雜湊事件台帳、已提醒門檻及 reminders，使用 fsync + 原子替換，避免計數成功但提醒漏寫。
不寫原始 thread/event ID，提醒文案是泛化建議，不夾帶對話內容。outbox 只代表待處理建議，不代表已對外發送；本模組不執行發送或確認送達。
所有 API 使用作業系統持有的 mutation.claim 檔案鎖序列化，等待最多 5 秒；程序退出會釋放鎖，鎖檔保留不是正在佔用的證據。
這不是抵抗惡意本機檔案修改的安全邊界；root 應為可信的本機 runtime 目錄。

改既有 runtime 前應先在無寫入者時備份整個 context-counts；回滾需同時還原設定及 outbox，勿只還原計數造成重播。
本次只新增模組，未更動任何既有 runtime 設定或接線。

驗證：`python -B -m unittest discover -s tests -p test_doorbell_context.py -v`；使用臨時目錄、合成事件，無真服務、無憑據存取。

## 橋接入口

本機頁面和已鑑權 API（GET /context、POST /context/settings、POST /context/calibrate）可讀取計數與本地提醒、設定及校準。自動計數只收橋看到的 item/completed、類型 contextCompaction；不掃舊歷史，漏看桌面活動後應重新校準。本地提醒不代表聊天通知送達。

「開新窗口」可隨時用，不等門檻。填好交接卡再確認；現有任務不強停。Chief Cat 以 mode=new、confirmed_new=true、handoff 與 Idempotency-Key 派單（重送沿用同一 key）。卡片必須由派單方提供，橋原樣帶入，不自行猜測。不要填入密鑰。auto/manual 是計數模式，並非自動切換模式。

已確認換窗優先於同項目一般待辦，舊聊天不刪；明確指定既有會話的派單不屬一般續接。換窗派發失敗時，保留現場、核對新舊綁定與待辦，不盲目重送。目前沒有自動解除流程。

真機驗收尚未完成：用獨立測試項目核對提醒、確認前後的會話 ID、新聊天首輪交接卡、舊聊天可讀，以及一般待辦各只執行一次。

## 桌面持有的替代路（API）

先在 Codex 桌面手動開啟測試會話，再透過 /task 送 mode=existing、該會話的 thread_id 和 desktop_only=true。每筆需桌面持有的派單都明確帶此選項。橋只向原生佇列提交，不接管 writer、不覆蓋沙箱或審批設定，也不退回由橋啟動回合。桌面能否消費、使用者能否接管，以及本機 Git/SSH 設定能否使用，仍須真機確認。mode=new 不支援此選項。

## 接管手動開啟的會話

1. 已鑑權 GET /adopt/resolve?thread=（網址編碼的 Codex 連結或會話 ID），核對 cwd 與 ID。只查元資料，不請求歷史回合；預覽最多 240 字，可能含私人資訊，不應轉發。沒有回傳的項目/模型/推理/狀態是未知，不猜。
2. 已鑑權 POST /adopt/register，送 thread、解析出的 workspace、自選 project 名與 confirmed=true。僅寫入本機 adopted-projects.json，註冊本身不派活、不搶寫入鎖；同名不同目標不覆蓋。
3. POST /task 送 adopted_project（上一步項目名）、spec，建議附 Idempotency-Key。任務鎖定原會話並只走桌面原生佇列。背景請放派活規格，不讀整包歷史。
4. 註冊不會開始追蹤已在跑的手動回合。橋可追蹤由它進原生佇列的任務；現階段不能對桌面原生回合跨程序 steer 並確認 ack，請主人直接在桌面介入。

回滾：空閒時對照備份還原接管登記檔，先核對已排隊任務；移除登記不會撤銷已排入的任務。

## 桌面 writer 限制（覆蓋上方舊版換窗說明）

現行本機橋拒絕 mode=new，不再替桌面開新會話；未綁定的續接也不會隱式開新聊天。先在桌面開聊天，再選已有聊天（本機頁面使用 desktop_only=true），或使用已確認的接管目標。此保護不會中止已啟動的回合。舊版橋所持有的回合，正常路徑在收到終態後解除訂閱並關閉子程序；桌面恢復輸入仍需現場確認。跨程序 steer/ack 尚未驗成。

## 故障恢復（尚未接通自動續跑）

已終止且失敗的回合，若 Codex 提供結構化錯誤，結果和終態事件會附 failure_class：quota、service_transient、auth_or_config、task_needs_review 或 unknown。只有明確的 usageLimitExceeded 才判作額度；沒有證據不從文字猜。這是故障分類，不是可重跑的證據。送出後超時或斷線時，可能已在原會話執行或造成副作用；橋保留未對帳狀態，不新開窗口、不發第二筆。只剩 pending 而佇列／結果遺失時，同一身分也不重新受理。

尚未接通的下一階段：由獨立證據確認未送達，或核對此回合的可恢復檢查點及外部效果，再提交唯一識別的續跑。重試上限暫定 10 輪，退避與額度等待策略尚未成為可用設定；目前沒有額度輪詢、續跑計時、每輪台帳或恢復通知，不應把這些列為已交付功能。

## Chief Cat 查中途匯報

有權限的本機回報端可 POST /task/progress，帶 task_id、thread_id、turn_id、每回合遞增 seq、status，及選填 topic（milestone/finding/blocker/next）。只保存白名單生成的摘要，不保存自由原文；不得把橋接密鑰交給模型。一般進度由接收端 GET /task/progress?task_id= 查詢最新一筆；注意 current_turn=false 代表不是當前回合。偏航、卡點、待決策走既有具去重的本地事件，接收器可拉取。收到的是操作員自述，需獨立核證，且本地事件不是聊天送達確認。

長任務建議在每個里程碑、偏航風險點、卡住約五分鐘時各報一次。目前沒有自動向模型注入具權限的上報工具或派單約定。已知桌面原生回合的 /steer 請求會明確回 409、未送出；不把下一輪原生佇列當成當輪介入。直接連接的 steer RPC 接受也不等於模型已改口。
