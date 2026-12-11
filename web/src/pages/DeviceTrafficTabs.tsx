import { useEffect, useState, type KeyboardEvent, type ReactNode } from 'react';
import { getJson } from '../api';

type CaptureDevice = { ip: string; name?: string; port: number | null; connected: boolean };

export function endpoint(ip: string, port?: number | null) {
  if (port == null) return ip;
  return ip.includes(':') ? `[${ip}]:${port}` : `${ip}:${port}`;
}

function useDeviceData<T>(path: string, delay: number, initial: T) {
  const [data, setData] = useState(initial);
  useEffect(() => {
    let cancelled = false;
    let timer = 0;
    async function refresh() {
      try {
        const result = await getJson<T>(path);
        if (!cancelled && result.data) setData(result.data);
      } catch {
        // Keep the last inventory during transient control-service outages.
        //
        // 控制服务短暂断开时保留上一次设备列表，避免切换到其他设备。
      } finally {
        if (!cancelled) timer = window.setTimeout(refresh, delay);
      }
    }
    void refresh();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [path, delay]);
  return data;
}

export function DeviceTrafficTabs({ children }: { children: (ip: string | null) => ReactNode }) {
  const { devices } = useDeviceData('/v1/ui/devices', 2000, { devices: [] as CaptureDevice[] });
  const names = useDeviceData<Record<string, string>>('/v1/ui/device-names', 30000, {});
  const [selected, select] = useState<string | null>(null);
  const tabs = [
    { ip: null, label: '全部设备' },
    ...devices.filter(device => device.connected).map(({ ip, name, port }) => ({
      ip,
      label: `${names[ip] || name || '未知设备'} · ${endpoint(ip, port)} · 已连接`,
    })),
  ];
  const current = tabs.some(tab => tab.ip === selected) ? selected : null;
  useEffect(() => {
    // Drop a vanished selection so reconnecting later cannot switch the traffic view.
    //
    // 设备下线后回到全部设备，避免它重连或其他设备复用该 IP 时自动切走流量视图。
    if (selected !== current) select(null);
  }, [current, selected]);
  function navigate(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const last = tabs.length - 1;
    let next: number;
    switch (event.key) {
      case 'ArrowLeft': next = index === 0 ? last : index - 1; break;
      case 'ArrowRight': next = index === last ? 0 : index + 1; break;
      case 'Home': next = 0; break;
      case 'End': next = last; break;
      default: return;
    }
    event.preventDefault();
    select(tabs[next].ip);
    const buttons = event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>('[role="tab"]');
    buttons?.[next]?.focus();
  }

  return (
    <div className="traffic">
      <div className="device-tabs" role="tablist" aria-label="抓包设备">
        {tabs.map(({ ip, label }, index) => (
          <button key={ip ?? 'all'} role="tab" aria-selected={ip === current}
            className="device-tab" tabIndex={ip === current ? 0 : -1}
            onKeyDown={event => navigate(event, index)}
            onClick={() => select(ip)}>{label}</button>
        ))}
      </div>
      {children(current)}
    </div>
  );
}
