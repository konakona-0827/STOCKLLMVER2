# 2026-12-08 收盤交易、版本交接與錯誤快照

截至 **台灣14:01:18／日本15:01:18**。與[11:31盤中快照](../intraday_113147/README.md)分開保存；正常盤中時段已結束，本報告不表示盤後交易及交割全部結束。當日市場活動由已存12/8非試撮券商零股報價及正式成交交叉確認，最新收盤批次為LAST_KNOWN，沒有當作現時可成交行情。

本次唯讀核對證交所[零股交易辦法第3條](https://twse-regulation.twse.com.tw/TW/law/DOC01.aspx?FLCODE=FL007115&FLNO=3)：目前盤中申報08:30–13:30、盤後13:40–14:30，委託分時段有效。特定臨時延長未另行核實。[官方時段證據](official_session_rule_evidence.json)、[市場界線](market_context.json)

## 收盤仍有帳務讀取及新鮮度阻擋

**程序存活不等於交易已可用。** 核心狀態為 **AWAITING_FRESH_ACCOUNT**，fresh_account_reconciled=false、automatic_execution_enabled=false；啟動、心跳、版本、watch及研究循環5項通過。核心心跳年齡3.2秒，並非程序消失。最新成功保存帳務13:55:57，status=OK、errors空，但距核心截止 **321.2秒**，已超過120秒限制。

核心前共 **10次BROKER_READ_ERROR、9次BROKER_READ_RECOVERED**，均是帳務讀取的 `TimeoutError: BROKER_READ_DEADLINE_EXCEEDED:health:RESTART_REQUIRED`。最後錯誤 **13:59:00**，到核心截止尚無對應恢復；前9次有後續恢復標記。錯誤文字含RESTART_REQUIRED不代表本報告已重啟，更不等於允許略過原owner與對帳。

時間上，1次在舊程序期間、9次在11:53新版啟動後；這是前後觀測，不能單憑時間先後判定新版是唯一根因。已保存錯誤／恢復的各自時間，而不是把後來好狀態覆蓋當時失敗。[逐次逾時時間線](broker_read_timeout_timeline.json)、[原來源事件與複核](broker_and_pretrade_events.json)

09:00起核心前129個不重複成功保存帳務時間，128段相鄰間隔中 **114段超過120秒**，中位數133秒、最大382秒。核心最後帳務年齡另計321.2秒；未把截至快照仍未結束的空窗算成已完成間隔。這不是完整RPC延遲或全日阻擋秒數，但支持刷新節奏未穩定滿足閘門的問題仍在。[新鮮度診斷](account_freshness_diagnostic.json)、[既有巡檢觀測](account_gate_observations.json)

核心帳務歷史表有425筆保存快照、全標OK，這只表示成功保存的結果，**不會涵蓋未能完成保存的10次讀取錯誤**，也不代表每個時點都新鮮。不能因帳務表ERROR=0就宣稱全日無故障。

## 正式委託與確認成交

| 台灣送單時間 | 股票 | 方向 | 委託股數 | 送單限價 | 確認成交股數 | 券商回補均價 | 狀態 |
|---|---|---|---:|---:|---:|---:|---|
| 09:07:13 | 3707 | SELL | 12 | 45.85 | 12 | 45.8500 | FILLED／FILL_MATCH |

今日 **1筆送單、1筆受理、1筆確認全數成交**，沒有BUY、未決委託或未結買單。回補逐筆為1股及11股，均45.8500，總價金550.20元，broker_replay_complete=true，股數及價金已驗算。送單時間不是逐筆成交時間，均價取自券商正規化回補，未用限價代替成交價。[成交價量](confirmed_fill_prices.json)、[帳本與事件](execution_and_health.json)

該筆是在**舊b5eed63程序**下成交：持倉代理09:04:40評估，09:05:39下單前核准。原49.85元失效價已被12/7完成日線低點46.25、收盤46.8跌破；當時12股AI持股均可賣。屬原計畫失效後的風險退出。複核89.8元損失是依假設費稅的估計，**實收費稅與實現淨損益尚未獨立核實**。[持倉判斷與原理由](execution_and_health.json)、[複核及交接](approval_trace.json)

昨日12/7的49.1元賣單0股成交，舊帳本現列EXPIRED；今日為不同decision的新賣單，不能把今日成交當成昨天已完成。本報告沒有另行取得可宣稱券商最終失效回報的事件，只描述舊帳本狀態。[跨日委託分離](previous_day_order_transition.json)、[昨日收盤報告](../../2026-12-07/postclose_140013/README.md)

最新補充對帳中3707的AI及券商股數均0，AI正持股清單為空，未決0筆。這不是整個證券帳戶沒有人工持股的宣告。[持股核對](filled_position_reconciliation.json)、[AI持倉摘要](existing_ai_positions.json)

## 版本與程序：當日曾正常交接

本次由Windows排程Action.WorkingDirectory、CIM命令、runtime-audit及supervisor_status重新確認checkout為`modular-strategy-skills`，分支 **codex/modular-strategy-skills**。報告前HEAD **6a35e9031d84a1238b64fe303826678ec6e48fc6**，目前載入原碼 **85ad181d94783bdc07c4b1f19b0e8839627e641d**；後者之後為部署文件，內容指紋 **a8af112d7096ded2321153389328d501ef3ab3f274d5ffe9602aae04d6df04d7** 與實際程式一致。

目前監督 **PID20688**、交易 **PID18592**，父子、run_id、命令中的原帳戶／資料集／狀態路徑及排程目錄皆相符。desired_running=true、read_only=false、executor_enabled=true表示原自動交易意圖仍啟用，不能取代帳務閘門。

11:52:24舊PID32728正常exit0，11:53開始新程序。部署報告記錄11:56:57曾AUTOMATION_ACTIVE、7項全過；收盤仍反覆等待帳務，**不是整天都7項通過**。本次僅讀取交接證據，沒有啟停或更新程式。當日正常交接1次，沒有記憶體超限恢復或非零退出證據。[版本時間線](version_timeline.json)、[程序與owner](runtime_verification.json)、[退出及啟動事件](memory_recovery.json)、[既有部署報告](../../../rolling_deployment_20261208/README.md)

Windows排程Running、IgnoreNew，保存原始LastTaskResult **2147946720**。本次另以排程COM running instance確認EnginePID對應唯一監督，再核對實際子程序及心跳，將其評估為與忽略重複觸發相容；**沒有將錯誤碼本身當成成功證據**。[排程與程序證據](runtime_verification.json)

## 新版規則與實機驗收的界線

目前綁定帳戶設定 **rolling-plan-20261207-v1**，SHA256 **2d1100823249120d94093a9f92c0545b6625284261c83a39ba9128636da60d08**。已讀回設定內容：S05前五日漲幅上限25%、相對前收-3%至+4%、不得低於前一完成日低點，4%模型失效、8%模型目標；原費稅、價差、ATR、淨利、配置與風險檢查仍在。

部署內容另包含PROFIT／RISK退出意圖、最後獲利檢查，以及未成交退出先撤單、待券商確認後重審的流程。部署報告列出1,245項隔離回歸通過；本次沒有重跑測試或製造實盤驗收單。

**新版啟動後沒有新的模型呼叫或正式委託**；今天3707成交早於部署。因此不能以這筆成交驗收新版獲利退出防護、撤單重審或新S05計畫的實盤效果。研究回測及隔離測試也不等於未來獲利證明。[目前契約與實際綁定設定](decision_contract.json)、[正式設計](../../../../docs/ROLLING_TRADE_REVISION.md)、[版本分段](version_timeline.json)

## 額度與未新買的原因

核心最近成功對帳保存budget_status=READY、額度 **10,000元**、AI已占用0、買進圈存0；但runtime在讀取失敗後的有效預算為 **0、budget_ready=false**。兩個來源與時間分開保留：前者是舊成功快照，後者是受阻時暫停新買的狀態，不能混稱目前有10,000元可立即買進。最低保留5,000元、AI上限10,000元、每日買進上限30,000元未放寬。[核心摘要](summary.json)、[程序／帳務核對](runtime_verification.json)

全日截至快照只有 **2次已保存模型呼叫**：舊程序的持倉退出1、下單前複核1，均VALID、無模型傳輸ERROR。研究員0、反證員0、配對0、READY0；沒有新買WATCH／REJECT票可統計。研究契約檔是目前版本，沒有用新契約倒填早上舊版決策。[呼叫紀錄](research_decisions.json)、[逐次複核](approval_trace.json)

今日以12/7完成日線掃描1992檔，8檔訊號加種子聯集11檔；292檔STALE_OR_GAPPED_HISTORY。盤前14輪、盤中113輪全候選數值掃描，研究子集0輪。盤中重複狀態計數為MODULAR_STRATEGY_WAIT1158、SCREENED_OUT85，不能當成獨立機會數。

主要阻擋為有效非試撮行情不足／過期、未輪到當批、MODULAR_HOLD、MODULAR_BLOCK_ENTRY及流動性不足。帳務閘門另有實際阻擋，但不能把所有沒有BUY都歸於它。沒有已雙方核准而交接遺漏的新買packet。[日線搜尋](daily_selection.json)、[各階段分母與原因](candidate_coverage.json)、[數值輪](cycles_and_feed.json)、[逐檔補充快照](candidate_snapshot.json)、[交接查核](execution_paths.json)

## 行情、覆蓋與錯誤

收盤13:30:56最新批次10檔全部LAST_KNOWN、當批有效0，不能當作整天行情為0。今日歷史12檔有LIVE觀測，補充輪替attempted11/11、valid_seen11/11；既有持倉等額外標的、有限歷史及搜尋池的分母不同，不等於全市場持續即時覆蓋。當日市場活動另用[盤中已存非試撮報價](../intraday_113147/quote_quality.json)交叉確認。[最新行情品質](quote_quality.json)、[覆蓋限制](candidate_coverage.json)

08:30跨日重建有一次LeaveMonitor=9999，後續連線返回0，之後已取得今日非試撮行情；不能用該單一盤前事件斷言整天行情故障。新程序native計數只涵蓋本次run，不把舊程序計數合併冒充新程序活動。[跨日與連線選定事件](quote_recovery_observation.json)

本日主要未解事項為帳務讀取反覆逾時及刷新節奏未穩定滿足新鮮度閘門；新版交易規則仍缺實盤機會與執行驗收。程式仍在、沒有未決，不能代替這些問題已修復的證據。

## 匯出與發布界線

各SQLite以mode=ro、BEGIN取得讀取交易；跨資料庫與檔案不是共同原子快照。補充持倉、設定、候選及發布核對各有自己的觀測時間，不回推為核心時點全部已知。本次沒有券商登入／查詢、模型呼叫、測試下單、撤單、啟停程式、變更設定或帳本；只匯出既有紀錄。

只提交本次資料夾；.env、帳號、憑證、原始券商回覆、DB/WAL及local_data不提交。文件提交不改變載入原碼。[驗證](validation.json)、[來源與檔案SHA256](source_manifest.json)、[發布前核對](publication_runtime_check.json)
