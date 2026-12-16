import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type MouseEvent, type PointerEvent as ReactPointerEvent, type ReactNode } from 'react';
import { DeviceTrafficTabs, endpoint } from './DeviceTrafficTabs';
import { callTool, clearDeviceTraffic } from '../api';
import { HtmlBodyPane } from '../components/HtmlBodyPane';
import { ImageBodyPane } from '../components/ImageBodyPane';
import { JsonPane } from '../components/JsonPane';
import { BODY_LIMIT, bodyChunkCodePointLength, looksTruncated } from '../format';
import {
  drainTraffic,
  mergeTrafficPage,
  PACKAGE_CURSOR_LAG_SECONDS,
  shouldRebuildFromFirstPage,
  type TrafficListPage,
  type TrafficRow,
} from '../poll/drainTraffic';
import {
  applyDetailListFields,
  clampInspectorWidth,
  INSPECTOR_MIN_WIDTH,
  COPY_MENU_ITEMS,
  countTrafficByKind,
  filterTrafficByKind,
  groupTrafficByPrefix,
  formatRequestStart,
  isSelectedInRows,
  looksLikeHtml,
  looksLikeImage,
  parseQueryPairs,
  patchRowFromDetail,
  resolveCopyText,
  TRAFFIC_KINDS,
  withoutConnectTunnels,
  type CopyKind,
  type CopyPayload,
  type TrafficKind,
} from './trafficState';
import {
  activeFilterCount,
  applyPattern,
  filterTrafficByDisplayRules,
  hostGlobFromUrl,
  loadTrafficFilter,
  removePattern,
  saveTrafficFilter,
  type TrafficDisplayFilter,
} from './trafficFilter';
import { loadPersistentTrafficFilter, savePersistentTrafficFilter } from './persistentTrafficFilter';
import {
  filterRowsByPackage,
  PACKAGE_STORAGE_KEY,
  parsePackages,
  type DevicePackage,
} from './packageFilter';

const POLL_FAST_MS = 1000;
const POLL_SLOW_MS = 3000;
const BODY_CHUNK = 4000;
// How far back a (re)load reads the stored capture, in minutes; 0 = everything.
// This only narrows what the page fetches — rows stay in the local DB until Clear.
//
// 页面（重新）加载时回看多久的本地抓包，单位分钟；0 表示全部。
// 只影响页面拉取范围——本地库里的数据要点 Clear 才会删。
const TIME_RANGE_STORAGE_KEY = 'mitm.trafficTimeRangeMinutes';
const TIME_RANGE_OPTIONS: Array<[minutes: number, label: string]> = [
  [0, '全部时间'],
  [5, '最近 5 分钟'],
  [30, '最近 30 分钟'],
  [60, '最近 1 小时'],
  [1440, '最近 24 小时'],
];

type InspectorTab = 'Summary' | 'Request' | 'Response';
type PayloadTab = 'Headers' | 'Body';

type DetailRequest = {
  id: string;
  timestamp: number;
  method: string;
  url: string;
  domain: string;
  status: number;
  resource_type: string;
  response_size: number;
  client_ip?: string | null;
  client_port?: number | null;
  time_ms: number;
  request_headers: Record<string, string>;
  request_body_size: number;
  response_headers: Record<string, string>;
  response_body_size: number;
  timing: Record<string, number>;
  error: string | null;
};

type ToolEnvelope = {
  success?: boolean;
  message?: string;
  detail?: unknown;
};

type DetailResult = ToolEnvelope & { request?: DetailRequest };

type BodyChunk = ToolEnvelope & {
  content?: string;
  has_more?: boolean;
  length?: number;
};

type SearchMatch = {
  request_id: string;
  url: string;
  method: string;
  domain: string;
  response_size: number;
  client_ip?: string | null;
  client_port?: number | null;
  package?: string | null;
};

type SearchResult = ToolEnvelope & { matches?: SearchMatch[] };

function pathOf(url: string): string {
  try {
    const parsed = new URL(url);
    return parsed.pathname + parsed.search;
  } catch {
    return url;
  }
}

function formatBytes(n: number): string {
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function methodColor(method: string): string {
  const m = method.toUpperCase();
  if (m === 'GET' || m === 'HEAD' || m === 'OPTIONS') return 'var(--get)';
  if (m === 'POST' || m === 'PUT' || m === 'PATCH') return 'var(--post)';
  if (m === 'DELETE') return 'var(--del)';
  return 'var(--muted)';
}

function statusTone(status: number): string {
  if (status >= 200 && status < 300) return 'ok';
  if (status >= 400 && status < 500) return 'warn';
  if (status >= 500) return 'err';
  return '';
}

function headerValue(
  headers: Record<string, string> | undefined,
  name: string,
): string | undefined {
  if (!headers) return undefined;
  const want = name.toLowerCase();
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === want) return value;
  }
  return undefined;
}

function mockRuleId(headers: Record<string, string> | undefined): string | undefined {
  return headerValue(headers, 'X-Mock-Rule') ?? headerValue(headers, 'x-mock-rule');
}

function toolError(result: ToolEnvelope, fallback: string): string {
  if (typeof result.message === 'string' && result.message) return result.message;
  if (typeof result.detail === 'string' && result.detail) return result.detail;
  return fallback;
}

function assertToolPage(page: TrafficListPage & ToolEnvelope): TrafficListPage {
  if (typeof page.success !== 'boolean') {
    throw new Error(toolError(page, 'control unavailable'));
  }
  return page;
}

function matchToRow(match: SearchMatch): TrafficRow {
  return {
    id: match.request_id,
    timestamp: 0,
    method: match.method,
    url: match.url,
    domain: match.domain,
    status: 0,
    type: '',
    size: match.response_size,
    time: 0,
    error: null,
    // Carried through from traffic_search: the package filter applies to search
    // results too, and a row without it would be hidden as "some other app's".
    //
    // 从 traffic_search 透传过来：包名过滤同样作用于搜索结果，缺了这一列的行
    // 会被当成「别的应用的」隐藏掉。
    client_ip: match.client_ip,
    client_port: match.client_port,
    package: match.package ?? null,
  };
}

async function readBodyFull(
  requestId: string,
  field: 'request_body' | 'response_body',
): Promise<{ text: string; truncated: boolean }> {
  let offset = 0;
  let text = '';
  let hasMore = false;

  while (text.length < BODY_LIMIT) {
    const length = Math.min(BODY_CHUNK, BODY_LIMIT - text.length);
    const chunk = await callTool<BodyChunk>('traffic_read_body', {
      request_id: requestId,
      field,
      offset,
      length,
    });
    if (!chunk.success) {
      return { text, truncated: looksTruncated(false, text.length) };
    }
    const content = chunk.content ?? '';
    text += content;
    hasMore = Boolean(chunk.has_more);
    // 必须用服务端码点长度推进 offset；JS string.length 会把 emoji 算成 2，导致分片错位。
    const step = bodyChunkCodePointLength(chunk);
    if (!hasMore) break;
    if (step === 0) break;
    offset += step;
  }

  if (text.length > BODY_LIMIT) text = text.slice(0, BODY_LIMIT);
  return { text, truncated: looksTruncated(hasMore, text.length) };
}

type TrafficProps = {
  onOpenMock?: (ruleId: string) => void;
};

export default function Traffic({ showComputer, ...props }: TrafficProps & { showComputer: boolean }) {
  // Remount the inspector and poll cursor together so late responses from the
  // previous device cannot populate the selected device's view.
  //
  // 切换设备时同时重建详情和轮询游标，避免前一台设备的迟到响应串入当前视图。
  return (
    <DeviceTrafficTabs showComputer={showComputer}>
      {(ip, revision) => <DeviceTraffic key={`${ip ?? (showComputer ? 'all' : 'phones')}-${revision}`} {...props} ip={ip} />}
    </DeviceTrafficTabs>
  );
}

function DeviceTraffic({ onOpenMock, ip }: TrafficProps & { ip: string | null }) {
  const [rows, setRows] = useState<TrafficRow[]>([]);
  const [urlDraft, setUrlDraft] = useState('');
  const [filterUrl, setFilterUrl] = useState('');
  const [searchDraft, setSearchDraft] = useState('');
  const [mode, setMode] = useState<'live' | 'search'>('live');
  const [banner, setBanner] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [selectedRow, setSelectedRow] = useState<TrafficRow | null>(null);
  const [detail, setDetail] = useState<DetailRequest | null>(null);
  const [reqBody, setReqBody] = useState('');
  const [resBody, setResBody] = useState('');
  const [truncated, setTruncated] = useState({ req: false, res: false });
  const [tab, setTab] = useState<InspectorTab>('Response');
  const [payloadTab, setPayloadTab] = useState<PayloadTab>('Body');
  const [mockById, setMockById] = useState<Record<string, string>>({});
  const [detailMissing, setDetailMissing] = useState(false);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [copyMenu, setCopyMenu] = useState<{
    rowId: string;
    top: number;
    left: number;
  } | null>(null);
  const [kind, setKind] = useState<TrafficKind>('all');
  const [displayFilter, setDisplayFilter] = useState<TrafficDisplayFilter>(() => loadTrafficFilter());
  const [filterReady, setFilterReady] = useState(false);
  const [filterError, setFilterError] = useState<string | null>(null);
  const filterSaving = useRef(false);
  useEffect(() => {
    let cancelled = false;
    void loadPersistentTrafficFilter(loadTrafficFilter()).then((saved) => {
      if (cancelled) return;
      setDisplayFilter(saved);
      saveTrafficFilter(saved);
      setFilterReady(true);
    }).catch((error: Error) => {
      if (!cancelled) setFilterError(error.message);
    });
    return () => { cancelled = true; };
  }, []);
  const [filterOpen, setFilterOpen] = useState(false);
  const [filterTab, setFilterTab] = useState<'allow' | 'ignore'>('allow');
  const [patternDraft, setPatternDraft] = useState('');
  const [inspectorWidth, setInspectorWidth] = useState(INSPECTOR_MIN_WIDTH);
  const [deviceSerial, setDeviceSerial] = useState<string | null>(null);
  const [packages, setPackages] = useState<DevicePackage[]>([]);
  const [activePackage, setActivePackage] = useState<string | null>(() => {
    try {
      return localStorage.getItem(PACKAGE_STORAGE_KEY);
    } catch {
      return null;
    }
  });
  const [packageBanner, setPackageBanner] = useState<string | null>(null);
  const [rangeMinutes, setRangeMinutes] = useState(() => {
    try {
      return Number(localStorage.getItem(TIME_RANGE_STORAGE_KEY)) || 0;
    } catch {
      return 0;
    }
  });

  const splitRef = useRef<HTMLDivElement>(null);
  // Drag the split handle to widen the inspector; clamping happens against the
  // split container so neither pane can be dragged away.
  //
  // 拖动分隔条调整右侧详情面板宽度；按分栏容器宽度做钳制，保证两侧都拖不没。
  const startResize = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const rect = splitRef.current?.getBoundingClientRect();
    if (!rect) return;
    const onMove = (ev: PointerEvent) => {
      setInspectorWidth(clampInspectorWidth(rect.right - ev.clientX, rect.width));
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      document.body.classList.remove('resizing-split');
    };
    document.body.classList.add('resizing-split');
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
  }, []);

  const [clearRevision, setClearRevision] = useState(0);
  const clearRevisionRef = useRef(0);
  const afterIdRef = useRef<string | null>(null);
  const generationRef = useRef(0);
  const selectedIdRef = useRef<string | null>(null);
  const rowsCountRef = useRef(0);
  selectedIdRef.current = selectedId;
  rowsCountRef.current = rows.length;

  function clearInspector() {
    generationRef.current += 1;
    setSelectedId(null);
    setSelectedRow(null);
    setDetail(null);
    setReqBody('');
    setResBody('');
    setTruncated({ req: false, res: false });
    setDetailMissing(false);
  }

  const copyKind = useCallback(async (row: TrafficRow, kind: CopyKind) => {
    let payload: CopyPayload = { method: row.method, url: row.url };
    if (kind !== 'api' && kind !== 'url') {
      try {
        const [detailRes, requestBody, responseBody] = await Promise.all([
          callTool<DetailResult>('traffic_get_detail', { request_id: row.id }),
          readBodyFull(row.id, 'request_body'),
          readBodyFull(row.id, 'response_body'),
        ]);
        payload = {
          method: detailRes.request?.method || row.method,
          url: detailRes.request?.url || row.url,
          requestHeaders: detailRes.request?.request_headers,
          requestBody: requestBody.text,
          responseHeaders: detailRes.request?.response_headers,
          responseBody: responseBody.text,
        };
      } catch {
        // still copy URL / method
      }
    }
    const text = resolveCopyText(kind, payload);
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(row.id);
      window.setTimeout(() => {
        setCopiedId((current) => (current === row.id ? null : current));
      }, 1500);
    } catch {
      setBanner('无法写入剪贴板');
    }
  }, []);

  function openCopyMenu(event: MouseEvent<HTMLButtonElement>, rowId: string) {
    event.stopPropagation();
    if (copyMenu?.rowId === rowId) {
      setCopyMenu(null);
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    const width = 148;
    const left = Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8));
    const top = Math.min(rect.bottom + 4, window.innerHeight - 260);
    setCopyMenu({ rowId, top, left });
  }

  useEffect(() => {
    if (!copyMenu) return;
    function onDoc(event: Event) {
      const target = event.target as HTMLElement | null;
      if (target?.closest('.copy-menu') || target?.closest('.curl-btn')) return;
      setCopyMenu(null);
    }
    function onKey(event: KeyboardEvent) {
      if (event.key === 'Escape') setCopyMenu(null);
    }
    document.addEventListener('mousedown', onDoc);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDoc);
      document.removeEventListener('keydown', onKey);
    };
  }, [copyMenu]);

  function pruneIfMissing(nextRows: TrafficRow[]) {
    const id = selectedIdRef.current;
    if (id != null && !isSelectedInRows(nextRows, id)) {
      clearInspector();
    }
  }

  useEffect(() => {
    const timer = window.setTimeout(() => setFilterUrl(urlDraft.trim()), 400);
    return () => window.clearTimeout(timer);
  }, [urlDraft]);

  useEffect(() => {
    if (mode !== 'live') return;

    afterIdRef.current = null;

    let cancelled = false;
    let timer = 0;
    let inFlight = false;
    let delay = POLL_FAST_MS;
    let replaceOnSuccess = true;
    // Fixed once per poll session so rows do not drop out of the list as they
    // age past the window; it is re-evaluated on reload or when the range changes.
    //
    // 每次轮询会话只算一次，避免行随时间流逝滑出窗口而从列表里消失；
    // 刷新页面或切换时间范围时才重新计算。
    const startTime = rangeMinutes > 0 ? Date.now() / 1000 - rangeMinutes * 60 : null;

    async function tick() {
      if (cancelled || clearRevision !== clearRevisionRef.current) return;
      if (document.visibilityState !== 'visible') return;
      if (inFlight) return;
      inFlight = true;
      try {
        let listOk = false;
        const cursor = afterIdRef.current;
        const fetchPage = async (args: {
          after_id?: string;
          limit: number;
          offset: number;
        }) => {
          const page = await callTool<TrafficListPage & ToolEnvelope>('traffic_list', {
            ...args,
            filter_client_ip: ip,
            ...(filterUrl ? { filter_url: filterUrl } : {}),
            ...(startTime != null ? { start_time: startTime } : {}),
          });
          const checked = assertToolPage(page);
          listOk = checked.success;
          if (!checked.success) {
            setBanner(toolError(checked, 'traffic_list failed'));
          } else {
            setBanner(null);
          }
          return checked;
        };
        const result = await drainTraffic({
          afterId: cursor,
          // Only lag the cursor when a package filter is on: that is the one
          // case where a row's value changes after it was first read, and the
          // lag costs a few re-sent pages per tick.
          //
          // 只有启用包名过滤时才让游标滞后：也只有这时一行的内容会在被读到之后
          // 才变化，而滞后的代价是每一拍多重发几页。
          lagSeconds: activePackage ? PACKAGE_CURSOR_LAG_SECONDS : 0,
          fetchPage,
        });
        if (cancelled || clearRevision !== clearRevisionRef.current) return;
        const items = withoutConnectTunnels(result.items);
        if (
          listOk &&
          shouldRebuildFromFirstPage({
            afterId: cursor,
            incrementalItems: items.length,
            visibleRows: rowsCountRef.current,
          })
        ) {
          const full = await drainTraffic({
            afterId: null,
            // Rebuild used to omit lagSeconds because a lagged cursor could
            // get stuck at null (see drainTraffic's items[0] fallback above,
            // added this round). That's fixed now, so apply the same lag
            // here too — otherwise a Clear during package filtering leaves
            // up to PAGE_SIZE freshly-rebuilt rows parked unattributed.
            //
            // 重建路径原本不传 lagSeconds，是因为滞后游标可能停在 null
            // （见上面这轮新加的 drainTraffic items[0] 兜底）。现在已修复，
            // 这里也该同样加上滞后——否则包名过滤下 Clear 之后，最多
            // PAGE_SIZE 条刚重建的行会停在未归属状态。
            lagSeconds: activePackage ? PACKAGE_CURSOR_LAG_SECONDS : 0,
            fetchPage,
          });
          if (cancelled || clearRevision !== clearRevisionRef.current) return;
          const rebuilt = withoutConnectTunnels(full.items);
          if (rebuilt.length > 0) {
            replaceOnSuccess = false;
            setRows(rebuilt);
            setCollapsed({});
            pruneIfMissing(rebuilt);
            if (full.newestId) afterIdRef.current = full.newestId;
          } else {
            afterIdRef.current = null;
          }
          delay = POLL_FAST_MS;
          return;
        }
        if (replaceOnSuccess) {
          if (listOk) {
            replaceOnSuccess = false;
            setRows(items);
            pruneIfMissing(items);
          }
        } else {
          setRows((prev) => mergeTrafficPage(prev, items));
        }
        if (items.length > 0 && result.newestId) {
          afterIdRef.current = result.newestId;
        }
        delay = POLL_FAST_MS;
      } catch (err) {
        if (!cancelled) {
          setBanner(err instanceof Error ? err.message : 'control unavailable');
          delay = POLL_SLOW_MS;
        }
      } finally {
        inFlight = false;
        if (!cancelled && document.visibilityState === 'visible') {
          timer = window.setTimeout(() => void tick(), delay);
        }
      }
    }

    function onVisibility() {
      window.clearTimeout(timer);
      if (document.visibilityState === 'visible') void tick();
    }

    document.addEventListener('visibilitychange', onVisibility);
    void tick();

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
    // activePackage restarts the poll on purpose: rows already in state were
    // drained before attribution started and still carry package = null, so the
    // list has to be rebuilt from the DB rather than filtered in place.
    //
    // activePackage 变化时特意重启轮询：已经在 state 里的行是归属开始之前拿到的，
    // package 还是 null，必须从库里重建列表，而不是就地过滤。
  }, [mode, filterUrl, activePackage, rangeMinutes, clearRevision, ip]);

  const selectRow = useCallback((row: TrafficRow) => {
    const generation = ++generationRef.current;
    setSelectedId(row.id);
    setSelectedRow(row);
    setDetail(null);
    setReqBody('');
    setResBody('');
    setTruncated({ req: false, res: false });
    setDetailMissing(false);
    // Keep the inspector tab across selections: switching rows should not throw
    // away the Request/Headers view the user is comparing entries in.
    //
    // 切换行时保留右侧 tab：用户正在逐条对比 Request/Headers，不该被重置回默认。

    void (async () => {
      try {
        const [detailRes, requestBody, responseBody] = await Promise.all([
          callTool<DetailResult>('traffic_get_detail', { request_id: row.id }),
          readBodyFull(row.id, 'request_body'),
          readBodyFull(row.id, 'response_body'),
        ]);
        if (generation !== generationRef.current) return;

        if (detailRes.success && detailRes.request) {
          const req = detailRes.request;
          setDetail(req);
          setSelectedRow((prev) =>
            prev?.id === req.id ? applyDetailListFields(prev, req) : prev,
          );
          setRows((prev) => patchRowFromDetail(prev, req));
          const rule = mockRuleId(req.response_headers);
          if (rule) {
            setMockById((prev) => ({ ...prev, [row.id]: rule }));
          }
        } else {
          setDetailMissing(true);
          setBanner(toolError(detailRes, 'This record no longer exists.'));
        }
        setReqBody(requestBody.text);
        setResBody(responseBody.text);
        setTruncated({ req: requestBody.truncated, res: responseBody.truncated });
      } catch (err) {
        if (generation !== generationRef.current) return;
        setBanner(err instanceof Error ? err.message : 'detail failed');
      }
    })();
  }, []);

  async function submitSearch() {
    const revision = clearRevisionRef.current;
    const keyword = searchDraft.trim();
    if (!keyword) {
      setMode('live');
      setBanner(null);
      return;
    }
    try {
      const result = await callTool<SearchResult>('traffic_search', {
        keyword,
        search_in: ['all'],
        filter_client_ip: ip,
      });
      if (revision !== clearRevisionRef.current) return;
      if (typeof result.success !== 'boolean') {
        throw new Error(toolError(result, 'control unavailable'));
      }
      if (!result.success) {
        setBanner(toolError(result, 'search failed'));
        return;
      }
      const next = withoutConnectTunnels((result.matches ?? []).map(matchToRow));
      setMode('search');
      setRows(next);
      setBanner(null);
      pruneIfMissing(next);
    } catch (err) {
      setBanner(err instanceof Error ? err.message : 'search failed');
    }
  }

  async function clearTraffic() {
    const scope = ip === null ? '全部可见设备' : ip === '@computer' ? '本机' : ip === '@adb' ? 'USB 转发设备' : `设备 ${ip}`;
    if (!window.confirm(`清空${scope}的全部抓包记录？`)) return;
    try {
      const result: ToolEnvelope = await clearDeviceTraffic(ip);
      if (result.success === false) {
        setBanner(toolError(result, 'clear failed'));
        return;
      }
      if (typeof result.success !== 'boolean') {
        throw new Error(toolError(result, 'control unavailable'));
      }
      // Polls and searches started before deletion can still return the deleted rows.
      //
      // 清理前发出的轮询和搜索可能迟到，重开轮询并丢弃旧结果，避免已删记录重新出现。
      setClearRevision(++clearRevisionRef.current);
      afterIdRef.current = null;
      generationRef.current += 1;
      setRows([]);
      setCollapsed({});
      setKind('all');
      setSelectedId(null);
      setSelectedRow(null);
      setDetail(null);
      setReqBody('');
      setResBody('');
      setMockById({});
      setBanner(null);
      setMode('live');
      setSearchDraft('');
    } catch (err) {
      setBanner(err instanceof Error ? err.message : 'clear failed');
    }
  }

  const summary = detail
    ? {
        clientIp: detail.client_ip,
        clientPort: detail.client_port,
        url: detail.url,
        method: detail.method,
        status: detail.status,
        type: detail.resource_type,
        size: detail.response_size,
        time: detail.time_ms,
        error: detail.error,
      }
    : selectedRow
      ? {
          clientIp: selectedRow.client_ip,
          clientPort: selectedRow.client_port,
          url: selectedRow.url,
          method: selectedRow.method,
          status: selectedRow.status,
          type: selectedRow.type,
          size: selectedRow.size,
          time: selectedRow.time,
          error: selectedRow.error,
        }
      : null;

  function patchDisplayFilter(next: TrafficDisplayFilter) {
    // Wait for durable storage before applying edits; failed saves stay visible.
    //
    // 原先只写浏览器且吞掉错误；现在持久化成功才应用，失败保留原规则并提示。
    if (!filterReady || filterSaving.current) return;
    filterSaving.current = true;
    setFilterReady(false);
    void savePersistentTrafficFilter(next).then(() => {
      setDisplayFilter(next);
      saveTrafficFilter(next);
      setFilterError(null);
    }).catch((error: Error) => setFilterError(error.message)).finally(() => {
      filterSaving.current = false;
      setFilterReady(true);
    });
  }

  async function loadPackages(serial: string) {
    try {
      const result = await callTool<{ success?: boolean; packages?: unknown; message?: string }>(
        'android_list_packages',
        { serial },
      );
      if (result.success === false) {
        setPackageBanner(result.message ?? '读取应用列表失败');
        return;
      }
      setPackages(parsePackages(result));
    } catch (err) {
      setPackageBanner(err instanceof Error ? err.message : '读取应用列表失败');
    }
  }

  // Single place that moves the selected package: three callers (select, clear,
  // and the mount-time reconcile) must keep state and localStorage in step, or a
  // reload comes back filtering by a package nothing is attributing.
  //
  // 选中包名的唯一入口：三个调用方（选择、取消、挂载时对账）都必须让 state 和
  // localStorage 同步，否则刷新后就会按一个没人在归属的包名过滤。
  function persistPackage(pkg: string | null) {
    setActivePackage(pkg);
    try {
      if (pkg) localStorage.setItem(PACKAGE_STORAGE_KEY, pkg);
      else localStorage.removeItem(PACKAGE_STORAGE_KEY);
    } catch {
      // Best-effort persistence; a private window may refuse storage writes.
      //
      // 尽力持久化即可；隐私模式下写入失败直接忽略。
    }
  }

  async function selectPackage(serial: string | null, pkg: string | null) {
    setPackageBanner(null);
    try {
      if (!pkg) {
        const stopped = await callTool<{ success?: boolean; message?: string }>(
          'android_attribute_stop',
          {},
        );
        if (stopped.success === false) {
          setPackageBanner(stopped.message ?? '无法停止归属');
          return;
        }
        persistPackage(null);
        return;
      }
      if (!serial) {
        setPackageBanner('没有连接的设备，无法按应用过滤');
        return;
      }
      const result = await callTool<{ success?: boolean; message?: string }>(
        'android_attribute_start',
        { serial, package: pkg },
      );
      if (result.success === false) {
        setPackageBanner(result.message ?? '无法归属该应用的流量');
        return;
      }
      persistPackage(pkg);
    } catch (err) {
      setPackageBanner(err instanceof Error ? err.message : '切换应用归属失败');
    }
  }

  function addCurrentPattern() {
    const pattern = patternDraft.trim();
    if (!pattern) return;
    patchDisplayFilter(applyPattern(displayFilter, filterTab, pattern));
    setPatternDraft('');
  }

  function quickAllowHost(prefix: string) {
    const pattern = hostGlobFromUrl(prefix);
    patchDisplayFilter({ ...applyPattern(displayFilter, 'allow', pattern), enabled: true });
    setFilterTab('allow');
  }

  function quickIgnoreHost(prefix: string) {
    const pattern = hostGlobFromUrl(prefix);
    patchDisplayFilter({ ...applyPattern(displayFilter, 'ignore', pattern), enabled: true });
    setFilterTab('ignore');
  }

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      // Reconcile the package restored from localStorage against the backend
      // before anything else, and do it even with no device attached: if the
      // control service restarted, nothing is attributing any more and every new
      // row stays package = null, so keeping the filter would blank the list for
      // good with no way back from the UI.
      //
      // 先拿后端状态对账 localStorage 里恢复出来的包名，没有设备时也要对账：
      // 控制服务重启过的话就没人在归属了，新行的 package 永远是 null，
      // 这时继续过滤会让列表永久空白，而且界面上退不出来。
      try {
        const status = await callTool<{ running?: boolean; package?: string | null }>(
          'android_attribute_status',
          {},
        );
        if (cancelled) return;
        if (status.running === true && typeof status.package === 'string') {
          persistPackage(status.package);
        } else if (status.running === false) {
          persistPackage(null);
        }
      } catch {
        // Control unreachable — the traffic poll surfaces that already, and
        // dropping the filter here would just hide the real failure.
        //
        // 控制服务连不上——流量轮询已经会报这个错，这里再清过滤器只会盖住真正的
        // 问题。
      }
      try {
        const result = await callTool<{ devices?: { serial?: string }[] }>(
          'android_list_devices',
          {},
        );
        const serial = result.devices?.[0]?.serial ?? null;
        if (cancelled || !serial) return;
        setDeviceSerial(serial);
        await loadPackages(serial);
      } catch (err) {
        if (!cancelled) {
          setPackageBanner(err instanceof Error ? err.message : '读取设备列表失败');
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const displayRows = useMemo(
    () => filterTrafficByDisplayRules(rows, displayFilter),
    [rows, displayFilter],
  );
  // Package filtering is orthogonal to kind (HTTP/WS/...), same as the
  // allow/ignore display filter above it — so it narrows the shared row set
  // before either the kind tab counts or the kind-filtered list are derived.
  //
  // 按包名过滤和 kind 分类是正交的，跟上面的 allow/ignore 展示过滤一样，
  // 都要先收窄公共行集合，再分别喂给 tab 计数和按 kind 过滤后的列表。
  const packageRows = useMemo(
    () => filterRowsByPackage(displayRows, activePackage),
    [displayRows, activePackage],
  );
  const visibleRows = useMemo(
    () => filterTrafficByKind(packageRows, kind),
    [packageRows, kind],
  );
  const kindCounts = useMemo(() => countTrafficByKind(packageRows), [packageRows]);
  const groups = useMemo(() => groupTrafficByPrefix(visibleRows), [visibleRows]);
  const filterRuleCount = activeFilterCount(displayFilter);
  const copyMenuRow =
    copyMenu &&
    (rows.find((item) => item.id === copyMenu.rowId) ??
      (selectedRow?.id === copyMenu.rowId ? selectedRow : null));
  const responseHtml =
    Boolean(resBody) &&
    looksLikeHtml(
      resBody,
      headerValue(detail?.response_headers, 'content-type'),
      summary?.type ?? selectedRow?.type,
    );
  const responseImage = looksLikeImage(
    summary?.url ?? selectedRow?.url ?? '',
    headerValue(detail?.response_headers, 'content-type'),
    summary?.type ?? selectedRow?.type,
  );
  const summaryQueryPairs = useMemo(
    () => (summary?.url ? parseQueryPairs(summary.url) : []),
    [summary?.url],
  );

  return (
    <div className="traffic">
      <div className="page-toolbar">
        <input
          className="toolbar-input"
          type="search"
          placeholder="filter URL"
          value={urlDraft}
          disabled={mode === 'search'}
          onChange={(event) => setUrlDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') setFilterUrl(urlDraft.trim());
          }}
          aria-label="Filter URL"
        />
        <select
          value={rangeMinutes}
          disabled={mode === 'search'}
          onChange={(event) => {
            const minutes = Number(event.target.value);
            setRangeMinutes(minutes);
            try {
              localStorage.setItem(TIME_RANGE_STORAGE_KEY, String(minutes));
            } catch {
              // ignore quota / private mode
            }
          }}
          aria-label="Time range"
        >
          {TIME_RANGE_OPTIONS.map(([minutes, label]) => (
            <option key={minutes} value={minutes}>
              {label}
            </option>
          ))}
        </select>
        <input
          className="toolbar-input"
          type="search"
          placeholder="search"
          value={searchDraft}
          onChange={(event) => setSearchDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') void submitSearch();
          }}
          aria-label="Search traffic"
        />
        <button type="button" onClick={() => void submitSearch()}>
          Search
        </button>
        <button type="button" onClick={() => void clearTraffic()}>
          Clear
        </button>
        <button
          type="button"
          className={filterOpen || filterRuleCount > 0 ? 'primary' : undefined}
          aria-expanded={filterOpen}
          aria-controls="traffic-display-filter"
          onClick={() => setFilterOpen((open) => !open)}
        >
          过滤{filterRuleCount > 0 ? ` ${filterRuleCount}` : ''}
        </button>
        <span className="muted toolbar-count">
          {visibleRows.length}
          {displayRows.length !== rows.length ? ` / ${rows.length}` : ''} 条
        </span>
      </div>
      {filterError ? <p className="page-banner warn-banner" role="alert">{filterError}</p> : null}
      {filterOpen ? (
        <div className="traffic-filter-panel" id="traffic-display-filter">
          <fieldset disabled={!filterReady} style={{ display: 'contents' }}>
          <div className="traffic-filter-bar">
            <label className="traffic-filter-enable">
              <input
                type="checkbox"
                checked={displayFilter.enabled}
                onChange={(event) =>
                  patchDisplayFilter({ ...displayFilter, enabled: event.target.checked })
                }
              />
              启用列表过滤（仅隐藏展示，仍入库）
            </label>
            <span className="muted">
              类似 Charles Focus / Proxyman Hide：Allow 非空时只显示匹配项；Ignore 命中则隐藏
            </span>
          </div>
          <div className="payload-tabs" role="tablist" aria-label="Allow or Ignore">
            <button
              type="button"
              role="tab"
              aria-selected={filterTab === 'allow'}
              className={filterTab === 'allow' ? 'tab active' : 'tab'}
              onClick={() => setFilterTab('allow')}
            >
              只显示 ({displayFilter.allow.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={filterTab === 'ignore'}
              className={filterTab === 'ignore' ? 'tab active' : 'tab'}
              onClick={() => setFilterTab('ignore')}
            >
              忽略 ({displayFilter.ignore.length})
            </button>
          </div>
          <div className="traffic-filter-add">
            <input
              className="toolbar-input"
              type="text"
              placeholder={
                filterTab === 'allow'
                  ? '例如 *.flowgpt.com/*'
                  : '例如 *googleapis.com* 或 *.facebook.com/*'
              }
              value={patternDraft}
              onChange={(event) => setPatternDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') addCurrentPattern();
              }}
              aria-label={filterTab === 'allow' ? 'Allow pattern' : 'Ignore pattern'}
            />
            <button type="button" className="primary" onClick={addCurrentPattern}>
              添加
            </button>
            {filterTab === 'allow' ? (
              <button
                type="button"
                onClick={() => {
                  patchDisplayFilter({
                    ...applyPattern(displayFilter, 'allow', '*.flowgpt.com/*'),
                    enabled: true,
                  });
                }}
              >
                + flowgpt
              </button>
            ) : null}
          </div>
          <ul className="traffic-filter-list">
            {(filterTab === 'allow' ? displayFilter.allow : displayFilter.ignore).length === 0 ? (
              <li className="muted">
                {filterTab === 'allow'
                  ? '暂无规则：Allow 为空时显示全部（再被 Ignore 裁剪）。'
                  : '暂无忽略规则。'}
              </li>
            ) : (
              (filterTab === 'allow' ? displayFilter.allow : displayFilter.ignore).map((pattern) => (
                <li key={pattern}>
                  <code className="mono">{pattern}</code>
                  <button
                    type="button"
                    className="curl-btn"
                    onClick={() => {
                      if (filterTab === 'allow') {
                        patchDisplayFilter({
                          ...displayFilter,
                          allow: removePattern(displayFilter.allow, pattern),
                        });
                      } else {
                        patchDisplayFilter({
                          ...displayFilter,
                          ignore: removePattern(displayFilter.ignore, pattern),
                        });
                      }
                    }}
                  >
                    删除
                  </button>
                </li>
              ))
            )}
          </ul>
          </fieldset>
        </div>
      ) : null}
      <div className="traffic-kinds" role="tablist" aria-label="Traffic kind">
        {TRAFFIC_KINDS.map((item) => {
          const count = kindCounts[item.id];
          const active = kind === item.id;
          return (
            <button
              key={item.id}
              type="button"
              role="tab"
              aria-selected={active}
              className={active ? 'kind-tab active' : 'kind-tab'}
              onClick={() => setKind(item.id)}
            >
              {item.label}
              <span className="kind-count">{count}</span>
            </button>
          );
        })}
      </div>
      <div className="package-picker">
        <label htmlFor="package-select">应用</label>
        <select
          id="package-select"
          value={activePackage ?? ''}
          onChange={(event) => {
            // Clearing the filter needs no device — android_attribute_stop takes
            // no serial. Gating the whole handler on one used to strand the user
            // on a package they could not unselect after the phone went away.
            //
            // 取消过滤不需要设备——android_attribute_stop 不吃 serial。之前整个
            // 回调都被设备判断挡住，手机一断用户就卡在某个包名上取消不掉。
            void selectPackage(deviceSerial, event.target.value || null);
          }}
        >
          <option value="">全部应用</option>
          {/*
            An attributed package the device list does not contain (phone
            unplugged, app uninstalled) still needs its own option: without one
            the select renders as if "全部应用" were already chosen, so picking it
            fires no change event and the filter can never be cleared.

            正在归属、但设备列表里没有的包名（手机拔了、应用卸了）也要给一个
            option：否则下拉框看起来就像已经选中「全部应用」，再点它不会触发
            change 事件，过滤器就永远清不掉。
          */}
          {activePackage &&
          !packages.some((item) => item.packageName === activePackage) ? (
            <option value={activePackage}>{activePackage}</option>
          ) : null}
          {packages.map((item) => (
            <option key={item.packageName} value={item.packageName}>
              {item.packageName}
              {item.foreground ? '（前台）' : ''}
            </option>
          ))}
        </select>
        {activePackage ? (
          <span className="muted">只显示 {activePackage} 的请求</span>
        ) : null}
        <span className="muted">
          需手机直连本机代理（不支持 adb reverse 模式）；归属比请求慢约 1 秒，未归属的请求会被一并隐藏
        </span>
      </div>
      {packageBanner ? <p className="page-banner warn-banner">{packageBanner}</p> : null}
      {banner ? <p className="page-banner muted">{banner}</p> : null}
      <div className="traffic-split" ref={splitRef}>
        <div className="traffic-list">
          {rows.length === 0 ? (
            <p className="empty-state muted">
              {mode === 'search'
                ? '没有匹配的流量。'
                : '暂无流量。启动代理后发请求即可看到列表。'}
            </p>
          ) : visibleRows.length === 0 ? (
            <p className="empty-state muted">
              {displayRows.length === 0 && rows.length > 0
                ? '当前过滤规则下没有流量。可关闭「过滤」或调整 Allow / Ignore。'
                : '这一类暂无流量。'}
            </p>
          ) : (
            <table className="traffic-table">
              <thead>
                <tr>
                  <th>Method</th>
                  <th>Status</th>
                  <th>URL</th>
                  <th>Size</th>
                  <th>Time</th>
                  <th title="请求开始时间（本地时区）">触发时间</th>
                  <th>cURL</th>
                </tr>
              </thead>
              <tbody>
                {groups.map((group) => {
                  const folded = Boolean(collapsed[group.prefix]);
                  return (
                    <Fragment key={group.prefix}>
                      <tr className="traffic-group">
                        <td colSpan={7}>
                          <div className="traffic-group-row">
                            <button
                              type="button"
                              className="traffic-group-toggle"
                              aria-expanded={!folded}
                              onClick={() =>
                                setCollapsed((prev) => ({
                                  ...prev,
                                  [group.prefix]: !prev[group.prefix],
                                }))
                              }
                            >
                              <span className="group-chevron" aria-hidden="true">
                                {folded ? '▸' : '▾'}
                              </span>
                              <span className="mono url-text">{group.prefix}</span>
                              <span className="muted">{group.rows.length}</span>
                            </button>
                            <span className="traffic-group-actions">
                              <button
                                type="button"
                                className="curl-btn"
                                title={`只显示 ${hostGlobFromUrl(group.prefix)}`}
                                disabled={!filterReady}
                                onClick={() => quickAllowHost(group.prefix)}
                              >
                                只显示
                              </button>
                              <button
                                type="button"
                                className="curl-btn"
                                title={`忽略 ${hostGlobFromUrl(group.prefix)}`}
                                disabled={!filterReady}
                                onClick={() => quickIgnoreHost(group.prefix)}
                              >
                                忽略
                              </button>
                            </span>
                          </div>
                        </td>
                      </tr>
                      {folded
                        ? null
                        : group.rows.map((row) => {
                            const selected = row.id === selectedId;
                            const mock = mockById[row.id];
                            return (
                              <tr
                                key={row.id}
                                className={selected ? 'selected' : undefined}
                                onClick={() => selectRow(row)}
                              >
                                <td>
                                  <span className="method">
                                    <span
                                      className="method-dot"
                                      style={{ background: methodColor(row.method) }}
                                    />
                                    <span style={{ color: methodColor(row.method) }}>
                                      {row.method}
                                    </span>
                                  </span>
                                </td>
                                <td
                                  className={
                                    statusTone(row.status)
                                      ? `status-${statusTone(row.status)}`
                                      : 'muted'
                                  }
                                >
                                  {row.status || '—'}
                                </td>
                                <td className="url-cell" title={row.url}>
                                  <div className="url-cell-inner">
                                    <span className="url-text">{pathOf(row.url)}</span>
                                    {mock ? (
                                      <span
                                        className="mock-badge"
                                        title={`Mock ${mock}`}
                                        role="button"
                                        onClick={(event) => {
                                          event.stopPropagation();
                                          onOpenMock?.(mock);
                                        }}
                                      >
                                        MOCK
                                      </span>
                                    ) : null}
                                  </div>
                                </td>
                                <td>{formatBytes(row.size)}</td>
                                <td>{row.time ? `${Math.round(row.time)} ms` : '—'}</td>
                                <td className="mono">{formatRequestStart(row.request_started_at)}</td>
                                <td
                                  className="copy-cell"
                                  onClick={(event) => event.stopPropagation()}
                                >
                                  <button
                                    type="button"
                                    className="curl-btn"
                                    aria-haspopup="menu"
                                    aria-expanded={copyMenu?.rowId === row.id}
                                    onClick={(event) => openCopyMenu(event, row.id)}
                                  >
                                    {copiedId === row.id ? '已复制' : '复制'}
                                  </button>
                                </td>
                              </tr>
                            );
                          })}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
        <div
          className="split-handle"
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize inspector"
          onPointerDown={startResize}
        />
        <aside
          className="inspector"
          aria-label="Request inspector"
          style={{ width: inspectorWidth }}
        >
          {!selectedRow ? (
            <p className="muted empty-state">Select a request</p>
          ) : (
            <>
              {truncated.req || truncated.res ? (
                <p className="page-banner muted">
                  Body truncated at {BODY_LIMIT.toLocaleString()} bytes
                </p>
              ) : null}
              {detailMissing ? (
                <p className="page-banner muted">This record no longer exists.</p>
              ) : null}
              <div className="inspector-tabs" role="tablist">
                {(['Summary', 'Request', 'Response'] as const).map((name) => (
                  <button
                    key={name}
                    type="button"
                    role="tab"
                    aria-selected={tab === name}
                    className={tab === name ? 'tab active' : 'tab'}
                    onClick={() => setTab(name)}
                  >
                    {name}
                  </button>
                ))}
                <button
                  type="button"
                  className="curl-btn"
                  aria-haspopup="menu"
                  aria-expanded={copyMenu?.rowId === selectedRow.id}
                  onClick={(event) => openCopyMenu(event, selectedRow.id)}
                >
                  {copiedId === selectedRow.id ? '已复制' : '复制'}
                </button>
              </div>
              {tab === 'Summary' && summary ? (
                <dl className="summary-list">
                  <div>
                    <dt>URL</dt>
                    <dd className="mono">{summary.url}</dd>
                  </div>
                  {summary.clientIp && (
                    <div><dt>客户端</dt><dd>{endpoint(summary.clientIp, summary.clientPort)}</dd></div>
                  )}
                  {summaryQueryPairs.length > 0 ? (
                    <div>
                      <dt>Query</dt>
                      <dd>
                        <KvTable pairs={summaryQueryPairs} />
                      </dd>
                    </div>
                  ) : null}
                  <div>
                    <dt>Method</dt>
                    <dd>{summary.method}</dd>
                  </div>
                  <div>
                    <dt>Status</dt>
                    <dd>{summary.status || '—'}</dd>
                  </div>
                  <div>
                    <dt>Type</dt>
                    <dd>{summary.type || '—'}</dd>
                  </div>
                  <div>
                    <dt>Size</dt>
                    <dd>{formatBytes(summary.size)}</dd>
                  </div>
                  <div>
                    <dt>Time</dt>
                    <dd>{summary.time ? `${Math.round(summary.time)} ms` : '—'}</dd>
                  </div>
                  <div>
                    <dt>Error</dt>
                    <dd>{summary.error || '—'}</dd>
                  </div>
                </dl>
              ) : null}
              {tab === 'Request' ? (
                <div className="inspector-body">
                  <PayloadTabs value={payloadTab} onChange={setPayloadTab} />
                  {payloadTab === 'Headers' ? (
                    <>
                      <InspectorSection title="Query">
                        <QueryBlock url={summary?.url ?? selectedRow.url} />
                      </InspectorSection>
                      <InspectorSection title="Headers">
                        <HeaderBlock headers={detail?.request_headers} />
                      </InspectorSection>
                    </>
                  ) : reqBody ? (
                    <JsonPane raw={reqBody} />
                  ) : (
                    <RequestEmptyBody
                      method={(summary?.method ?? selectedRow.method) || 'GET'}
                      url={summary?.url ?? selectedRow.url}
                    />
                  )}
                </div>
              ) : null}
              {tab === 'Response' ? (
                <div className="inspector-body">
                  <PayloadTabs value={payloadTab} onChange={setPayloadTab} />
                  {payloadTab === 'Headers' ? (
                    <HeaderBlock headers={detail?.response_headers} />
                  ) : responseImage ? (
                    <ImageBodyPane url={summary?.url ?? selectedRow.url} />
                  ) : resBody ? (
                    responseHtml ? (
                      <HtmlBodyPane raw={resBody} />
                    ) : (
                      <JsonPane raw={resBody} />
                    )
                  ) : (
                    <p className="muted">empty</p>
                  )}
                </div>
              ) : null}
            </>
          )}
        </aside>
      </div>
      {copyMenu && copyMenuRow ? (
        <div
          className="copy-menu"
          role="menu"
          style={{ top: copyMenu.top, left: copyMenu.left }}
        >
          {COPY_MENU_ITEMS.map((item) => (
            <button
              key={item.id}
              type="button"
              role="menuitem"
              onClick={(event) => {
                event.stopPropagation();
                setCopyMenu(null);
                void copyKind(copyMenuRow, item.id);
              }}
            >
              {item.label}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function PayloadTabs({
  value,
  onChange,
}: {
  value: PayloadTab;
  onChange: (tab: PayloadTab) => void;
}) {
  return (
    <div className="payload-tabs" role="tablist" aria-label="Headers or Body">
      {(['Headers', 'Body'] as const).map((name) => (
        <button
          key={name}
          type="button"
          role="tab"
          aria-selected={value === name}
          className={value === name ? 'tab active' : 'tab'}
          onClick={() => onChange(name)}
        >
          {name}
        </button>
      ))}
    </div>
  );
}

function InspectorSection({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <section className="inspector-section">
      <h3>{title}</h3>
      {children}
    </section>
  );
}

function RequestEmptyBody({ method, url }: { method: string; url: string }) {
  const pairs = parseQueryPairs(url);
  if (pairs.length > 0) {
    return (
      <div className="query-body">
        <p className="muted query-body-hint">
          {method.toUpperCase() === 'GET'
            ? 'GET 没有 body，以下为 URL 查询参数（已解码）：'
            : '无 request body，以下为 URL 查询参数（已解码）：'}
        </p>
        <KvTable pairs={pairs} />
      </div>
    );
  }
  return (
    <p className="muted">
      {method.toUpperCase() === 'GET' ? 'GET 没有 body，也没有查询参数。' : 'empty'}
    </p>
  );
}

function QueryBlock({ url }: { url: string }) {
  const pairs = parseQueryPairs(url);
  if (pairs.length === 0) {
    return <p className="muted">No query</p>;
  }
  return <KvTable pairs={pairs} />;
}

function KvTable({ pairs }: { pairs: { name: string; value: string }[] }) {
  return (
    <table className="kv-table">
      <thead>
        <tr>
          <th scope="col">Key</th>
          <th scope="col">Value</th>
        </tr>
      </thead>
      <tbody>
        {pairs.map((pair, index) => (
          <tr key={`${pair.name}:${index}`}>
            <td className="kv-key mono">{pair.name}</td>
            <td className="kv-value mono">{pair.value || '—'}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function PairList({
  pairs,
  empty,
}: {
  pairs: { name: string; value: string }[];
  empty: string;
}) {
  if (pairs.length === 0) {
    return <p className="muted">{empty}</p>;
  }
  return (
    <ul className="header-list">
      {pairs.map((pair, index) => (
        <li key={`${pair.name}:${index}`}>
          <span className="header-name">{pair.name}</span>
          <span className="header-value">{pair.value}</span>
        </li>
      ))}
    </ul>
  );
}

function HeaderBlock({ headers }: { headers?: Record<string, string> }) {
  if (!headers || Object.keys(headers).length === 0) {
    return <p className="muted">No headers</p>;
  }
  return (
    <PairList
      pairs={Object.entries(headers).map(([name, value]) => ({ name, value }))}
      empty="No headers"
    />
  );
}
