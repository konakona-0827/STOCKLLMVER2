from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os
import time
import uuid
from threading import get_ident

from .capital_crosscheck import CrossCheckResult, evaluate_seq13
from .capital_session_audit import record_capital_event
from .com_lifetime import pump_events


class CapitalReplySessionError(RuntimeError):
    pass


@dataclass(frozen=True)
class SessionHealth:
    ready: bool
    local_connected: bool
    reply_state: int | None
    reply_connected: bool
    account_selected: bool
    action: str
    message: str = ""


@dataclass
class ReplySnapshot:
    replay_complete: bool = False
    all_rows: list[str] = field(default_factory=list)
    tc_rows: list[str] = field(default_factory=list)
    accounts: list[str] = field(default_factory=list)
    announcements: list[str] = field(default_factory=list)

    real_balance_rows: list[str] = field(default_factory=list)
    real_balance_complete: bool = False

    def begin_replay(self) -> None:
        """Discard the previous Reply connection's events before a fresh replay."""
        self.replay_complete = False
        self.all_rows.clear()
        self.tc_rows.clear()

    def copy(self) -> "ReplySnapshot":
        return ReplySnapshot(
            replay_complete=self.replay_complete,
            all_rows=list(self.all_rows),
            tc_rows=list(self.tc_rows),
            accounts=list(self.accounts),
            announcements=list(self.announcements),
            real_balance_rows=list(self.real_balance_rows),
            real_balance_complete=self.real_balance_complete,
        )


def load_env_file(path: str | Path, *, override: bool = False) -> Path:
    p = Path(path)
    if not p.exists():
        raise CapitalReplySessionError(f"env file not found: {p}")
    for raw in p.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if override or key not in os.environ:
            os.environ[key] = value
    return p


def find_default_env(project_root: str | Path) -> Path | None:
    root = Path(project_root)
    for p in (root / ".env", root / "掛單測試" / ".env"):
        if p.exists():
            return p
    for folder in (root, root / "掛單測試"):
        if folder.exists():
            envs = sorted(folder.glob("*.env"))
            if envs:
                return envs[0]
    return None


def find_skcom_dll(project_root: str | Path) -> Path:
    explicit = os.getenv("CAPITAL_COM_DLL", "").strip()
    if explicit:
        p = Path(explicit)
        if p.exists():
            return p
        raise CapitalReplySessionError(f"CAPITAL_COM_DLL not found: {p}")

    root = Path(project_root)
    hits = list(root.glob("CapitalAPI_2.13.59/**/x64/SKCOM.dll"))
    if not hits:
        hits = list(root.glob("**/CapitalAPI_2.13.59/**/x64/SKCOM.dll"))
    if not hits:
        raise CapitalReplySessionError(f"Cannot find x64 SKCOM.dll under {root}")

    preferred = [p for p in hits if "SKCOMVerify" not in str(p)]
    return (preferred or hits)[0]


class CapitalReplySession:
    def __init__(
        self,
        *,
        project_root: str | Path,
        user: str | None = None,
        password: str | None = None,
        account: str | None = None,
        dll_path: str | Path | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        self.session_id = uuid.uuid4().hex
        self.login_call_count = 0
        self.login_set_quote_call_count = 0
        self.user = (user or os.getenv("CAPITAL_USER_ID", "")).strip()
        self.password = (password or os.getenv("CAPITAL_PASSWORD", "")).strip()
        self.account_override = (account or os.getenv("CAPITAL_ACCOUNT", "")).strip()
        self.dll_path = Path(dll_path) if dll_path else find_skcom_dll(self.project_root)

        self.snapshot = ReplySnapshot()
        self.account: str | None = None
        self._comtypes = None
        self._sk = None
        self._skQ = None
        self._skC = None
        self._skO = None
        self._skR = None
        self._reply_conn = None
        self._order_conn = None
        self._center_conn = None
        self._connected = False
        self._owner_thread_id: int | None = None
        self._center_login_attempted = False
        self._reply_needs_reset = False
        self._reply_startup_pending = False
        self._agreement_retry_at = 0.0
        self._agreement_error = ''

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def center_login_attempted(self) -> bool:
        return self._center_login_attempted

    @property
    def reply_startup_pending(self) -> bool:
        return self._reply_startup_pending

    def connect(
        self,
        *,
        account_wait_seconds: float = 8.0,
        replay_wait_seconds: float = 20.0,
        replay_grace_seconds: float = 1.0,
    ) -> ReplySnapshot:
        if not self.user or not self.password:
            raise CapitalReplySessionError("Missing CAPITAL_USER_ID or CAPITAL_PASSWORD.")
        if self._connected:
            return self.snapshot.copy()
        if self._center_login_attempted:
            raise CapitalReplySessionError(
                "Previous Center login attempt has uncertain status; restart the Dashboard "
                "after checking the broker connection."
            )

        self._owner_thread_id = get_ident()
        import comtypes.client
        comtypes.client.GetModule(str(self.dll_path))
        import comtypes.gen.SKCOMLib as sk

        self._comtypes = comtypes.client
        self._sk = sk
        # The integrated read-only probe reproduced 3030 when SKQuoteLib was
        # created after login. Creating it before the other COM objects and
        # before Center login allowed the same Order/Reply session to subscribe.
        self._skQ = comtypes.client.CreateObject(sk.SKQuoteLib, interface=sk.ISKQuoteLib)
        self._skC = comtypes.client.CreateObject(sk.SKCenterLib, interface=sk.ISKCenterLib)
        self._skO = comtypes.client.CreateObject(sk.SKOrderLib, interface=sk.ISKOrderLib)
        self._skR = comtypes.client.CreateObject(sk.SKReplyLib, interface=sk.ISKReplyLib)
        for object_type, obj in (("SKQuoteLib", self._skQ),
                                 ("SKCenterLib", self._skC),
                                 ("SKOrderLib", self._skO),
                                 ("SKReplyLib", self._skR)):
            record_capital_event(
                self.project_root,
                session_id=self.session_id,
                call_site="CapitalReplySession.connect",
                event="COM_OBJECT_CREATED",
                object_type=object_type,
                object_id=hex(id(obj)),
            )

        state = self.snapshot

        class ReplyEvents:
            def OnReplyMessage(_self, bstrUserID, bstrMessage):
                state.announcements.append(str(bstrMessage))
                return -1

            def OnComplete(_self, bstrUserID):
                state.replay_complete = True

            def OnSolaceReplyConnection(_self, bstrUserID, nErrorCode):
                record_capital_event(self.project_root,session_id=self.session_id,
                    call_site='CapitalReplySession.ReplyEvents',event='REPLY_CONNECTION',
                    object_type='SKReplyLib',object_id=hex(id(self._skR)),
                    api_name='OnSolaceReplyConnection',return_code=int(nErrorCode))

            def OnSolaceReplyDisconnect(_self, bstrUserID, nErrorCode):
                state.replay_complete = False
                record_capital_event(self.project_root,session_id=self.session_id,
                    call_site='CapitalReplySession.ReplyEvents',event='REPLY_DISCONNECT',
                    object_type='SKReplyLib',object_id=hex(id(self._skR)),
                    api_name='OnSolaceReplyDisconnect',return_code=int(nErrorCode))

            def OnReplyClearMessage(_self, bstrUserID):
                state.begin_replay()

            def OnNewData(_self, bstrUserID, bstrData):
                raw = str(bstrData)
                state.all_rows.append(raw)
                parts = raw.split(",")
                if len(parts) >= 4 and parts[1].strip() == "TC":
                    state.tc_rows.append(raw)

            def OnReplyClear(_self, bstrMarket):
                return None

        class OrderEvents:
            def OnAccount(_self, bstrLogInID, bstrAccountData):
                raw = str(bstrAccountData)
                p = raw.split(",")
                if len(p) >= 4 and p[0].strip() == "TS":
                    acct = p[1].strip() + p[3].strip()
                    if acct and acct not in state.accounts:
                        state.accounts.append(acct)

            def OnRealBalanceReport(_self, bstrData):
                raw = str(bstrData)
                if raw.startswith("##"):
                    state.real_balance_complete = True
                else:
                    state.real_balance_rows.append(raw)

        class CenterEvents:
            def OnShowAgreement(_self, bstrData):
                # The payload may contain identity or unrelated market terms.
                # Receipt alone is not proof of securities API authorization.
                record_capital_event(self.project_root,session_id=self.session_id,
                    call_site='CapitalReplySession.CenterEvents',event='AGREEMENT_STATUS_RECEIVED',
                    object_type='SKCenterLib',object_id=hex(id(self._skC)),
                    api_name='OnShowAgreement',return_code='RECEIVED')

        self._reply_conn = comtypes.client.GetEvents(self._skR, ReplyEvents())
        self._order_conn = comtypes.client.GetEvents(self._skO, OrderEvents())
        self._center_conn = comtypes.client.GetEvents(self._skC, CenterEvents())

        # If the call or a later setup step fails, do not retry Center login
        # in this process: it may already have succeeded at the broker.
        self._center_login_attempted = True
        self.login_call_count += 1
        try:
            rc = self._skC.SKCenterLib_Login(self.user, self.password)
        except Exception as exc:
            record_capital_event(
                self.project_root,
                session_id=self.session_id,
                call_site="CapitalReplySession.connect",
                event="LOGIN_CALL",
                object_type="SKCenterLib",
                object_id=hex(id(self._skC)),
                api_name="SKCenterLib_Login",
                login_set_quote_flag="N/A",
                return_code=f"EXCEPTION:{type(exc).__name__}",
            )
            raise
        record_capital_event(
            self.project_root,
            session_id=self.session_id,
            call_site="CapitalReplySession.connect",
            event="LOGIN_CALL",
            object_type="SKCenterLib",
            object_id=hex(id(self._skC)),
            api_name="SKCenterLib_Login",
            login_set_quote_flag="N/A",
            return_code=rc,
        )
        if rc != 0:
            raise CapitalReplySessionError(f"SKCenterLib_Login failed: rc={rc}")

        rc = self._skO.SKOrderLib_Initialize()
        if rc != 0:
            raise CapitalReplySessionError(f"SKOrderLib_Initialize failed: rc={rc}")

        rc = self._skO.ReadCertByID(self.user)
        if rc != 0:
            raise CapitalReplySessionError(f"ReadCertByID failed: rc={rc}")

        rc = self._skO.GetUserAccount()
        if rc != 0:
            raise CapitalReplySessionError(f"GetUserAccount failed: rc={rc}")

        if not self.account_override:
            end = time.time() + account_wait_seconds
            while time.time() < end and not state.accounts:
                comtypes.client.PumpEvents(0.25)

        if self.account_override:
            self.account = self.account_override
        elif len(state.accounts) == 1:
            self.account = state.accounts[0]
        elif len(state.accounts) == 0:
            raise CapitalReplySessionError("No TS stock account received.")
        else:
            raise CapitalReplySessionError("Multiple TS accounts; set CAPITAL_ACCOUNT.")

        return self._complete_reply_startup(replay_wait_seconds,replay_grace_seconds)

    def _connect_reply_with_agreement_fallback(self, *, agreement_wait_seconds=3.0):
        """Refresh a failed permission lookup once, without another Center login."""
        if time.monotonic()<getattr(self,'_agreement_retry_at',0):
            return 2018

        def connect_once():
            rc=self._skR.SKReplyLib_ConnectByID(self.user)
            record_capital_event(self.project_root,session_id=self.session_id,
                call_site='CapitalReplySession._connect_reply_with_agreement_fallback',event='API_CALL',
                object_type='SKReplyLib',object_id=hex(id(self._skR)),
                api_name='SKReplyLib_ConnectByID',return_code=rc)
            return rc

        rc=connect_once()
        if rc==2018:
            # Official 2.13.59 docs also list failed status retrieval/TLS as a
            # cause of 2018. RequestAgreement queries; it cannot sign anything.
            refresh=getattr(self._skC,'SKCenterLib_RequestAgreement',None)
            refresh_rc='UNAVAILABLE'
            if callable(refresh):
                try:refresh_rc=refresh(self.user)
                except Exception as exc:refresh_rc='EXCEPTION:'+type(exc).__name__
            record_capital_event(self.project_root,session_id=self.session_id,
                call_site='CapitalReplySession._connect_reply_with_agreement_fallback',event='AGREEMENT_REFRESH',
                object_type='SKCenterLib',object_id=hex(id(self._skC)),
                api_name='SKCenterLib_RequestAgreement',return_code=refresh_rc)
            if refresh_rc==0:
                end=time.monotonic()+agreement_wait_seconds
                while time.monotonic()<end:
                    pump_events(self._comtypes,min(.25,max(0,end-time.monotonic())))
                self.snapshot.begin_replay()
                rc=connect_once()
            if rc==2018:
                self._agreement_error=f'BROKER_API_AGREEMENT_UNVERIFIED; agreement_refresh_rc={refresh_rc}; retry_after_seconds=60'
                self._agreement_retry_at=time.monotonic()+60
        if rc!=2018:
            self._agreement_error=''
            self._agreement_retry_at=0.0
        return rc

    def _complete_reply_startup(self,replay_wait_seconds=20.0,replay_grace_seconds=1.0):
        # Preserve an authenticated owner while Reply permission/replay is pending.
        # A nonzero ConnectByID is never accepted as an authorized connection.
        self.snapshot.begin_replay()
        rc=self._connect_reply_with_agreement_fallback()
        self._reply_startup_pending=rc in (0,2018)
        if rc != 0:
            detail=('; '+self._agreement_error) if rc==2018 else ''
            raise CapitalReplySessionError(f"SKReplyLib_ConnectByID failed: rc={rc}{detail}")

        end = time.time() + replay_wait_seconds
        while time.time() < end and not self.snapshot.replay_complete:
            pump_events(self._comtypes,0.25)

        if not self.snapshot.replay_complete:
            self._reply_needs_reset=True
            raise CapitalReplySessionError("No OnComplete; replay is not trustworthy.")

        end = time.time() + max(0.0, replay_grace_seconds)
        while time.time() < end:
            pump_events(self._comtypes,0.25)

        self._connected = True
        self._owner_thread_id = get_ident()
        self._reply_startup_pending=False
        self._reply_needs_reset=False
        return self.snapshot.copy()

    def pump(self, seconds: float) -> ReplySnapshot:
        self.pump_idle(seconds)
        return self.snapshot.copy()

    def pump_idle(self, seconds: float) -> None:
        """Idle dispatch does not copy the entire financial reply history."""
        if (not self._connected and not self._reply_startup_pending) or self._comtypes is None:
            raise CapitalReplySessionError("Session is not connected.")
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            pump_events(self._comtypes,min(.25,max(0,end-time.monotonic())))

    def close(self):
        """Detach callbacks and release every interface on its owning STA."""
        if self._owner_thread_id is not None and self._owner_thread_id!=get_ident():
            raise CapitalReplySessionError('Broker session cleanup must run on its COM thread.')
        self._connected=False;self._reply_startup_pending=False
        # Quote monitor is closed by BrokerRuntime before this method. No order
        # cancellation, resubmission, or modification belongs in destruction.
        close=getattr(self._skR,'SKReplyLib_SolaceCloseByID',None)
        if self._center_login_attempted and callable(close):
            try:rc=close(self.user)
            except Exception as exc:rc='EXCEPTION:'+type(exc).__name__
            record_capital_event(self.project_root,session_id=self.session_id,
                call_site='CapitalReplySession.close',event='REPLY_CLOSE',return_code=rc)
        errors=[]
        for name in ('_reply_conn','_order_conn','_center_conn'):
            connection=getattr(self,name,None)
            if connection is not None:
                try:connection.disconnect()
                except Exception as exc:errors.append(name+':'+type(exc).__name__)
                else:setattr(self,name,None)
        if errors:
            # Keep the objects and event receivers alive for another owner-thread
            # cleanup attempt, rather than release beneath an advised callback.
            raise CapitalReplySessionError('BROKER_EVENT_CLEANUP_PENDING:'+','.join(errors))
        self._skR=self._skO=self._skC=self._skQ=None
        record_capital_event(self.project_root,session_id=self.session_id,
            call_site='CapitalReplySession.close',event='COM_INTERFACES_RELEASED')

    def quote_login_context(self):
        """Expose the current COM login to a quote monitor on this same thread."""
        if self._owner_thread_id != get_ident():
            raise CapitalReplySessionError(
                "Quote monitor must run on the broker session's COM thread."
            )
        health = self.ensure_ready()
        if any(item is None for item in
               (self._comtypes, self._sk, self._skQ, self._skC, self._skR)):
            raise CapitalReplySessionError("Logged-in quote context is unavailable.")
        return self._comtypes, self._sk, self._skC, self._skR, self._skQ, health.action

    def tc_rows_copy(self) -> list[str]:
        return list(self.snapshot.tc_rows)

    def query_real_balance_rows(self, timeout_seconds: float = 10.0) -> list[str]:
        """Query current securities inventory using GetRealBalanceReport."""
        if not self._connected or not self.account:
            raise CapitalReplySessionError("Session is not connected.")
        if not hasattr(self._skO, "GetRealBalanceReport"):
            raise CapitalReplySessionError("GetRealBalanceReport is unavailable.")

        self.snapshot.real_balance_rows.clear()
        self.snapshot.real_balance_complete = False

        rc = self._skO.GetRealBalanceReport(self.user, self.account)
        if rc != 0:
            raise CapitalReplySessionError(f"GetRealBalanceReport failed: rc={rc}")

        end = time.time() + timeout_seconds
        while time.time() < end and not self.snapshot.real_balance_complete:
            pump_events(self._comtypes,0.25)

        if not self.snapshot.real_balance_complete:
            raise CapitalReplySessionError(
                "GetRealBalanceReport timed out before ## completion marker."
            )

        return list(self.snapshot.real_balance_rows)


    def reply_connection_state(self) -> int | None:
        """Return SKReplyLib_IsConnectedByID state when available.

        Observed SDK semantics:
          1 = connected
          0/2/other = not considered healthy for order execution.
        """
        if self._skR is None or not self.user:
            return None
        fn = getattr(self._skR, "SKReplyLib_IsConnectedByID", None)
        if fn is None:
            return None
        try:
            return int(fn(self.user))
        except Exception:
            return None

    def health_check(self) -> SessionHealth:
        local = bool(self._connected)
        account_ok = bool(self.account)

        if not local or self._skR is None:
            return SessionHealth(
                ready=False,
                local_connected=local,
                reply_state=None,
                reply_connected=False,
                account_selected=account_ok,
                action="LOGIN_REQUIRED",
                message="No active in-process Capital session.",
            )

        state = self.reply_connection_state()

        # If the installed DLL exposes IsConnectedByID, require state=1.
        if state is not None:
            replay_complete=bool(self.snapshot.replay_complete)
            reply_ok = state == 1 and replay_complete
            pending=state in (1,2) and not reply_ok
            return SessionHealth(
                ready=local and reply_ok and account_ok,
                local_connected=local,
                reply_state=state,
                reply_connected=reply_ok,
                account_selected=account_ok,
                action="REUSE" if reply_ok and account_ok else ("REPLAY_PENDING" if pending else "REPLY_RECONNECT_REQUIRED"),
                message=(
                    "Existing session is healthy."
                    if reply_ok and account_ok
                    else f"SKReply not ready (state={state}, replay_complete={replay_complete})."
                ),
            )

        # Older/unusual typelib: fall back to the session's established state.
        return SessionHealth(
            ready=local and account_ok and self.snapshot.replay_complete,
            local_connected=local,
            reply_state=None,
            reply_connected=bool(self.snapshot.replay_complete),
            account_selected=account_ok,
            action="REUSE" if local and account_ok and self.snapshot.replay_complete else "LOGIN_REQUIRED",
            message="IsConnectedByID unavailable; using established replay/session state.",
        )

    def _reconnect_reply_only(
        self,
        *,
        replay_wait_seconds: float = 20.0,
        replay_grace_seconds: float = 0.5,
    ) -> None:
        """Reconnect SKReply only. This deliberately does NOT call SKCenterLib_Login."""
        if self._skR is None or self._comtypes is None:
            raise CapitalReplySessionError(
                "Cannot reconnect SKReply without an existing logged-in session."
            )

        if getattr(self,'_reply_needs_reset',False):
            close=getattr(self._skR,'SKReplyLib_SolaceCloseByID',None)
            if not callable(close):
                raise CapitalReplySessionError('Reply reset requires SKReplyLib_SolaceCloseByID; restart required.')
            rc=close(self.user)
            record_capital_event(self.project_root,session_id=self.session_id,
                call_site='CapitalReplySession._reconnect_reply_only',event='API_CALL',
                object_type='SKReplyLib',object_id=hex(id(self._skR)),
                api_name='SKReplyLib_SolaceCloseByID',return_code=rc)
            if rc!=0:raise CapitalReplySessionError(f'Reply reset failed: rc={rc}')
            end=time.monotonic()+5
            while self.reply_connection_state() not in (0,None) and time.monotonic()<end:
                pump_events(self._comtypes,.1)
            if self.reply_connection_state() not in (0,None):
                raise CapitalReplySessionError('Reply reset did not disconnect; refusing another ConnectByID.')

        # ConnectByID replays historical orders again. Keeping the prior rows
        # would count the same fills once per quote-driven Reply reconnect.
        self.snapshot.begin_replay()
        rc = self._connect_reply_with_agreement_fallback()
        if rc != 0:
            self._reply_needs_reset=rc!=2018
            detail=('; '+self._agreement_error) if rc==2018 else ''
            raise CapitalReplySessionError(
                f"SKReplyLib_ConnectByID reconnect failed: rc={rc}{detail}"
            )

        end = time.time() + replay_wait_seconds
        while time.time() < end and not self.snapshot.replay_complete:
            pump_events(self._comtypes,0.25)

        if not self.snapshot.replay_complete:
            self._reply_needs_reset=True
            raise CapitalReplySessionError(
                f"Reply reconnect did not reach OnComplete (state={self.reply_connection_state()}); clean reset required."
            )

        end = time.time() + max(0.0, replay_grace_seconds)
        while time.time() < end:
            pump_events(self._comtypes,0.25)
        self._reply_needs_reset=False

    def ensure_ready(
        self,
        *,
        allow_reply_reconnect: bool = True,
    ) -> SessionHealth:
        """Ensure the current session is usable before BUY/SELL.

        Important:
        - Healthy existing session -> reuse it.
        - Reply channel disconnected -> reconnect SKReply only.
        - Never blindly call SKCenterLib_Login a second time.
        - If a full login would be required, raise and let the action fail/skip.
        """
        if getattr(self,'_reply_startup_pending',False):
            if not allow_reply_reconnect:
                raise CapitalReplySessionError('BROKER_REPLY_STARTUP_UNVERIFIED; reconnect disabled.')
            if getattr(self,'_reply_needs_reset',False):
                self._reconnect_reply_only()
                self._connected=True;self._owner_thread_id=get_ident()
                self._reply_startup_pending=False
            else:self._complete_reply_startup()
        health = self.health_check()
        if health.ready:
            return health

        if health.action=='REPLAY_PENDING':
            # State 2 means downloading, not disconnected. Never restart its
            # replay repeatedly just because OnComplete has not arrived yet.
            end=time.monotonic()+20
            while time.monotonic()<end:
                pump_events(self._comtypes,.25)
                health=self.health_check()
                if health.ready:return health
                if health.action!='REPLAY_PENDING':break
            self._reply_needs_reset=True
            if not allow_reply_reconnect:
                raise CapitalReplySessionError('Reply replay did not complete; reconnect disabled.')
            self._reconnect_reply_only()
            health=self.health_check()
            if health.ready:return health
            raise CapitalReplySessionError(f'Reply still not ready after clean reset: {health.message}')

        if (
            allow_reply_reconnect
            and health.local_connected
            and health.account_selected
            and health.action == "REPLY_RECONNECT_REQUIRED"
        ):
            self._reconnect_reply_only()
            health = self.health_check()
            if health.ready:
                return SessionHealth(
                    ready=True,
                    local_connected=True,
                    reply_state=health.reply_state,
                    reply_connected=True,
                    account_selected=True,
                    action="REPLY_RECONNECTED",
                    message="Existing login reused; SKReply channel reconnected.",
                )

        raise CapitalReplySessionError(
            f"Capital session is not ready: {health.message} "
            f"(action={health.action}, reply_state={health.reply_state})"
        )

    def get_order_report9(self) -> str:
        if not self._connected or not self.account:
            raise CapitalReplySessionError("Session is not connected.")
        try:
            return str(self._skO.GetOrderReport(self.user, self.account, 9) or "")
        except Exception as exc:
            raise CapitalReplySessionError(
                f"GetOrderReport(9) failed: {type(exc).__name__}: {exc}"
            ) from exc

    def crosscheck_seq13(self, seq13: str, *, include_report9: bool = True) -> CrossCheckResult:
        return self.order_crosschecker(include_report9=include_report9)(seq13)

    def order_crosschecker(self, *, include_report9: bool = True):
        """Capture one broker order report for a single reconciliation pass."""
        report9 = None
        if include_report9:
            try:
                report9 = self.get_order_report9()
            except CapitalReplySessionError:
                pass
        replay_rows = tuple(self.snapshot.tc_rows)
        replay_complete = self.snapshot.replay_complete

        def check(seq13: str) -> CrossCheckResult:
            return evaluate_seq13(
                seq13,
                replay_rows=replay_rows,
                replay_complete=replay_complete,
                get_order_report9=report9,
            )

        return check


def build_live_readonly_session_from_project(
    project_root: str | Path,
    *,
    env_path: str | Path | None = None,
) -> CapitalReplySession:
    root = Path(project_root)
    chosen = Path(env_path) if env_path else find_default_env(root)
    if chosen:
        load_env_file(chosen)
    return CapitalReplySession(project_root=root)
