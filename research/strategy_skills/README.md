# 模組化交易策略 Skills：第一階段決策雛形

分支：`codex/modular-strategy-skills`。這是 **Paper 影子決策研究版**，已能評估、解釋與保存訊號，尚未加入模擬成交或接管正式下單。`SkillTrading-Live.cmd` 是繼承的舊正式入口，不會自動使用本引擎；本功能從下列 Python CLI 啟動。

## 放在哪個版本最合適

| 現有版本／模組 | 已有能力 | 本次判斷 |
|---|---|---|
| `codex/new-system-tw-opportunity-flow` | 全市場篩選、雙方研究、數值經濟條件、固定限價計畫、原風控及執行器 | 保留作正式流程及 baseline；新策略放在選股後的證據層 |
| `codex/production-trading-skill` | 將已釘選、可追溯的 Skill 提示傳入 researcher／challenger／pretrade／position_exit | 最接近的基底，但主要是提示指引，尚無 S01～S05 獨立 evaluator 與個股 registry |
| `research/trading_skills` | 開源策略研究、固定候選、成本與市場規則、隔離前向 Paper 帳本 | 沿用其資料／市場邊界經驗；現有形態及抽樣研究不等同本次五個規則 |
| `research/llm_paper` | 舊正式 LLM 與額外 Skill 的同條件 Paper 比較 | 保留其既有 release、帳戶及實驗；不把新引擎混入舊版本績效 |
| `research/selection_lab`、multi-horizon | 選股排名、歷史標籤與期限研究 | 提供凍結觀察名單，與買賣時機分開驗證 |
| planned-limit / skill-control 系列 | 既有 Agent、入場研究提示與對照分支 | 較舊的實驗脈絡，沒有優於 production 分支的整合基礎 |

本分支從 production 的 `f39af3b` 建立，另外合併最新 FLOW `eb72c5d`。保留 Skill 識別及新 execution_paths 表，解決兩個合併衝突，沒有取代原帳本。

建議的長期接點：

```mermaid
flowchart LR
    A[既有市場資料與選股] --> B[凍結少量觀察名單]
    B --> C[完成日線與盤中事實]
    C --> D[共用與個股設定的量化 Skills]
    D --> E[衝突裁決與 LLM 情境審查]
    E --> F[原確定性風控]
    F --> G[既有 Paper 或正式執行器]
    D --> H[獨立版本與逐次訊號紀錄]
```

**本次完成至影子決策與紀錄**。LLM 邊界已具備「只可否決進場、不可創造訊號或覆蓋退出」的介面，但尚未自動呼叫模型。原正式風控、模擬成交與實盤接線留在後續階段，圖中的完整路徑不是已部署成果。

## 固定觀察名單與個股 Skill

先固定 3～5 檔選股結果，連同選股時間、方法及來源雜湊保存，再比較各策略的觸發、缺資料與決策差異。缺行情的候選不遞補，避免比較時換了樣本。預設 registry 的 `2330` **只是操作示例**，並非推薦或已執行選股。

每種型態一個 evaluator，共用參數放在各自的 `config.yaml`。個股差異先用 registry 的 `profiles` 表達，包含 `version`、`hypothesis` 及個別 Skill 的參數／啟用覆寫，範例在 [examples/symbol-profile.json](examples/symbol-profile.json)。不允許個股 profile 改寫退出權限或優先權。

這樣可先驗證「這檔股票是否真的需要不同條件」，避免每檔各寫一套難以比較的程式。當有充分證據需要不同判斷邏輯，再新增 evaluator、SKILL.md、config.yaml、test_strategy.py 與 registry 項目；新增策略仍需要程式審查及測試，不會執行任意檔案路徑。

## 已實作策略與裁決

| Skill | 判斷依據 | 權限／配置比例 |
|---|---|---|
| S01 | 漲幅嚴格超過 7%、未達來源提供的漲停價、已持有 | SELL；80；100% 既有部位 |
| S02 | MA20 上升、前十日無觸帶、首次回踩與收盤反彈確認 | BUY；50；30% 研究配置 |
| S03 | 高位、全市場異常量、換手嚴格超過 20% | FORCE_EXIT／禁止買入；95；100% 既有部位 |
| S04 | 低位第一波放量、二至七日縮量回調、保留結構後再放量突破 | BUY；60；50% 研究配置 |
| S05 | 已完成 MA5／MA10 向上交叉且 MA5 上升 | BUY；30；20% 研究配置 |
| S06 | 完成 K 線或已觀測盤中高點突破後回落壓力下 | 禁止新買入；70 |

比例是研究意圖，沒有換算股數或委託金額。S01 只做原始全部停利版；分批與回落停利需另開實驗。其他未指定門檻與型態定義均為未驗證假設。`config.yaml` 使用合法 YAML 1.2 的 JSON 子集，標準函式庫即可讀取。

外部風控退出 > Skill 退出 > 進場阻擋 > 買入訊號；退出不採投票制。未持倉遇 S03 會禁止買入；已持倉但可賣數為零仍保留退出意圖並標示等待。LLM 的 ALLOW 不會創造 BUY，VETO／ERROR 會阻擋買入。缺少已啟用退出規則或假突破檢查所需的事實時也阻擋新買入，並列明缺漏。

## 執行

在本分支根目錄，Python 3.11 以上、標準函式庫即可：

```powershell
# 合成案例：同時出現 S01、S03，S03 優先；不是市場回測。
python -m research.strategy_skills demo --ablations --output research-runs/strategy-demo-001

# 單次凍結觀測：snapshot schema 見下一節。
python -m research.strategy_skills observe --snapshot my-snapshot.json --registry research/strategy_skills/examples/symbol-profile.json --output research-runs/strategy-observe-001

# 已凍結、嚴格按時間遞增的 snapshot JSON 陣列；仍不模擬成交。
python -m research.strategy_skills replay --snapshot my-snapshots.json --ablations --output research-runs/strategy-replay-001

python -X utf8 -m unittest discover -s tests -p test_strategy_skill_framework.py -v
```

每次必須使用 `research-runs/` 下的新資料夾。保存原始輸入、有效 registry、逐次結果、基準原文（若輸入有提供）、移除各 Skill 的 ablation、完整版本 SHA256、原碼及雜湊；既有輸出拒絕覆寫。Ablation 只是訊號差異，並非策略績效。版本包含共用依賴、參數與 Skill 說明，改版會產生新識別。

若已有 FLOW 日線與群益 quotes，可以沿用唯讀 adapter：

```powershell
python -m research.strategy_skills observe --snapshot my-observation-header.json --flow-dataset local_data/official_market --quotes my-capital-quotes.json --output research-runs/strategy-flow-001
```

header 需含 Paper 模式、觀測時間、已核實交易日曆及需要時的模擬持倉；日線由原 FLOW loader 以原鎖與 manifest 雜湊讀取。adapter 把真實取得時間當作保守可知時間，**不回填成較早歷史發布時間**。既有來源錯誤或不足的歷史會明列／拒絕，不補棒。

adapter 只接收已匯出的 LIVE、非試撮、群益零股行情；不連線。`nRef` 只作前收參考，漲停價須用來源直接提供的 `limit_up`。零股量明標 ODDLOT_ONLY，**不能滿足 S03**；需另外提供全市場量及當時有效股本的 observations。這個缺口會顯示，不能把欄位名稱改掉就視為已驗證。FLOW 原來的約 65 根歷史也可能不足 S04，需由資料端補齊足夠完成歷史。

## Snapshot 邊界

- 頂層：`mode: PAPER_ONLY`、含時區 `at`、`calendar_verified: true`、排序且不重複的 `sessions`、`bars`、`observations`。日曆必須包含觀測日及歷史期間，不自動將週一至週五當實際交易日。
- bars：`symbol`、`date`、OHLC、正整數 `volume`、`volume_unit: shares`、`available_at`、`received_at`、64 位十六進位 `source_sha256`。發布不得早於台灣 13:30 的日線完成時間。盤中當日日線與未來棒不參與計算；已完成歷史若最新缺棒／中斷會明列問題。
- observations：`symbol`、`observed_at <= available_at <= received_at <= at`、`source_sha256`、`evidence_id`，以及實際取得的 `last_price`、`reference_price`、`limit_up`、`session_high`。目前只接受同台灣交易日、預設六十秒內的觀測；缺必要價格不推測。
- S03 額外資料：`volume_shares`、`volume_unit: shares`、`volume_scope: ALL_MARKET_COMMON_SHARES`、`listed_shares`。`share_capital_source` 需含 `effective_at`、`available_at`、`received_at`、`source_sha256`，都不得使用未來資料。分母定義固定為發行股數，不混入自由流通股數。當日完成量也不放進自己的前二十日量比基準。
- `positions`：以代碼為 key，各含模擬 `quantity` 與 `sellable_quantity`；未提供代表無 Paper 持倉。這不是正式帳本的可賣數或股權歸屬驗證。
- 可選 `risk`：逐股 `force_exit`／`block_entry` 布林，供外部已計算風控事實；可選 `llm_opinions`：逐股 ALLOW／VETO／ERROR。這些是研究輸入，不能授權實盤。
- 可選 `baseline_decisions`：同截點的既有策略原始結果及來源識別；不提供時保持空值，不合成一個假 baseline。

可用 `demo.snapshot()` 取得完整合成 schema 範例。其日曆、價格與股本均為合成資料，沒有實際投資意義。

## 後續驗證與接線

1. 凍結真正選股名單及來源，接上既有資料匯出，補全市場量、有效股本、足夠日線與公司行動標示；先累積影子決策及缺漏率。
2. 在凍結截點把同一份 Skill 事實卡交給既有 researcher／challenger，保持 baseline 同行情、同候選、同時點；模型回覆只通過 `resolve` 的受限介面，另保存原文與用量。
3. 將勝出決策接到隔離 Paper 帳戶，沿用並驗證原成本、股數、可成交深度、次次觀測成交、零股可賣限制、交割及未成交規則。禁止將 FORCE_EXIT 直接當成已成交。
4. 記錄逐 Skill 觸發及實際成交、1／3／5／10 日成熟報酬，再做扣成本、walk-forward、ablation 與市場狀態比較。個股 profile 只用前序資料調整，保留舊版本與帳戶。
5. 有足夠前向證據後，才另外評估接入既有正式風控與執行器。這次沒有啟動真實資金交易，也沒有宣稱收益改善。
