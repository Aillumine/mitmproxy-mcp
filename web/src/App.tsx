import { useCallback, useEffect, useRef, useState } from 'react';
import { callTool, ensureSession, getJson } from './api';
import ProxyRunButton, { type PendingAction } from './components/ProxyRunButton';
import Android from './pages/Android';
import Ios from './pages/Ios';
import Mock from './pages/Mock';
import Proxy from './pages/Proxy';
import ProxyAddress from './pages/ProxyAddress';
import { resolveAndroidProxyPort } from './pages/androidState';
import {
  DEFAULT_PROXY_HOST,
  DEFAULT_PROXY_PORT,
  HEALTH_POLL_MS,
  formatProxyListen,
  isSessionExpired,
  mergeProxyView,
  nextUnauthorizedStreak,
  SESSION_EXPIRED_MESSAGE,
  systemProxyControl,
  type SystemProxy,
  startArgs,
  type HealthInfo,
  type RuntimeInfo,
} from './pages/proxyState';
import Traffic from './pages/Traffic';

const NAV = ['Traffic', 'Mock', 'Android', 'iOS', 'Proxy'] as const;

type NavId = (typeof NAV)[number];

function NavIcon({ id }: { id: NavId }) {
  const common = {
    width: 16,
    height: 16,
    viewBox: '0 0 16 16',
    'aria-hidden': true,
  } as const;
  if (id === 'Traffic') {
    return (
      <svg {...common}>
        <path fill="currentColor" d="M2 3.5h12v1.25H2zm0 4h12v1.25H2zm0 4h8v1.25H2z" />
      </svg>
    );
  }
  if (id === 'Mock') {
    return (
      <svg {...common}>
        <path fill="currentColor" d="M3 8.5 9.5 2l-.75 5H13L6.5 14l.75-5.5z" />
      </svg>
    );
  }
  if (id === 'Android') {
    return (
      <svg {...common}>
        <path
          fill="currentColor"
          d="M5.2 3.4 4.4 2.1l.9-.5.7 1.2a5 5 0 0 1 4 0l.7-1.2.9.5-.8 1.3A4.2 4.2 0 0 1 12.2 7H3.8a4.2 4.2 0 0 1 1.4-3.6zM6 5.2h.9V6H6zm3.1 0H10V6H9.1zM3.5 8h9v5.2H12V14H11v-.8H5V14H4v-.8H3.5z"
        />
      </svg>
    );
  }
  if (id === 'iOS') {
    return (
      <svg {...common}>
        <path
          fill="currentColor"
          d="M5 1.5h6A1.5 1.5 0 0 1 12.5 3v10a1.5 1.5 0 0 1-1.5 1.5H5A1.5 1.5 0 0 1 3.5 13V3A1.5 1.5 0 0 1 5 1.5zm0 1.25A.25.25 0 0 0 4.75 3v10c0 .14.11.25.25.25h6c.14 0 .25-.11.25-.25V3a.25.25 0 0 0-.25-.25H8.2a.6.6 0 0 1-.4.7H8.2a.6.6 0 0 1-.4-.7z"
        />
      </svg>
    );
  }
  return (
    <svg {...common}>
      <path
        fill="currentColor"
        d="M8 1.5A6.5 6.5 0 1 1 1.5 8 6.5 6.5 0 0 1 8 1.5zm0 1.25a5.25 5.25 0 1 0 5.25 5.25A5.25 5.25 0 0 0 8 2.75zM8 5a1.2 1.2 0 1 1-1.2 1.2A1.2 1.2 0 0 1 8 5zm0 3.1c1.4 0 2.6.6 3.3 1.5l-.9.7C9.9 9.6 9 9.25 8 9.25s-1.9.35-2.4 1.05l-.9-.7C7.4 8.7 8.6 8.1 8 8.1z"
      />
    </svg>
  );
}

type ToolEnvelope = {
  success?: boolean;
  message?: string;
};

export default function App() {
  const [page, setPage] = useState<NavId>('Traffic');
  const [focusMockId, setFocusMockId] = useState<string | null>(null);
  const [sessionReady, setSessionReady] = useState(false);
  const [running, setRunning] = useState<boolean | null>(null);
  const [runtimePort, setRuntimePort] = useState(DEFAULT_PROXY_PORT);
  const [listenHost, setListenHost] = useState(DEFAULT_PROXY_HOST);
  const [portInput, setPortInput] = useState(DEFAULT_PROXY_PORT);
  const [captureTarget, setCaptureTarget] = useState('');
  const [systemProxy, setSystemProxy] = useState<SystemProxy | null>(null);
  const statusRevision = useRef(0);
  const [pending, setPending] = useState<PendingAction>(null);
  const busy = pending !== null;
  const [sessionExpired, setSessionExpired] = useState(false);
  const [actionBanner, setActionBanner] = useState<string | null>(null);
  const portTouchedRef = useRef(false);
  const runtimePortRef = useRef(runtimePort);
  const listenHostRef = useRef(listenHost);
  const captureTargetRef = useRef(captureTarget);
  runtimePortRef.current = runtimePort;
  listenHostRef.current = listenHost;
  captureTargetRef.current = captureTarget;

  useEffect(() => {
    let cancelled = false;
    void ensureSession()
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setSessionReady(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const refreshStatus = useCallback(async (streak: number): Promise<number> => {
    const revision = statusRevision.current;
    const health = await getJson<HealthInfo>('/v1/health');
    const next = nextUnauthorizedStreak(streak, health.status);
    if (isSessionExpired(next)) {
      setSessionExpired(true);
      return next;
    }
    setSessionExpired(false);
    if (!health.data) return next;
    const runtime = await getJson<RuntimeInfo>('/v1/runtime');
    if (runtime.status === 401) {
      const runtimeStreak = nextUnauthorizedStreak(next, 401);
      if (isSessionExpired(runtimeStreak)) setSessionExpired(true);
      return runtimeStreak;
    }
    // An older poll must not undo a successful switch or restore stale rows.
    //
    // 切换前发出的状态轮询可能迟到，不能让它恢复旧开关状态和已隐藏流量。
    if (revision !== statusRevision.current) return next;
    setSystemProxy(health.data.system_proxy ?? null);
    const view = mergeProxyView(health.data, runtime.data, {
      host: listenHostRef.current,
      port: runtimePortRef.current,
      captureTarget: captureTargetRef.current,
    });
    setRunning(view.running);
    setListenHost(view.host);
    setRuntimePort(view.port);
    setCaptureTarget(view.captureTarget);
    if (!portTouchedRef.current) setPortInput(view.port);
    return next;
  }, []);

  useEffect(() => {
    if (!sessionReady) return;
    let cancelled = false;
    let streak = 0;
    let timer = 0;
    let inFlight = false;

    async function tick() {
      if (cancelled || inFlight) return;
      inFlight = true;
      try {
        streak = await refreshStatus(streak);
      } catch {
        if (!cancelled) setActionBanner('control unavailable');
      } finally {
        inFlight = false;
        if (!cancelled) {
          timer = window.setTimeout(() => void tick(), HEALTH_POLL_MS);
        }
      }
    }

    void tick();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [sessionReady, refreshStatus]);

  const control = systemProxy?.platform
    ? systemProxyControl(systemProxy, running === true, captureTarget)
    : null;

  async function toggleSystemProxy() {
    if (!systemProxy || busy) return;
    setPending('system');
    setActionBanner(null);
    statusRevision.current++;
    try {
      const response = await fetch('/v1/ui/system-proxy', {
        method: 'PUT',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: !systemProxy.enabled && !systemProxy.needs_restore }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '系统代理切换失败');
      setSystemProxy(data);
    } catch (err) {
      setActionBanner(err instanceof Error ? err.message : '系统代理切换失败');
    } finally {
      statusRevision.current++;
      setPending(null);
    }
  }

  async function toggleProxy() {
    if (running === null || busy || sessionExpired) return;
    const tool = running ? 'proxy_stop' : 'proxy_start';
    const args = running ? { port: runtimePort } : startArgs(portInput, false, captureTarget);
    setPending(running ? 'stop' : 'start');
    setActionBanner(null);
    try {
      const result = await callTool<ToolEnvelope>(tool, args);
      if (result.success === false) {
        setActionBanner(result.message ?? `${tool} failed`);
      }
    } catch (err) {
      setActionBanner(err instanceof Error ? err.message : `${tool} failed`);
    }

    // Discard polls started before the command completed so a late reply cannot flip the action back.
    //
    // 之前启停期间的旧轮询可能覆盖新状态。命令结束后重新确认，避免按钮切回错误的操作。
    statusRevision.current++;
    setRunning(null);
    try {
      await refreshStatus(0);
    } catch (err) {
      setActionBanner(err instanceof Error ? err.message : 'control unavailable');
    } finally {
      setPending(null);
    }
  }

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">Mitm</div>
        <nav aria-label="Workspace">
          {NAV.map((item) => {
            const active = page === item;
            return (
              <button
                key={item}
                type="button"
                className={active ? 'nav-item active' : 'nav-item'}
                aria-current={active ? 'page' : undefined}
                onClick={() => setPage(item)}
              >
                <NavIcon id={item} />
                {item}
              </button>
            );
          })}
        </nav>
      </aside>
      <div className="main">
        <header className="topbar">
          <span className={running ? 'status-dot on' : 'status-dot'} aria-hidden="true" />
          <span className="mono" title="当前设备连接地址（代理监听所有网卡）">
            {formatProxyListen(listenHost, runtimePort)}
          </span>
          <label className="topbar-port-label" htmlFor="proxy-port">端口</label>
          <input
            className="toolbar-input topbar-port"
            id="proxy-port"
            disabled={running !== false || busy}
            type="number"
            min={1}
            aria-label="proxy port"
            value={running ? runtimePort : portInput}
            onChange={(event) => {
              portTouchedRef.current = true;
              setPortInput(Number(event.target.value) || DEFAULT_PROXY_PORT);
            }}
          />
          <div className="system-proxy">
            {systemProxy && control && (
              <button
                type="button"
                role={systemProxy.needs_restore ? undefined : 'switch'}
                aria-checked={systemProxy.needs_restore ? undefined : systemProxy.enabled}
                title={control.hint}
                disabled={busy || sessionExpired || control.disabled}
                onClick={() => void toggleSystemProxy()}
              >
                {control.label}
                {!systemProxy.needs_restore && <span className="switch-track" aria-hidden="true" />}
              </button>
            )}
          </div>
          <ProxyRunButton
            running={running}
            pending={pending}
            sessionExpired={sessionExpired}
            onToggle={toggleProxy}
          />
        </header>
        {sessionReady ? <ProxyAddress port={runtimePort} onHost={setListenHost} /> : null}
        {sessionExpired ? <p className="page-banner warn-banner">{SESSION_EXPIRED_MESSAGE}</p> : null}
        {actionBanner && !sessionExpired ? <p className="page-banner warn-banner">{actionBanner}</p> : null}
        <section className="workspace" aria-label={page}>
          {!sessionReady ? (
            <p className="workspace-placeholder muted">Connecting…</p>
          ) : page === 'Traffic' ? (
            <Traffic
              showComputer={Boolean(systemProxy?.enabled)}
              onOpenMock={(id) => {
                setFocusMockId(id);
                setPage('Mock');
              }}
            />
          ) : page === 'Mock' ? (
            <Mock
              focusMockId={focusMockId}
              onFocusConsumed={() => setFocusMockId(null)}
            />
          ) : page === 'Android' ? (
            <Android proxyPort={resolveAndroidProxyPort(running === true, runtimePort, portInput)} />
          ) : page === 'iOS' ? (
            <Ios />
          ) : page === 'Proxy' ? (
            <Proxy />
          ) : (
            <p className="workspace-placeholder muted">{page}</p>
          )}
        </section>
      </div>
    </div>
  );
}
