# 模組化策略 Skills：2026-11-29 交付與驗證

## 基底評估

本次讀取使用者提供的構想檔，其 SHA256 為 `f1fea7b7fac06f1a12ad95311b612eca7d002045d80651ab2818498feb5433de`。

檢查 STOCKLLM 工作樹、遠端分支與既有研究模組後，選擇從 `codex/production-trading-skill` 的 `f39af3b` 建立 `codex/modular-strategy-skills`，再合併 FLOW 最新 `eb72c5d`，合併提交為 `1eacace`。兩個衝突分別是 pipeline 同時需要 Skill 與 decision_quality 的匯入，以及 state 同時需要 trading_skill_profiles 與 execution_paths；兩者均保留。

production 分支已有正式流程、Skill 注入與多套隔離研究，適合作擴充基底，但不具備此次五種策略的獨立量化 evaluator。新引擎放在選股後的證據／決策層，使用獨立研究入口。另檢查 `nisa` 工作區，其根目錄是 OCR 工具，內含標為 ONLYSIMULATION 的舊交易原型，未選為本次整合基底。

## 本次完成

- S01～S05 與 S06 假突破濾網，各有 SKILL.md、config.yaml、evaluator.py、test_strategy.py。
- 固定觀察名單、個股版本化 profile、參數驗證、退出優先於進場與 LLM 僅可否決進場的介面。
- 完成日線、來源可知時間、歷史缺棒、資料新鮮度、股數單位與有效股本檢查；壞歷史不會抹去可觀測的 S01 退出訊號。
- observe、按時間重播及逐一移除 Skill 的 ablation。保留輸入、有效設定、原碼、雜湊與結果，不覆寫既有 run。
- 唯讀 FLOW 日線／已匯出群益行情 adapter；不將零股量當全市場量，不推測缺失漲停價。
- 更新 Windows／Linux 研究 CI 與實盤基底回歸 CI 的新分支觸發。

## 驗證

新增測試最終單獨執行：**34 項全部通過**，含六組策略測試與整合、未來資料隔離、個股版本、來源變更、壞數值隔離、輸出不覆寫、模組隔離及 FLOW 快取 adapter 測試。

完整回歸第一輪未綁定 worktree 資料目錄，因此被既有啟動防護拒絕。建立無憑證、空測試資料庫與設定的獨立 `research-runs/offline-test-state` 後，第二輪執行 1,174 項，留下兩個環境問題：隔離根目錄未複製 strategies，以及測試時新增 tracked 原碼造成父子程序指紋不同。補齊策略檔、固定原碼後，在 Windows／Python 3.14.6 執行最終完整回歸：**1,177 項全部通過，198.449 秒**，包含最終 34 項新測試。沒有放寬程式防護或刪除失敗測試。[結果摘要](full-tests-summary.txt)

合成 demo 已執行。S01=SELL、S03=FORCE_EXIT、S06=BLOCK_ENTRY 時，最終選擇 S03；移除 S03 的 ablation 變為 S01 SELL。委託與成交均為零。詳見 [demo-summary.json](demo-summary.json)；此資料來自合成 fixture，不是歷史市場收益。

## 交付邊界

這是可執行的第一階段影子決策雛形。尚未自動呼叫 LLM、接入常駐排程、建立 Paper 成交／帳戶狀態或接管正式下單。未執行真實歷史績效回測、walk-forward、成熟 forward paper、交易成本收益比較或盈利驗證。現有的 Paper 與正式執行模組仍是後續接點，不能把其原有能力當成本次新引擎已整合完成。

S03 仍需實際全市場量與當時有效股本，S04 需要足夠長的已完成歷史。預設 2330 為示例名單；個股範例參數沒有適配或收益證據。下一步是用既有選股結果凍結真正名單，累積同條件影子觀測，再接隔離 Paper 成交及原風控。

操作與完整資料契約見 [模組說明](../../research/strategy_skills/README.md)。
