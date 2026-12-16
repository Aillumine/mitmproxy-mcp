import { describe, expect, it } from 'vitest';
import { deviceTabs } from './DeviceTrafficTabs';

describe('traffic origin tabs', () => {
  const devices = [
    { ip: '192.168.110.176', port: 48314, connected: true },
    { ip: '@computer', name: '本机', group: true, port: 55260, connected: false },
    { ip: '@adb', name: 'Android · USB 转发', group: true, port: 9999, connected: true },
  ];

  it('hides a stale computer tab immediately without losing a USB phone', () => {
    const names = { '192.168.110.176': 'OPPO PJC110' };
    expect(deviceTabs(devices, names, false).map(tab => tab.label)).toEqual([
      '全部设备', 'OPPO PJC110 · 192.168.110.176:48314', 'Android · USB 转发',
    ]);
    expect(deviceTabs(devices, names, true).map(tab => tab.label)).toContain('本机');
  });
});
