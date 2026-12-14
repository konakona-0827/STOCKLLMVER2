"""Reuse the complete STOCKLLM Dashboard; replace only discovery and control semantics."""
from datetime import datetime
import json
from pathlib import Path
from queue import Queue,Empty
import threading
import time
import tkinter as tk
from tkinter import ttk,messagebox

from dashboard import Dashboard,update_detail_text
from .candidate_explanation import display_plan,explain,research_card
from .common import TAIPEI,policy,read
from .dashboard_service import FlowViewService,STATE_LABELS,broker_read_message


class FlowDashboard(Dashboard):
    def __init__(self,root,args,*,start=True,service=None):
        from .recovery import get_probe
        self.recovery = get_probe()
        self._recovery_restart = False
        self._recovery_retry_at = 0
        self._recovery_failures = 0
        self.args=args;self.flow_ready=False;self.flow_tick=0;self.flow_rows={};self._flow_signature=None
        self.flow_events=Queue();self._last_local_poll=0;self._local_sync_at=None;self._ui_read_error=''
        self._rendered_revision=None;self._last_status_update=0;self._progress_busy=False;self._view_refresh_requested=False
        self.health_pending=False;self.health_report=None;self._health_stage='';self._health_started=0
        if service is None:
            from .live import resolve_account_root
            service=FlowViewService(resolve_account_root(args.state_root),args)
        self.controller=service.controller
        super().__init__(root,service.directory,service=service)
        from .skill_profile import load_profile
        profile=load_profile()
        mode='只讀' if getattr(args,'read_only',False) else '實盤'
        root.title(('TW Trading Skill｜' if profile.enabled else 'TW Opportunity Flow｜')+mode+'｜完整帳戶、研究與持倉管理')
        root.geometry(f'{min(1500,root.winfo_screenwidth()-20)}x{min(920,root.winfo_screenheight()-80)}')
        self.run_button.configure(text='立即更新研究')
        self.refresh_button.configure(text='健康檢查',command=self.choose_health_check)
        self.refresh_progress.configure(mode='determinate',maximum=100,value=0)
        self.action_buttons['開始自動掃描'].configure(text='啟動 FLOW',command=self.start_auto)
        self.action_buttons['停止自動掃描'].configure(text='停止 FLOW',command=self.stop_auto)
        self.action_buttons['設定持倉'].configure(text='持股歸屬／轉交 AI')
        self.action_buttons['開啟最近分析資料夾'].configure(text='開啟 FLOW 紀錄')
        self.strategy_button.configure(text='流程／費用',command=self.show_flow_policy)
        self.ai_order_button=ttk.Button(self.strategy_button.master,text='AI 順序',command=self.show_ai_order)
        self.ai_order_button.pack(side='left',padx=4,ipady=3,after=self.strategy_button)
        self.mode_selector.configure(state='disabled');self.mode_selector.pack_forget()
        self.notebook.tab(self.top_tree.master,text='型態與候選排序')
        self.notebook.tab(self.union_tree.master,text='研究判斷清單')
        self.top_tree.heading('量化分數',text='型態排序分數');self.top_tree.heading('AI 建議',text='研究狀態')
        self.union_tree.heading('建議',text='研究狀態')
        self.flow_page=ttk.Frame(self.notebook);self.notebook.add(self.flow_page,text='FLOW 全母體與研究卡')
        self.flow_summary=tk.StringVar(value='等待第一輪 FLOW 資料。')
        ttk.Label(self.flow_page,textvariable=self.flow_summary,justify='left',wraplength=1350,padding=10).pack(fill='x')
        filters=ttk.Frame(self.flow_page);filters.pack(fill='x',padx=10,pady=(0,8))
        ttk.Label(filters,text='顯示：').pack(side='left')
        self.flow_filter=tk.StringVar(value='具型態')
        selector=ttk.Combobox(filters,textvariable=self.flow_filter,state='readonly',width=18,
            values=('具型態','全部','等待研究','雙方研究通過','研究觀察','研究否決','研究計畫分歧',
                    '費後／風險未過','資料待補','公司事件待重建計畫','帳戶條件阻擋','研究錯誤'))
        selector.pack(side='left',padx=5);selector.bind('<<ComboboxSelected>>',lambda e:self.render_flow_rows())
        ttk.Label(filters,text='代號／名稱：').pack(side='left',padx=(12,0))
        self.flow_search=tk.StringVar();ttk.Entry(filters,textvariable=self.flow_search,width=20).pack(side='left',padx=5)
        self.flow_search.trace_add('write',lambda *a:self.render_flow_rows())
        ttk.Label(filters,text='選取股票看說明，雙擊查看完整研究卡。').pack(side='left',padx=12)
        grid=ttk.Frame(self.flow_page);grid.pack(fill='both',expand=True,padx=10,pady=(0,10))
        columns=('symbol','name','state','rank','entry','stop','target','qty','reason','wait')
        self.flow_tree=ttk.Treeview(grid,columns=columns,show='headings')
        labels=('代號','名稱','FLOW 狀態','排序分數','入場','失效價','目標價','股數','目前情況','重新評估條件')
        for key,label,width in zip(columns,labels,(72,105,132,85,74,74,74,78,320,320)):
            self.flow_tree.heading(key,text=label)
            self.flow_tree.column(key,width=width,minwidth=60,stretch=key in ('reason','wait'))
        y=ttk.Scrollbar(grid,orient='vertical',command=self.flow_tree.yview);x=ttk.Scrollbar(grid,orient='horizontal',command=self.flow_tree.xview)
        self.flow_tree.configure(yscrollcommand=y.set,xscrollcommand=x.set)
        grid.columnconfigure(0,weight=1);grid.rowconfigure(0,weight=1)
        self.flow_tree.grid(row=0,column=0,sticky='nsew');y.grid(row=0,column=1,sticky='ns');x.grid(row=1,column=0,sticky='ew')
        self.flow_selection=tk.StringVar()
        explanation=ttk.Label(self.flow_page,textvariable=self.flow_selection,justify='left',padding=(10,6))
        explanation.pack(fill='x',padx=10,pady=(0,6))
        self.flow_page.bind('<Configure>',lambda event:explanation.configure(wraplength=max(320,event.width-40)))
        self.flow_tree.bind('<<TreeviewSelect>>',self.update_flow_selection)
        self.update_flow_selection()
        self.flow_tree.bind('<Double-1>',self.show_research_card)
        self.health_page=ttk.Frame(self.notebook);self.notebook.add(self.health_page,text='健康檢查')
        self.health_summary=tk.StringVar(value='尚未執行健康檢查。檢查會核對券商、帳本及流程狀態；平時畫面同步不會執行這項檢查。')
        ttk.Label(self.health_page,textvariable=self.health_summary,wraplength=1350,justify='left',padding=10).pack(fill='x')
        health_grid=ttk.Frame(self.health_page);health_grid.pack(fill='both',expand=True,padx=10,pady=(0,10))
        self.health_tree=ttk.Treeview(health_grid,columns=('check','status','detail','remediation'),show='headings')
        for key,label,width in (('check','檢查項目',180),('status','結果',75),('detail','證據',650),('remediation','處理方式',450)):
            self.health_tree.heading(key,text=label);self.health_tree.column(key,width=width,stretch=key=='detail')
        for tag,color in (('PASS','#087A35'),('WARN','#8B5A00'),('FAIL','#B00020')):self.health_tree.tag_configure(tag,foreground=color)
        scroll=ttk.Scrollbar(health_grid,orient='vertical',command=self.health_tree.yview)
        horizontal=ttk.Scrollbar(health_grid,orient='horizontal',command=self.health_tree.xview)
        horizontal.pack(side='bottom',fill='x')
        self.health_tree.configure(yscrollcommand=scroll.set,xscrollcommand=horizontal.set);scroll.pack(side='right',fill='y');self.health_tree.pack(fill='both',expand=True)
        self.health_tree.bind('<Double-1>',lambda e:self.show_text('健康檢查證據',json.dumps(self.health_report or {},ensure_ascii=False,indent=2)))
        self.timing_page=ttk.Frame(self.notebook);self.notebook.add(self.timing_page,text='執行耗時')
        self.timing_summary=tk.StringVar(value='尚無新版執行計時；BUY／SELL 提案及執行時會自動記錄。')
        ttk.Label(self.timing_page,textvariable=self.timing_summary,wraplength=1350,padding=10,justify='left').pack(fill='x')
        timing_grid=ttk.Frame(self.timing_page);timing_grid.pack(fill='both',expand=True,padx=10,pady=(0,10))
        self.timing_tree=ttk.Treeview(timing_grid,columns=('stage','start','end','ms','symbol','result'),show='headings')
        for key,label,width in (('stage','階段',240),('start','開始（台灣時間）',210),('end','完成（台灣時間）',210),('ms','耗時 ms',110),('symbol','股票／側別',100),('result','結果',160)):
            self.timing_tree.heading(key,text=label);self.timing_tree.column(key,width=width,stretch=key=='result')
        timing_scroll=ttk.Scrollbar(timing_grid,orient='vertical',command=self.timing_tree.yview)
        self.timing_tree.configure(yscrollcommand=timing_scroll.set);timing_scroll.pack(side='right',fill='y');self.timing_tree.pack(fill='both',expand=True)
        try:
            report=Path(args.state)/'health/latest.json'
            if report.exists():
                self.health_report=read(report)
                if not isinstance(self.health_report,dict) or not isinstance(self.health_report.get('checks'),list):raise ValueError('HEALTH_REPORT_SCHEMA')
                self.render_health()
        except (OSError,ValueError,KeyError,TypeError):
            self.health_report=None;self.health_summary.set('先前健康檢查紀錄無法讀取，請重新執行健康檢查。')
        self.notebook.select(self.flow_page)
        if args.read_only:
            self.paper_capital_button.configure(state='disabled');self.daily_limit_button.configure(state='disabled')
            self.minimum_balance_button.configure(state='disabled')
            self.action_buttons['設定持倉'].configure(state='disabled')
            self.ai_order_button.configure(state='disabled')
        self.flow_ready=True;self.refresh()
        if start:root.after(0,self.start_auto)

    def update_live_strategy_label(self):self.live_strategy_text.set('型態＋固定計畫＋雙方研究')
    def select_decision_mode(self,*unused):pass
    def launch(self,*unused):raise RuntimeError('FLOW_UI_LEGACY_SCAN_DISABLED')
    def launch_health(self):pass  # The FLOW coordinator owns broker refreshes.

    def run_strategy_info(self,run_id,symbol):
        if isinstance(run_id,str) and run_id.startswith('health-0050-1-80-'):
            return '人工診斷／不交由 AI 管理','使用者確認的 0050／1股／80元 ROD；僅記錄與核對，不自動撤單、改價、重送或管理。'
        if isinstance(run_id,str) and run_id.startswith('tw-flow-'):
            import re
            if re.fullmatch(r'tw-flow-[0-9a-f]{28}',run_id):
                try:
                    payload=read(Path(self.args.state)/'handoffs'/(run_id+'.json'))
                    row=next(r for r in payload['recommendations'] if r['symbol']==symbol)
                    return 'TW Opportunity Flow',row.get('reason','--')
                except (OSError,ValueError,KeyError,StopIteration):pass
            for attempt in (self.last_health or {}).get('execution_attempts',[]):
                if attempt.get('run_id')==run_id and attempt.get('symbol')==symbol:
                    detail=attempt.get('detail') or {}
                    return 'TW Opportunity Flow',detail.get('analysis_reason') or (detail.get('buy_plan') or {}).get('reason','--')
            return 'TW Opportunity Flow','--'
        return super().run_strategy_info(run_id,symbol)

    def refresh(self,sync_broker=False):
        if not self.flow_ready or self.closing:return False
        if sync_broker:return self.request_health_check()
        if self.refresh_pending or self.scheduler.scan_lock.locked():return False
        self.refresh_pending=True;self._last_local_poll=time.monotonic()
        def work():
            try:self.flow_events.put(('local',self.service.refresh(sync_broker=False)))
            except Exception as exc:
                from config import redact
                self.flow_events.put(('local_error',redact(type(exc).__name__+': '+str(exc))))
        threading.Thread(target=work,name='flow-view-read',daemon=True).start()
        return True

    def update_refresh_progress(self):pass  # Local reads never run the manual-refresh animation.

    def finish_refresh(self,snapshot=None,error=None,deferred=False):
        self.refresh_pending=False
        if error:self._ui_read_error=str(error)

    def request_health_check(self):
        if self.closing or self.health_pending:return False
        if self.controller.status in ('STARTING','STOPPING'):
            self.health_summary.set('FLOW 正在啟動或停止，請待目前工作結束後執行健康檢查。')
            self.notebook.select(self.health_page);return False
        self.health_pending=True;self._health_started=time.monotonic();self._health_stage='等待原券商工作執行緒'
        self.refresh_button.configure(state='disabled',text='檢查中…');self.notebook.select(self.health_page)
        def work():
            try:
                result=self.service.check_health(progress=lambda label:self.flow_events.put(('health_stage',label)))
                self.flow_events.put(('health',result))
            except Exception as exc:
                from config import redact
                self.flow_events.put(('health_error',redact(type(exc).__name__+': '+str(exc))))
        threading.Thread(target=work,name='flow-health-check',daemon=True).start()
        return True

    def choose_health_check(self):
        if self.closing or self.health_pending:return False
        if self.args.read_only:return self.request_health_check()
        if self.controller.status in ('STARTING','STOPPING'):
            self.health_summary.set('FLOW 正在啟動或停止，請待目前工作結束後測試。');return False
        accepted=messagebox.askyesno('健康檢查範圍',
            '這次健康檢查是否包含 FLOW 與送單路徑測試？\n\n'
            '選「是」：以固定假設測試 FLOW 送單路徑，允許以下真實委託：\n0050 買進 1 股\n限價 80 元／ROD\n'
            '成交價金最多 80 元，另計手續費；可能成交，不能保證買不到。\n\n'
            '以使用者指定的假設決策測試原執行器，並非模型投資研究。\n'
            '仍須通過原帳戶、行情、額度與防重送檢查；不追價、不自動重送。\n'
            '同日已有診斷紀錄時只重新核對；盤外也嘗試交給券商收單。\n'
            '是否成為下一交易日預約單，以券商回報為準；不保證收單。\n\n'
            '選「否」：只查帳戶、帳本及系統，標示本次 FLOW 尚未測試。',
            parent=self.root,default=messagebox.NO)
        if not accepted:return self.request_health_check()
        self.health_pending=True;self._health_started=time.monotonic();self._health_stage='診斷測試：等待原執行器'
        self.refresh_button.configure(state='disabled',text='檢查中…')
        self.notebook.select(self.health_page)
        def work():
            try:
                result=self.service.test_health_order(confirmed=True,progress=lambda label:self.flow_events.put(('health_stage',label)))
                self.flow_events.put(('health',result))
            except Exception as exc:
                from config import redact
                self.flow_events.put(('health_error',redact(type(exc).__name__+': '+str(exc))))
        threading.Thread(target=work,name='flow-health-order-test',daemon=True).start()
        return True

    def _drain_flow_events(self):
        try:
            while True:
                kind,payload=self.flow_events.get_nowait()
                if kind=='local':
                    self.refresh_pending=False;self._local_sync_at=datetime.now(TAIPEI).isoformat();self._ui_read_error=''
                    if not self.closing:
                        self.result,self.positions,snapshot=payload
                        if snapshot is not None:self.last_health=snapshot
                        self.render()
                elif kind=='local_error':self.refresh_pending=False;self._ui_read_error=payload
                elif kind=='health_stage':self._health_stage=payload
                elif kind in ('health','health_error'):
                    self.health_pending=False
                    self.health_report=payload if kind=='health' else dict(checked_at=datetime.now(TAIPEI).isoformat(),status='FAIL',
                        checks=[dict(key='health_check',label='健康檢查',status='FAIL',detail=payload)])
                    if not self.closing:
                        self.refresh_button.configure(state='normal',text='健康檢查')
                        self.render_health();self.refresh()
        except Empty:pass

    def render_health(self):
        report=self.health_report or {};labels={'PASS':'通過','WARN':'需注意','FAIL':'失敗'}
        self.health_tree.delete(*self.health_tree.get_children())
        for item in report.get('checks',[]):
            self.health_tree.insert('','end',iid=item['key'],values=(item['label'],labels.get(item['status'],item['status'])+('＊' if item.get('asterisk') else ''),item['detail'],item.get('remediation','雙擊查看完整證據。')),tags=(item['status'],))
        counts={key:sum(r['status']==key for r in report.get('checks',[])) for key in labels}
        description=report.get('current_flow_test_description','本次 FLOW／實盤送單：尚未測試。')
        if (report.get('flow_execution_test') or {}).get('status')=='PASS' or any(r['key']=='diagnostic_submission' and r['status']=='PASS' for r in report.get('checks',[])):
            description='FLOW 送單路徑：通過＊（固定假設決策取得券商收單；真實研究另驗）。'
        self.health_summary.set(f'健康檢查：{labels.get(report.get("status"),"尚無結果")}｜完成 {report.get("checked_at","--")}\n'
            f'通過 {counts["PASS"]} 項、需注意 {counts["WARN"]} 項、失敗 {counts["FAIL"]} 項。｜'
            +description)

    def update_work_status(self):
        if hasattr(self.controller,'observation'):observation=self.controller.observation()
        else:observation=dict(activity={},quotes_received_at=None)
        active=(observation.get('activity') or {}).get('active',[])
        recent=(observation.get('activity') or {}).get('recent',[])
        latest={r['kind']:r for r in recent};failures=[r for r in latest.values() if r.get('error')]
        error=self.controller.error or self._ui_read_error or '；'.join(self.service.read_errors)
        if self.health_pending:
            work=f'健康檢查：{self._health_stage}（{int(time.monotonic()-self._health_started)} 秒）'
            self.health_summary.set(work+'\n券商查詢與帳本檢查在背景執行，可繼續查看其他分頁。')
        elif active:work='；'.join(f'{r["label"]}（{r["elapsed_seconds"]} 秒）' for r in active)
        elif error:work='工作異常：'+error
        elif failures:work='最近工作異常：'+failures[-1]['label']+'／'+failures[-1]['error']
        elif self.controller.running:work='等待下一個排程；本機畫面自動同步'
        else:work='FLOW 已停止；顯示最後已核對資料'
        busy=bool(self.health_pending or active)
        if busy!=self._progress_busy:
            self.refresh_progress.stop();self._progress_busy=busy
            if busy:self.refresh_progress.configure(mode='indeterminate');self.refresh_progress.start(35)
            else:self.refresh_progress.configure(mode='determinate',value=100 if self._local_sync_at else 0)
        elif not busy:self.refresh_progress.configure(value=100 if self._local_sync_at else 0)
        def clock(value):
            from .common import stamp
            try:return stamp(value).strftime('%Y-%m-%d %H:%M:%S')
            except (ValueError,TypeError):return '尚未取得'
        health=self.last_health or {}
        receipt=health.get('reconciliation_receipt') or {}
        if not busy and receipt.get('state')=='REPAIRED':work='本次發現本地差異，已依券商修正；詳見健康檢查證據'
        if not busy and (receipt.get('state') in ('UNRESOLVED','BROKER_UNVERIFIED') or health.get('inventory_display_source')):
            work='券商／帳本尚未重新核實；保留已確認資料並阻擋未核實交易'
            error=error or 'BROKER_OR_LEDGER_UNVERIFIED'
        quote_at=observation.get('quotes_received_at') or getattr(self.controller,'last_diagnostic_quotes_at',None) or health.get('position_quotes_checked_at')
        detail=f'畫面檢查 {clock(self._local_sync_at)}｜券商對帳 {clock(health.get("checked_at"))}｜行情取得 {clock(quote_at)}（台灣時間）'
        if self.health_report and not self.health_pending:
            detail+='｜健康檢查 '+{'PASS':'通過','WARN':'需注意','FAIL':'失敗'}.get(self.health_report.get('status'),'待確認')
        text=work+'\n'+detail
        if self.refresh_text.get()!=text:self.refresh_text.set(text)
        report_status=(self.health_report or {}).get('status')
        self.refresh_label.configure(foreground='#175A9C' if busy else '#B00020' if error or failures or report_status=='FAIL' else '#8B5A00' if report_status=='WARN' or receipt.get('state')=='REPAIRED' else '#184D47')

    def manual(self):
        if not self.closing:
            self.controller.request_update();self.refresh_text.set('已要求更新研究；既有研究快取與風控仍然適用。')

    def start_auto(self):
        if not self.closing:
            if self.recovery:self.recovery.manual_start()
            self._recovery_failures=0;self._recovery_retry_at=0
            self.controller.start()

    def stop_auto(self):
        if self.recovery:self.recovery.manual_stop()
        self.controller.stop()

    def recovery_tick(self):
        if not self.recovery:return
        from .recovery import intent
        if self.recovery.restart_requested():
            self._recovery_restart=True
            self.close()
        wanted=intent(self.recovery.root)
        if not wanted and self.controller.running:self.controller.stop()
        self.recovery.update(gui=True,coordinator=self.controller.coordinator,
                             controller_status=self.controller.status)
        if self.closing or not wanted:return
        moment=time.monotonic()
        if self.controller.running:
            if self.controller.status=='RUNNING':self._recovery_failures=0
            return
        previous=self.controller.coordinator
        broker=getattr(getattr(previous,'runtime',None),'broker',None)
        owner=getattr(broker,'_thread',None)
        if owner is not None and owner.is_alive():return
        if moment>=self._recovery_retry_at:
            self._recovery_failures+=1
            self._recovery_retry_at=moment+min(300,30*2**min(4,self._recovery_failures-1))
            self.controller.start()

    def configure_ai_holding(self,symbol,quantity,unit_cost):
        return self.controller.configure_position(symbol,quantity,unit_cost)

    def position_configuration_note(self):
        return '\n增加 AI 股數會記錄為使用者交接；原買進計畫未知。\n券商成本不可核實時，請輸入本次轉入股數的成本。'

    def position_settings(self):
        if self.args.read_only:
            messagebox.showinfo('只讀模式','只讀模式不變更持股歸屬。',parent=self.root);return
        super().position_settings()

    def capital_limit_requires_broker_balance(self):
        # A configured ceiling stays independent of current broker funds.
        # The refreshed BUY budget and original executor enforce the smaller amount.
        return False

    def save_minimum_balance(self):
        if not self.args.read_only:super().save_minimum_balance()

    def save_paper_capital(self):
        if not self.args.read_only:super().save_paper_capital()

    def save_daily_buy_limit(self):
        if not self.args.read_only:super().save_daily_buy_limit()

    def tick(self):
        self._drain_flow_events()
        if not self.flow_ready:
            self.root.after(100,self.tick);return
        self.recovery_tick()
        if self.closing:
            if not self.controller.running and not self.refresh_pending and not self.health_pending and not self.scheduler.scan_lock.locked():
                if self.simulation_window and not self.simulation_window.closed:self.simulation_window.close()
                self.root.destroy()
            else:self.status_text.set('正在停止 FLOW，等待已開始的查詢與模型結束；已送券商委託仍待核對。');self.root.after(100,self.tick)
            return
        self.next_health_at=float('inf')
        super().tick()  # Retain financial/configuration events, never the legacy scan scheduler.
        self.flow_tick+=1
        changed=getattr(self.controller,'view_changed',None)
        if changed is not None and changed.is_set():
            changed.clear();self._view_refresh_requested=True
        if (self._view_refresh_requested or time.monotonic()-self._last_local_poll>=5) and not self.refresh_pending:
            if self.refresh():self._view_refresh_requested=False
        if time.monotonic()-self._last_status_update>=.5:
            self._last_status_update=time.monotonic();self.update_work_status()
        status={'STOPPED':'已停止','STARTING':'正在啟動','RUNNING':'運行中','STOPPING':'正在停止','ERROR':'啟動／執行錯誤'}.get(self.controller.status,self.controller.status)
        health=self.last_health or {};summary=self.service.flow.get('summary',{})
        mode='只讀演練' if self.args.read_only else '正式執行器'
        error=self.controller.error or self.last_error
        broker_message=broker_read_message(health)
        self.status_text.set(f'{datetime.now(TAIPEI):%m/%d %H:%M:%S} 台灣時間｜{mode}｜FLOW {status}｜研究資料 {summary.get("as_of") or "待建立"}\n'
            f'券商核對 {health.get("checked_at") or "尚未核對"}｜新買可用額 {health.get("current_buy_budget_twd","待核對")}｜最近錯誤：{error or broker_message or "無"}'
            + (f'\n{broker_message}' if error and broker_message else ''))
        self.system_status_text.set('FLOW 主輪詢約30秒；全母體數值約60秒或輸入更新時重算；券商／持倉約60秒。\n'
            '每批最多3檔、兩個獨立角色；持倉各自重審60～3600秒。\n'
            '畫面依工作完成通知更新，5秒檢查補漏；健康檢查由按鈕主動執行。\n'
            f'狀態：{status}；錯誤：{error or "無"}；券商核對錯誤：{"；".join(map(str,health.get("errors") or [])) or "無"}；UI讀取錯誤：{"；".join(self.service.read_errors) or "無"}\n'
            f'CLI累計用量：{json.dumps(self.service.usage,ensure_ascii=False)}')
        self.run_button.configure(state='disabled' if self.controller.status=='STOPPING' else 'normal')
        self.action_buttons['開始自動掃描'].configure(state='disabled' if self.controller.running else 'normal')
        self.action_buttons['停止自動掃描'].configure(state='normal' if self.controller.running else 'disabled')

    def render(self):
        revision=(self.result or {}).get('_flow_view_revision') if self.flow_ready else None
        if revision is not None and revision==self._rendered_revision:return
        selections=[]
        if self.flow_ready:
            for name,index in (('top_tree',1),('union_tree',0),('position_tree',0),('broker_position_tree',1),('quote_tree',0)):
                tree=getattr(self,name);chosen={tree.item(i,'values')[index] for i in tree.selection()}
                selections.append((tree,index,chosen,tree.yview(),tree.xview()))
        super().render()
        if not self.flow_ready:return
        self._rendered_revision=revision
        self.render_timing()
        for tree,index,chosen,y,x in selections:
            selected=[i for i in tree.get_children() if tree.item(i,'values')[index] in chosen]
            if selected:tree.selection_set(selected)
            if y:tree.yview_moveto(y[0])
            if x:tree.xview_moveto(x[0])
        candidates=self.service.flow.get('candidates',[]);states={c['symbol']:STATE_LABELS.get(c['state'],c['state']) for c in candidates}
        for tree,index in ((self.top_tree,6),(self.union_tree,7)):
            for item in tree.get_children():
                values=list(tree.item(item,'values'));symbol=values[1 if tree is self.top_tree else 0]
                values[index]=states.get(symbol,'待研究');values[-1]='--';tree.item(item,values=values)
        summary=self.service.flow.get('summary',{});self.flow_rows={c['symbol']:c for c in candidates}
        counts='｜'.join(f'{STATE_LABELS.get(k,k)} {v}' for k,v in summary.get('states',{}).items())
        modular=getattr(getattr(self.controller.coordinator,'runtime',None),'modular_strategy',None)
        discovery=(modular.status.get('candidate_selection') or {}) if modular is not None else {}
        coverage=(f'日線搜尋 {discovery.get("scanned",0)} 檔｜策略觸發 {discovery.get("entry_signals",0)} 檔｜'
                  f'零股行情每批最多 {discovery.get("quote_batch_size",10)} 檔輪替；觸發後仍須費後／風險與雙方研究通過。'
                  if discovery.get('mode')=='COMPLETED_DAILY_UNIVERSE' else '固定名單研究；尚未搜尋完整市場。')
        self.flow_summary.set(f'{coverage}\n本輪候選 {summary.get("symbols_observed",0)} 檔｜資料時間 {summary.get("as_of") or "待建立"}\n{counts or "等待第一輪資料。"}')
        self.market_text.set(coverage+'\n'+counts)
        update_detail_text(self.detail,self.flow_detail())
        signature=(summary.get('as_of'),summary.get('policy_sha256'),tuple(sorted(summary.get('states',{}).items())))
        if signature!=self._flow_signature:self._flow_signature=signature;self.render_flow_rows()

    def render_timing(self):
        execution=self.service.execution or {};trace=execution.get('execution_timing') or {}
        if not trace:
            reports=execution.get('reports') or []
            trace=next((r['execution_timing'] for r in reversed(reports) if isinstance(r,dict) and r.get('execution_timing')), {}) if isinstance(reports,list) else {}
        self.timing_tree.delete(*self.timing_tree.get_children())
        if not trace:
            self.timing_summary.set('尚無新版執行計時；BUY／SELL 提案及執行時會自動記錄。健康檢查本身不會送單。');return
        from execution.timing import valid_record
        if not isinstance(trace,dict) or not isinstance(trace.get('metrics',{}),dict) or not isinstance(trace.get('events'),list) or not all(valid_record(e) for e in trace['events']):
            self.timing_summary.set('執行計時紀錄格式無法核實，請查看原始紀錄；正式委託與券商對帳仍分開顯示。');return
        labels={'flow_cycle':'整輪執行','broker_account':'券商對帳／帳本核對','broker_quotes':'券商零股行情','pretrade':'下單前模型複核',
            'position_review':'持股研究','executor_handoff':'交給原執行器','executor_pipeline':'原執行器檢查',
            'broker_balance_query':'券商餘額查詢','broker_inventory_query':'券商庫存查詢','broker_settlement_query':'交割查詢',
            'fresh_buy_balance_check':'買進前最新餘額','sdk_session_ready':'SDK 連線確認','sdk_send':'SDK 送單呼叫',
            'ledger_fill_write':'確認成交回寫','ledger_status_write':'委託狀態回寫','account_snapshot':'帳戶快照','broker_health_check':'券商健康查詢','broker_reconciliation':'券商差異修正'}
        events=trace.get('events',[]);by_id={e['sequence']:e for e in events}
        def clock(value):
            from .common import stamp
            try:return stamp(value).strftime('%m/%d %H:%M:%S.%f')[:-3]
            except (TypeError,ValueError):return '--'
        for event in events:
            if event.get('phase')=='end':
                first=by_id.get(event.get('span_start'),{})
                self.timing_tree.insert('','end',values=(labels.get(event['stage'],event['stage']),clock(first.get('at')),clock(event['at']),
                    event.get('duration_ms','--'),str(event.get('symbol') or '')+' '+str(event.get('side') or ''),event.get('error') or '完成'))
            elif event['stage']=='broker_worker_started':
                self.timing_tree.insert('','end',values=('原執行器排隊 '+str(event.get('job_kind','')), '--',clock(event['at']),event.get('queue_wait_ms','--'),'','開始執行'))
        metrics=trace.get('metrics',{})
        self.timing_summary.set(f'最近一輪：{trace.get("started_at","--")}｜合計 {trace.get("elapsed_ms","--")} ms\n'
            f'最後送單時報價年齡：{metrics.get("quote_age_at_sdk_send_seconds","尚無送單")} 秒；巢狀階段時間會重疊，請勿直接加總。\n'
            f'歷史紀錄：{trace.get("record_path") or "本輪沒有產生需保存的買賣提案"}')

    def render_flow_rows(self):
        if not self.flow_ready:return
        selected=self.flow_tree.selection();selected=selected[0] if selected else None
        self.flow_tree.delete(*self.flow_tree.get_children())
        names=self.service.names
        choice=self.flow_filter.get();search=self.flow_search.get().strip().upper()
        for symbol,c in sorted(self.flow_rows.items()):
            state=c['state'];label=STATE_LABELS.get(state,state);name=names.get(symbol,symbol)
            if search and search not in (symbol+' '+name).upper():continue
            if choice=='具型態' and not c.get('packet'):continue
            if choice=='研究錯誤' and not ('ERROR' in state or 'BACKOFF' in state):continue
            if choice not in ('具型態','全部','研究錯誤') and choice!=label:continue
            packet,route,_=display_plan(c)
            reasons,waiting=explain(c,route,packet.get('policy') or {})
            qty='無合格股數' if 'CAPITAL_OR_RISK_CAP' in route.get('blockers',[]) else (route.get('economics') or {}).get('quantity','--')
            self.flow_tree.insert('','end',iid=symbol,values=(symbol,name,label,c.get('rank_score','--'),route.get('entry','--'),
                (route.get('stop') or {}).get('price','--'),(route.get('target') or {}).get('price','--'),qty,reasons[0],waiting[0]))
        if selected and self.flow_tree.exists(selected):self.flow_tree.selection_set(selected)
        self.update_flow_selection()

    def update_flow_selection(self,event=None):
        selected=self.flow_tree.selection()
        if not selected or selected[0] not in self.flow_rows:
            self.flow_selection.set('選取一檔股票，這裡會顯示目前情況及重新評估條件。')
            return
        symbol=selected[0]
        candidate=self.flow_rows[symbol]
        packet,route,_=display_plan(candidate)
        reasons,waiting=explain(candidate,route,packet.get('policy') or {})
        name=self.service.names.get(symbol,'')
        self.flow_selection.set(f"{symbol} {name}　目前情況　{' '.join(reasons[:2])}\n"
                                f"重新評估條件　{waiting[0]}")

    def flow_detail(self):
        return ('TW Opportunity Flow：研究、模型錯誤與正式委託分開記錄。\n\n'
            '研究員／反證員的個別理由：請在「FLOW 全母體與研究卡」雙擊股票。\n\n'
            '最新流程摘要\n'+json.dumps(self.service.flow.get('summary',{}),ensure_ascii=False,indent=2)+
            '\n\n最新執行與阻擋原因\n'+json.dumps(self.service.execution,ensure_ascii=False,indent=2)+
            '\n\nCLI累計用量\n'+json.dumps(self.service.usage,ensure_ascii=False,indent=2)+
            '\n\n最近模型狀態與資料來源錯誤\n'+json.dumps(getattr(self.service,'activity',{}),ensure_ascii=False,indent=2))

    def show_research_card(self,event=None):
        selected=self.flow_tree.selection()
        if not selected:return
        symbol=selected[0]
        candidate=self.flow_rows[symbol]
        label=STATE_LABELS.get(candidate['state'],candidate['state'])
        window=self.show_text('研究卡｜'+symbol,research_card(symbol,self.service.names.get(symbol,''),label,candidate))
        ttk.Button(window,text='查看原始研究紀錄',command=lambda:self.show_text(
            '原始研究紀錄｜'+symbol,json.dumps(candidate,ensure_ascii=False,indent=2))).pack(side='bottom',pady=6)

    def show_text(self,title,content):
        window=tk.Toplevel(self.root);window.title(title);window.geometry('1050x720')
        text=tk.Text(window,wrap='word',font=('Microsoft JhengHei UI',10),padx=12,pady=10)
        scroll=ttk.Scrollbar(window,orient='vertical',command=text.yview);text.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right',fill='y');text.pack(fill='both',expand=True);text.insert('1.0',content);text.configure(state='disabled')
        return window

    def show_ai_order(self):
        """Let the user choose the review fallback order without restarting FLOW."""
        import ai_providers as ai
        root=self.service.account_root
        current=ai.load_settings(root)
        labels={name:text for name,text in ai.PROVIDERS.items()};none='（不使用）'
        by_label={text:name for name,text in labels.items()}
        window=tk.Toplevel(self.root);window.title('AI 審查順序');window.transient(self.root);window.resizable(False,False)
        body=ttk.Frame(window,padding=14);body.pack(fill='both',expand=True)
        ttk.Label(body,justify='left',wraplength=520,text=(
            '研究、下單前複核與持股退出複核依此順序呼叫；前一個失敗或額度用完（自動冷卻 30 分鐘）才改用下一個。'
            '設定立即生效，不需重啟 FLOW。純策略只能放最後，只用於入場研究與下單前複核；持股退出複核不使用純策略。'
            )).grid(row=0,column=0,columnspan=2,sticky='w',pady=(0,10))
        slots=[]
        for index in range(len(labels)):
            ttk.Label(body,text=f'第 {index+1} 順位').grid(row=index+1,column=0,sticky='w',pady=3)
            value=tk.StringVar(value=labels[current['order'][index]] if index<len(current['order']) else none)
            ttk.Combobox(body,textvariable=value,state='readonly',width=34,values=(*labels.values(),none)).grid(row=index+1,column=1,sticky='w',pady=3)
            slots.append(value)
        ttk.Label(body,text='Claude 模型').grid(row=len(labels)+1,column=0,sticky='w',pady=(10,3))
        model=tk.StringVar(value=current['claude_model'])
        ttk.Combobox(body,textvariable=model,state='readonly',width=12,values=ai.CLAUDE_MODELS).grid(row=len(labels)+1,column=1,sticky='w',pady=(10,3))
        note='目前：'+ai.describe(current)+('　（設定檔無法讀取，暫用安全預設）' if current.get('settings_error') else '')
        ttk.Label(body,text=note,foreground='#555').grid(row=len(labels)+2,column=0,columnspan=2,sticky='w',pady=(8,0))
        def save():
            chosen=[v.get() for v in slots]
            if none in chosen and any(v!=none for v in chosen[chosen.index(none):]):
                messagebox.showerror('AI 審查順序','順位中間不能留空。',parent=window);return
            order=[by_label[v] for v in chosen if v!=none]
            try:settings=ai.normalize(dict(version=1,order=order,claude_model=model.get()))
            except ValueError as exc:
                text={'AI_PROVIDER_ORDER_INVALID':'至少選一個，且不能重複。','STRATEGY_FALLBACK_MUST_BE_LAST':'純策略只能放在最後一個順位。'}
                messagebox.showerror('AI 審查順序',text.get(str(exc),str(exc)),parent=window);return
            if 'strategy' in order and 'strategy' not in current['order'] and not messagebox.askyesno('確認純策略備援',
                    '所有 AI 都失敗時，入場研究與下單前複核會改由程式依模組策略訊號與費後／風險閘門直接決定，'
                    '不經 AI 審查即可能送出實盤委託。確定啟用？',parent=window,default=messagebox.NO):
                return
            try:saved=ai.save_settings(settings,root)
            except OSError as exc:
                messagebox.showerror('AI 審查順序',f'無法儲存：{exc}',parent=window);return
            window.destroy()
            messagebox.showinfo('AI 審查順序','已儲存並立即生效：'+ai.describe(saved),parent=self.root)
        buttons=ttk.Frame(body);buttons.grid(row=len(labels)+3,column=0,columnspan=2,sticky='e',pady=(12,0))
        ttk.Button(buttons,text='儲存',command=save).pack(side='right',padx=4)
        ttk.Button(buttons,text='取消',command=window.destroy).pack(side='right')
        window.grab_set()

    def show_flow_policy(self):
        from .fees import fee_status
        p=policy();fee=fee_status(self.service.account_root)
        self.show_text('FLOW 流程與費用設定',
            f'群益電子盤中零股\n標準佣金率：{float(fee["commission_rate"])*100:g}%\n'
            f'每筆最低佣金：NT$ {fee["minimum_commission_twd"]}\n每筆資金預留：至少 NT$ {fee["cash_reserve_twd"]}，另保留既有價金緩衝。\n'
            f'來源：{fee["source_url"] or "既有明確設定"}\n{fee["limitation"]}\n\n'
            f'新買進條件\n單檔配置最多 {p["allocation_fraction"]*100:g}%；'
            f'模型損失風險最多資金 {p["maximum_position_risk_fraction"]*100:g}%。\n'
            f'費後淨收益至少 NT$ {p["minimum_net_profit_twd"]}、淨報酬至少 {p["minimum_net_return"]*100:g}%、'
            f'報酬風險至少 {p["minimum_reward_risk"]}。\n資金上限另以正式帳戶設定為準，研究不能改寫門檻。\n\n'
            '排程（台灣時間）\n08:30 補齊前日資料，18:00 更新當日日線。\n'
            '公開參考價約30秒分批輪替；完整母體數值約60秒或輸入改變時重算。\n'
            '券商與持倉約60秒；每批最多3檔、兩方獨立研究；各持倉指定60～3600秒重審。\n'
            '立即更新不跳過研究快取、價格證據或風控。')

    def close(self):
        if self.closing:return
        if self.recovery and not self._recovery_restart:
            from .recovery import windows_shutting_down
            if not windows_shutting_down():self.recovery.manual_stop('USER_WINDOW_CLOSE')
        self.closing=True;self.controller.stop()


def launch(args):
    from .live import resolve_account_root
    from .fees import correct_legacy_capital_fee,fee_status
    from state_lock import StateLease
    account_root=resolve_account_root(args.state_root)
    from config import ROOT
    if ROOT.resolve()!=account_root:raise RuntimeError('ACCOUNT_STATE_ALREADY_IMPORTED_FOR_ANOTHER_ROOT')
    with StateLease(account_root,'dashboard'):
        if not args.read_only and fee_status(account_root)['basis']=='LEGACY_RESERVE_USED_AS_COMMISSION':
            correct_legacy_capital_fee(account_root,Path(args.state)/'fee_review')
        import comtypes  # Match the original Dashboard's UI-thread COM initialization.
        root=tk.Tk();FlowDashboard(root,args);root.mainloop();return 0
