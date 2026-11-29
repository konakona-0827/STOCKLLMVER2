---
name: ma5-ma10-golden-cross
description: S05 台股 Paper 策略觀測；前一完成交易日 MA5 小於等於 MA10；最新完成日 MA5 大於 MA10 且 MA5 上升，提出輕倉買入。
metadata:
  version: 1
---

前一完成交易日 MA5 小於等於 MA10；最新完成日 MA5 大於 MA10 且 MA5 上升，提出輕倉買入。盤中價格不替代當日收盤。

量化邏輯在 [evaluator.py](evaluator.py)，可調研究假設在 [config.yaml](config.yaml)。參數檔採 JSON 語法（YAML 1.2 子集），使用標準函式庫讀取。

只解釋引擎輸出的事實、缺資料及反證。LLM 不重算指標、不把優先權或訊號當獲利機率、不撤銷退出權限。輸出是影子建議，尚未通過實際帳戶風控、可賣股數、報價深度及交易成本驗證，不代表委託或成交。

新增或修改參數時建立新版觀察紀錄；個股差異寫進 registry 的版本化 profile，不另複製整套流程。
