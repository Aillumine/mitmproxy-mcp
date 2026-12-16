export const DEFAULT_PROXY_PORT = 8888;
export const DEFAULT_PROXY_HOST = '127.0.0.1';
export const HEALTH_POLL_MS = 3000;
export const SESSION_401_LIMIT = 3;
export const SESSION_EXPIRED_MESSAGE = '会话失效，刷新页面';
export const DEVICE_PROXY_NOTE = '真机禁止系统代理';

export const THROTTLE_PROFILES = ['off', '4g', '3g', '2g', 'stall'] as const;
export type ThrottleProfile = (typeof THROTTLE_PROFILES)[number];

export const THROTTLE_LABELS: Record<ThrottleProfile, string> = {
  off: '关闭',
  '4g': '4G',
  '3g': '3G',
  '2g': '2G',
  stall: '断流（压超时）',
};

export type ThrottleInfo = {
  success?: boolean;
  profile?: string;
  label?: string;
  latency_ms?: number;
  download_kbps?: number;
  upload_kbps?: number;
  enabled?: boolean;
  message?: string;
};

export function normalizeThrottleProfile(value: unknown): ThrottleProfile {
  const key = typeof value === 'string' ? value.trim().toLowerCase() : '';
  return (THROTTLE_PROFILES as readonly string[]).includes(key)
    ? (key as ThrottleProfile)
    : 'off';
}

export function formatThrottleSummary(info: ThrottleInfo | null): string {
  const profile = normalizeThrottleProfile(info?.profile);
  if (profile === 'off') return '弱网：关闭';
  const latency = info?.latency_ms ?? 0;
  const down = info?.download_kbps ?? 0;
  const up = info?.upload_kbps ?? 0;
  return `弱网：${THROTTLE_LABELS[profile]} · ${latency}ms · ↓${down}kbps ↑${up}kbps`;
}

export type SystemProxy = {
  platform: 'macOS' | 'Windows' | null;
  enabled: boolean;
  needs_restore: boolean;
  service?: string | null;
};

export function systemProxyControl(state: SystemProxy, running: boolean, target: string) {
  const label = state.platform === 'macOS' ? 'Mac 系统代理' : 'Windows 系统代理';
  if (state.needs_restore) {
    return { label: '恢复系统代理', disabled: false, hint: '上次未能完整恢复，请重试' };
  }
  if (state.enabled) {
    return { label, disabled: false, hint: `关闭后恢复原系统代理设置${state.service ? ' · ' + state.service : ''}` };
  }
  const blocked = !setupProxyAllowed(target) ? DEVICE_PROXY_NOTE : !running ? '请先启动抓包代理' : '';
  return { label, disabled: Boolean(blocked), hint: blocked || '开启后抓取本机流量，HTTPS 需要本机信任代理证书' };
}

export type HealthInfo = {
  system_proxy?: SystemProxy;
  proxy_port?: number | null;
  ok?: boolean;
  proxy_running?: boolean;
  proxy_host?: string;
};

export type RuntimeInfo = {
  proxy_port?: number;
  capture_target?: string;
};

export type ProxyView = {
  running: boolean;
  host: string;
  port: number;
  captureTarget: string;
};

export function resolvePort(runtimePort: unknown, fallback = DEFAULT_PROXY_PORT): number {
  return typeof runtimePort === 'number' && Number.isFinite(runtimePort) && runtimePort > 0
    ? Math.trunc(runtimePort)
    : fallback;
}

export function resolveHost(host: unknown, fallback = DEFAULT_PROXY_HOST): string {
  return typeof host === 'string' && host.trim() ? host.trim() : fallback;
}

export function formatProxyListen(host: string, port: number): string {
  return `${resolveHost(host)}:${resolvePort(port)}`;
}

export function isDeviceTarget(target: string): boolean {
  return target === 'device';
}

export function setupProxyAllowed(target: string): boolean {
  return !isDeviceTarget(target);
}

export function nextUnauthorizedStreak(prev: number, status: number): number {
  return status === 401 ? prev + 1 : 0;
}

export function isSessionExpired(streak: number, limit = SESSION_401_LIMIT): boolean {
  return streak >= limit;
}

export function mergeProxyView(
  health: HealthInfo | null,
  runtime: RuntimeInfo | null,
  previous: Pick<ProxyView, 'host' | 'port' | 'captureTarget'> = {
    host: DEFAULT_PROXY_HOST,
    port: DEFAULT_PROXY_PORT,
    captureTarget: '',
  },
): ProxyView {
  // A custom listener can differ from the controller's startup port.
  //
  // 控制服务启动时的默认端口可能已变更，停止和切换代理应使用实际监听端口。
  const port = resolvePort(health?.proxy_port, resolvePort(runtime?.proxy_port, previous.port));
  const captureTarget =
    runtime && typeof runtime.capture_target === 'string'
      ? runtime.capture_target
      : previous.captureTarget;
  return {
    running: Boolean(health?.proxy_running),
    host: resolveHost(health?.proxy_host, previous.host),
    port,
    captureTarget,
  };
}

export function startArgs(
  port: number,
  setupProxy: boolean,
  captureTarget: string,
): { port: number; setup_proxy: boolean; open_ui: true } {
  return {
    port: resolvePort(port),
    setup_proxy: setupProxyAllowed(captureTarget) && setupProxy,
    open_ui: true,
  };
}

export function certDisplayText(result: Record<string, unknown>): string {
  const parts: string[] = [];
  if (typeof result.message === 'string' && result.message) {
    parts.push(result.message);
  }
  if (typeof result.install_instructions === 'string' && result.install_instructions) {
    parts.push(result.install_instructions);
  }
  if (parts.length > 0) return parts.join('\n\n');
  return JSON.stringify(result, null, 2);
}
