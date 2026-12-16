import { useEffect, useState, type KeyboardEvent, type ReactNode } from 'react';
import { deleteDevice, getJson } from '../api';

type CaptureDevice = { ip: string; group?: boolean; name?: string; port: number | null; connected: boolean };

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
  return [data, setData] as const;
}

export function deviceTabs(devices: CaptureDevice[], names: Record<string, string>, showComputer: boolean) {
  return [
    { ip: null, label: '全部设备' },
    ...devices.filter(({ ip }) => showComputer || ip !== '@computer').map(({ ip, name, port, group }) => ({
      ip,
      label: group && name ? name : `${names[ip] || name || '未知设备'} · ${endpoint(ip, port)}`,
    })),
  ];
}

export function DeviceTrafficTabs({
  children,
  showComputer,
}: {
  showComputer: boolean;
  children: (ip: string | null, revision: number) => ReactNode;
}) {
  const [{ devices }, setInventory] = useDeviceData('/v1/ui/devices', 2000, {
    devices: [] as CaptureDevice[],
  });
  const [names] = useDeviceData<Record<string, string>>('/v1/ui/device-names', 30000, {});
  const [selected, select] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const tabs = deviceTabs(devices, names, showComputer);
  const current = tabs.some(tab => tab.ip === selected) ? selected : null;
  useEffect(() => {
    if (selected !== current) select(null);
  }, [current, selected]);

  async function handleDelete(ip: string) {
    if (deleting === ip) return;
    setDeleting(ip);
    try {
      await deleteDevice(ip);
      setInventory(prev => ({
        devices: prev.devices.filter(device => device.ip !== ip),
      }));
      if (selected === ip) select(null);
      setRevision(prev => prev + 1);
    } finally {
      setDeleting(prev => (prev === ip ? null : prev));
    }
  }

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
    const list = event.currentTarget.closest('[role="tablist"]');
    const buttons = list?.querySelectorAll<HTMLButtonElement>('[role="tab"]');
    buttons?.[next]?.focus();
  }

  return (
    <div className="traffic">
      <div className="device-tabs" role="tablist" aria-label="抓包设备">
        {tabs.map(({ ip, label }, index) => (
          ip === null ? (
            <button
              key="all"
              role="tab"
              aria-selected={current === null}
              className="device-tab"
              tabIndex={current === null ? 0 : -1}
              onKeyDown={event => navigate(event, index)}
              onClick={() => select(null)}
            >
              {label}
            </button>
          ) : (
            <div
              key={ip}
              className="device-tab-item"
              data-selected={ip === current ? 'true' : undefined}
            >
              <button
                role="tab"
                aria-selected={ip === current}
                className="device-tab"
                tabIndex={ip === current ? 0 : -1}
                onKeyDown={event => navigate(event, index)}
                onClick={() => select(ip)}
              >
                {label}
              </button>
              <button
                type="button"
                className="device-tab-close"
                aria-label={`删除设备 ${label}`}
                title="删除该设备及其全部抓包数据"
                disabled={deleting === ip}
                onClick={() => void handleDelete(ip)}
              >
                ×
              </button>
            </div>
          )
        ))}
      </div>
      {children(current, revision)}
    </div>
  );
}
