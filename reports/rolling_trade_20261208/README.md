# 近期交易滾動修正研究：2026-12-01 至 2026-12-07

本研究依使用者要求暫不以擬合風險排除試驗；事後挑選與逐日滾動結果分開列示。

後續已獲部署授權；本頁保留離線研究的界線，實盤修正與啟動結果另見 [修正版部署](../rolling_deployment_20261208/README.md)。
研究位於獨立分支，未修改正式程式／帳本／設定，未呼叫券商或模型，沒有送撤單。

## 已確認成交與原策略結果

四筆已平倉按假設費稅估計合計 -39.10 元；含未平倉部位依普通交易日線收盤及滑價估計的清算變動 -118.10 元。後者不是已實現損益，亦非正式帳戶報酬率。

| 股票 | 買入 | 賣出 | 股數 | 費稅後估計 |
|---|---:|---:|---:|---:|
| 2449 | 200.5 | 203.0 | 3 | 3.50 |
| 3481 | 36.25 | 36.35 | 19 | -3.10 |
| 4577 | 102.5 | 90.0 | 3 | -40.50 |
| 3023 | 279.5 | 281.5 | 3 | 1.00 |

## 同一資金條件的策略比較

原正式成交不與模擬成交混算。以下控制組是結構價位的數值代理，並非重現原 LLM 的買賣決策。所有模擬使用普通交易日線 OHLC，不能當作當時零股可成交的證明。

| 方案 | 淨值變動（含浮動估值） | 已平倉淨利 | 平倉筆數 | 最大回撤 |
|---|---:|---:|---:|---:|
| cross_no_trail | 150.75 | 232.75 | 6 | 81.50 |
| rebound_balanced | 138.20 | 138.20 | 5 | 21.80 |
| trend_patient | 125.45 | 266.55 | 8 | 153.80 |
| trend_tight | 88.15 | 189.65 | 7 | 180.55 |
| cross_allocation_2000 | 74.30 | 193.70 | 6 | 118.90 |
| cross_balanced | 66.75 | 178.75 | 6 | 111.50 |
| cross_profit_floor_25 | 66.75 | 178.75 | 6 | 111.50 |
| rebound_tight | 31.50 | 31.50 | 5 | 59.75 |
| cross_patient | 29.00 | 113.40 | 5 | 101.90 |
| rebound_patient | 23.20 | 23.20 | 5 | 65.30 |
| trend_balanced | 2.50 | 42.70 | 8 | 224.40 |
| cash_control | 0.00 | 0.00 | 0 | 0.00 |
| pullback_patient | -4.70 | 131.60 | 8 | 272.30 |
| pullback_tight | -32.20 | 69.30 | 8 | 278.90 |
| pullback_balanced | -43.00 | 46.00 | 8 | 310.80 |
| structural_control | -130.90 | -123.30 | 3 | 207.00 |
| breakout_tight | -173.70 | -60.00 | 5 | 173.70 |
| cross_tight | -217.60 | -146.20 | 7 | 262.40 |
| breakout_patient | -277.10 | -139.75 | 8 | 277.10 |
| breakout_balanced | -388.45 | -221.75 | 7 | 388.45 |
| 逐日滾動（不看當日結果） | -143.20 | -2.10 | 7 | 188.10 |

## 第二輪：限制策略切換與零股報價驗證

第一輪每日追逐最佳策略的結果並未改善，因此新增最低觀察日、優勢差額及最短保留期。下表控制器參數亦為本期間事後比較，並非額外樣本。各日選型仍只讀前日以前資料。

| 觀察日／優勢元／保留日 | 淨值變動 | 已平倉淨利 |
|---|---:|---:|
| 4／100／3 | 91.75 | 178.75 |
| 2／50／2 | -63.55 | 37.95 |
| 3／50／3 | -143.20 | -2.10 |
| 3／100／3 | -143.20 | -2.10 |
| 3／150／3 | -143.20 | -2.10 |

以下改以當時實際收到的有效零股 ask 入場、後續 bid 退出；決策時間用 received_at，隔日才能賣。深度及排隊未知，仍是報價支持情境；快照稀疏會漏掉期間停損或目標，期末過期估值另列。不可把這層結果當作日線模擬已獲券商驗證。

| 零股報價方案 | 診斷估值變動 | 平倉淨利 | 平倉筆數 | 驗證狀態 | 期末估值非當日的股票 |
|---|---:|---:|---:|---|---|
| rebound_tight | 24.60 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3583,5243,5425 |
| cross_tight | 20.10 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3293,3583,4938 |
| rebound_balanced | 9.50 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3260,3583,3264 |
| cross_balanced | 7.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3305,3293,3260 |
| cross_no_trail | 7.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3305,3293,3260 |
| cross_profit_floor_25 | 7.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3305,3293,3260 |
| cross_allocation_2000 | 7.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3305,3293,3260 |
| pullback_patient | 0.15 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 5230,1476 |
| cash_control | 0.00 | 0.00 | 0 | NO_TRADES | 無 |
| trend_tight | 0.00 | 0.00 | 0 | NO_TRADES | 無 |
| pullback_tight | 0.00 | 0.00 | 0 | NO_TRADES | 無 |
| breakout_tight | 0.00 | 0.00 | 0 | NO_TRADES | 無 |
| pullback_balanced | -0.15 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 5230,1476 |
| structural_control | -1.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3264,3515,3675 |
| rebound_patient | -3.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3260,3583,3264 |
| cross_patient | -9.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 3305,3260,3264 |
| breakout_patient | -12.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 6667 |
| breakout_balanced | -17.00 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 6667 |
| trend_patient | -20.85 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 5230,1476,3023 |
| trend_balanced | -30.65 | 0.00 | 0 | INSUFFICIENT_EXIT_COVERAGE | 5230,1476,3023 |

## 每日怎麼修正

事後最佳方案：`cross_no_trail`。逐日滾動只讀取決策日之前最多十個已完成觀測日的淨值變化，扣除半數區間回撤選型；含當時已知浮損。樣本不足兩日用 cross_balanced。已持倉保留進場時的退出規則，新選型只套用新買入，不用今天結果改寫今天決策。

| 決策日 | 新買採用方案 | 最晚可用結果日 |
|---|---|---|
| 2026-12-01 | cross_balanced | 不足，使用預設 |
| 2026-12-02 | cross_balanced | 不足，使用預設 |
| 2026-12-03 | trend_tight | 2026-12-02 |
| 2026-12-04 | trend_patient | 2026-12-03 |
| 2026-12-07 | trend_patient | 2026-12-04 |

## 固定實際買進，改變退出

固定已確認的買價及股數；從下一交易日才允許退出。以下均為普通交易日線代理、包含未成熟期末估值，並非重新確認的券商成交。

| 退出版本 | 五檔合計情境損益 |
|---|---:|
| original_levels | -158.30 |
| tight_3pct | -92.50 |
| trail_2pct | -107.50 |
| avoid_extended_trail | -80.20 |

## 當時未買候選與替代策略

candidate_audit.csv 逐一列出原候選的可用策略或排除原因，連缺資料、沒有適用策略的候選也保留。candidate_opportunities.csv 另外保存可評分候選日、是否屬原候選池、當時狀態、各策略結果及行情證據覆蓋。下表為事後按結果挑出的例子，只用於找假說，不能與受資金限制的組合結果相加，也不是當時能挑中它們的績效。

| 日期 | 股票 | 原候選池 | 事後最佳假說 | 情境結果 | 退出狀態 | 當日有效零股快照數 |
|---|---|---|---|---:|---|---:|
| 2026-12-03 | 6614 | 否，擴大搜尋 | trend_balanced | 149.80 | CLOSED_PROXY | 0 |
| 2026-12-01 | 2484 | 是 | cross_allocation_2000 | 130.80 | CLOSED_PROXY | 2 |
| 2026-12-01 | 4768 | 是 | cross_allocation_2000 | 126.00 | CLOSED_PROXY | 2 |
| 2026-12-01 | 6187 | 是 | cross_balanced | 124.00 | CLOSED_PROXY | 1 |
| 2026-12-03 | 6643 | 是 | cross_allocation_2000 | 121.50 | CLOSED_PROXY | 0 |
| 2026-12-01 | 6140 | 否，擴大搜尋 | pullback_balanced | 121.10 | CLOSED_PROXY | 0 |
| 2026-12-01 | 2471 | 是 | cross_allocation_2000 | 118.50 | CLOSED_PROXY | 0 |
| 2026-12-03 | 4542 | 是 | cross_balanced | 117.50 | CLOSED_PROXY | 0 |
| 2026-12-01 | 7795 | 是 | cross_balanced | 115.00 | CLOSED_PROXY | 8 |
| 2026-12-03 | 2468 | 是 | cross_allocation_2000 | 114.40 | CLOSED_PROXY | 0 |
| 2026-12-01 | 7765 | 是 | trend_tight | 114.00 | CLOSED_PROXY | 0 |
| 2026-12-01 | 2312 | 是 | cross_patient | 111.00 | CLOSED_PROXY | 23 |
| 2026-12-01 | 6834 | 是 | cross_tight | 110.60 | CLOSED_PROXY | 0 |
| 2026-12-01 | 6690 | 是 | cross_balanced | 103.00 | CLOSED_PROXY | 1 |
| 2026-12-03 | 6108 | 是 | cross_allocation_2000 | 99.85 | CLOSED_PROXY | 0 |
| 2026-12-01 | 8155 | 是 | cross_balanced | 96.00 | CLOSED_PROXY | 1 |
| 2026-12-01 | 4906 | 是 | cross_allocation_2000 | 93.00 | CLOSED_PROXY | 1 |
| 2026-12-01 | 6213 | 是 | cross_tight | 91.00 | CLOSED_PROXY | 2 |
| 2026-12-01 | 3715 | 否，擴大搜尋 | breakout_balanced | 90.00 | CLOSED_PROXY | 0 |
| 2026-12-01 | 8103 | 是 | cross_allocation_2000 | 88.90 | CLOSED_PROXY | 0 |

## 成本、成交與資料邊界

- 起始現金 10,000 元、現金保留 5,000 元、最多三檔；各方案每檔上限 1,000 元，只有 allocation_2000 明確放寬至 2,000 元。單筆模型風險上限 50 元；跳空與不可當日賣出仍可能超過。
- 買賣各 0.1425% 佣金，整元無條件捨去且最低 1 元；賣出稅 0.3% 無條件進位。另各邊 10bps 滑價並依合法跳動單位取較差價。sensitivity.json 另列最低佣金 20 元、各邊 30bps。實收費稅未知。
- 賣出款在兩個後續交易日才可再用；買入當日不賣。當日高低雙觸價採先停損；移動停損只用先前完成日高點；進場當日高點不作移動停損依據。期限檢討在期滿後下一開盤執行。
- 特徵只用決策日前且當時已取得的完成日線。日內開盤作普通交易價格代理，選股時不讀該日高低收。日線有缺口就排除新買；持倉缺棒凍結估值並保留缺口。
- 原候選池用每日封存；12/1收盤檔候選為重啟後的空結果，特別改讀其保存的盤中515檔來源，不以空結果取代當日名單。
- 原始價格未還原、公司行動可比性未認證。僅五個交易日，未到期倉位以 OPEN_CENSORED_MARK 顯示，不充作已完成五日收益。
- 有效零股快照僅證明覆蓋，不證明當日開盤可買到日線代理價格；缺深度、排隊及連續行情，不推定成交。策略表與實際成交表嚴格分開。

## 可執行的研究版本

policy.py 是回歸與下一輪影子計畫共用的唯一規則來源。next_session_shadow.json 採第二輪控制器，提供依最新完成日線的候選與暫定價位，仍須下一交易日有效零股行情、當日候選刷新、原研究及正式風控複核；execution_enabled=false。這次不因樣本內最佳就自動切換正式帳戶。

另在獨立分支實作 exit-intent-v1：持倉研究明確輸出 PROFIT／RISK／NONE；獲利退出在複核前後皆按最新送單價重算費後損益，低於原最低淨利就退回重新研究。沒有 trigger 標籤也適用，風險退出仍可接受虧損，預掛停利依核准限價檢查。這修補已確認的價格一致性缺口，並不等於已改善策略獲利，尚未部署。

執行：`python -m research.rolling_trade.study --input <inputs.json.gz> --output <新目錄>` 可完全離線重現。來源與規則雜湊在 source_manifest.json、validation.json。
