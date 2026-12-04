/**
 * 拓扑数据：一次快照 + SSE 增量归并。
 *
 * 四条规则（改之前先读）：
 * 1. 只消费契约白名单字段（`NodeView`）。事件里多出来的字段一律丢弃——即使后端
 *    回归把 `psk` 塞进 payload，它也不会进 React state（AC-19 的前端侧）。
 * 2. 状态不推导。`state` 只来自 `GET /nodes` 或事件里后端给的 `state`。core 当前的
 *    `node.upsert` 发布的是 `{id, changes}`（`changes` 是 enabled/concurrency/risk
 *    这类**不在** NodeView 里的字段），前端无法据此更新状态，也不猜——改为
 *    `GET /nodes/{id}` 取后端真值。等 C5a 把完整 NodeView 放进事件后自动走全量分支。
 * 3. 按 seq 去重：`<= appliedSeq` 丢弃（浏览器自动重连时服务端会重放 buffer）。
 * 4. 断线不清空画布：items 留着，只切 `live` 状态并显示横幅（T4）。
 *
 * 重连策略：EventSource 自己会重连，但它是固定 ~3s 且我们拿不到退避控制；T4 要求
 * 1s→30s 指数退避，所以 onerror 时主动 close，自己定时重开。代价是新连接不会带
 * `Last-Event-ID`（EventSource 无法设 header），因此每次重开前先做一次全量快照——
 * 这比 replay 更强：没有缺口。seq 去重只用于同一条连接内的重复投递。
 *
 * 归并逻辑本身在 `./topologyStream`（纯函数、无 React/DOM），这里只负责连接、
 * 退避、副作用触发与 React state。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiError, api, describeError } from '../../app/api';
import type { NodeListResponse, NodeView } from '../../app/types';
import {
  applySnapshot,
  emptyStreamState,
  ingestStreamEvent,
  whitelistNode,
  type EdgeOverlay,
  type ParsedEvent,
  type StreamState,
} from './topologyStream';

// 这两个原来就从这个模块导出（页面/其他模块按需取用），位置换了但出口不变。
export { whitelistNode } from './topologyStream';
export type { EdgeOverlay, ParsedEvent } from './topologyStream';

export type LiveStatus = 'idle' | 'connecting' | 'live' | 'reconnecting' | 'polling';

export interface TopologyApi {
  items: NodeView[];
  byId: Readonly<Record<string, NodeView>>;
  edgeStates: Readonly<Record<string, EdgeOverlay>>;
  status: 'loading' | 'ready' | 'error';
  error: string;
  live: LiveStatus;
  /** 下一次重连的倒计时（秒）；不在重连中为 null。 */
  retryIn: number | null;
  /** 启停状态不在 NodeView 白名单里，只能记我们自己操作成功的结果。 */
  disabledIds: ReadonlySet<string>;
  markEnabled: (id: string, enabled: boolean) => void;
  reload: () => void;
  refreshNode: (id: string) => Promise<void>;
}

const RECONNECT_BASE_MS = 1_000;
const RECONNECT_MAX_MS = 30_000;
const POLL_MS = 5_000;
/** 连续失败这么多次且从未连上过 → 判定 SSE 不可用，降级为轮询。 */
const POLL_FALLBACK_AFTER = 3;
/** 同一节点的增量事件合并成一次 GET。 */
const REFRESH_DEBOUNCE_MS = 150;

export function useTopology(): TopologyApi {
  const [byId, setById] = useState<Record<string, NodeView>>({});
  const [edgeStates, setEdgeStates] = useState<Record<string, EdgeOverlay>>({});
  const [status, setStatus] = useState<'loading' | 'ready' | 'error'>('loading');
  const [error, setError] = useState('');
  const [live, setLive] = useState<LiveStatus>('idle');
  const [nextRetryAt, setNextRetryAt] = useState<number | null>(null);
  const [disabledIds, setDisabledIds] = useState<ReadonlySet<string>>(() => new Set<string>());
  const [reloadKey, setReloadKey] = useState(0);
  // 倒计时需要一次心跳；只读这个值来触发重渲染。
  const [tick, setTick] = useState(0);

  /**
   * 归并状态的唯一真源。React state 是它的投影：纯函数在它上面算，commit 一次
   * 写回。这样事件处理、快照落地、单节点回拉三者看到的是同一份数据，
   * 不会因为 setState 的函数式更新排队顺序不同而丢更新。
   */
  const streamRef = useRef<StreamState>(emptyStreamState());

  const refreshTimers = useRef<Map<string, number>>(new Map());

  const commit = useCallback((next: StreamState): void => {
    streamRef.current = next;
    setById(next.byId);
    setEdgeStates(next.edgeStates);
  }, []);

  const refreshNode = useCallback(
    async (id: string): Promise<void> => {
      try {
        const view = await api<NodeView>(`/admin/api/nodes/${encodeURIComponent(id)}`);
        const node = whitelistNode(view);
        if (!node) return;
        const current = streamRef.current;
        // 全量视图里的 state 是权威值：有了它，旧的 edge.state 叠加就该退场。
        commit({
          ...current,
          byId: { ...current.byId, [node.id]: node },
          edgeStates: (() => {
            if (!(id in current.edgeStates)) return current.edgeStates;
            const next = { ...current.edgeStates };
            delete next[id];
            return next;
          })(),
        });
      } catch (caught) {
        if (caught instanceof ApiError && caught.status === 404) {
          const current = streamRef.current;
          if (!(id in current.byId) && !(id in current.edgeStates)) return;
          const nextById = { ...current.byId };
          delete nextById[id];
          const nextEdges = { ...current.edgeStates };
          delete nextEdges[id];
          commit({ ...current, byId: nextById, edgeStates: nextEdges });
        }
        // 其他错误保留旧视图：下一次事件或手动刷新会再试，不把画布清空。
      }
    },
    [commit],
  );

  const markEnabled = useCallback((id: string, enabled: boolean): void => {
    setDisabledIds((previous) => {
      const next = new Set(previous);
      if (enabled) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const scheduleRefresh = useCallback(
    (id: string): void => {
      if (refreshTimers.current.has(id)) return;
      const timer = window.setTimeout(() => {
        refreshTimers.current.delete(id);
        void refreshNode(id);
      }, REFRESH_DEBOUNCE_MS);
      refreshTimers.current.set(id, timer);
    },
    [refreshNode],
  );

  useEffect(() => {
    let cancelled = false;
    let source: EventSource | null = null;
    let reconnectTimer: number | null = null;
    let pollTimer: number | null = null;
    let attempts = 0;
    let openedOnce = false;
    /**
     * 在途快照。`buffered` 收集它发出之后才应用的增量事件——快照落地时要拿它们
     * 重放（P1-E：否则旧全量会把这段增量覆盖掉）。
     */
    let inFlight: { buffered: ParsedEvent[] } | null = null;
    /** 快照序号：回来的结果如果不是最新的那份，直接丢掉，别把状态倒回去。 */
    let snapshotTicket = 0;

    // 新连接不继承上一条连接的水位（服务端可能已经重启、seq 重新计数）。
    streamRef.current = { ...streamRef.current, appliedSeq: 0 };

    function clearReconnect(): void {
      if (reconnectTimer === null) return;
      window.clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }

    function clearPoll(): void {
      if (pollTimer === null) return;
      window.clearInterval(pollTimer);
      pollTimer = null;
    }

    function closeSource(): void {
      if (!source) return;
      source.onopen = null;
      source.onmessage = null;
      source.onerror = null;
      source.close();
      source = null;
    }

    /**
     * 全量快照。成功返回 true；失败时保留已有画布（T4：断线不清空）。
     *
     * 快照与增量是两条并发的路：`GET /nodes` 返回的是「发出请求那一刻」的服务端
     * 全量。若请求在途期间应用了 node.remove / node.upsert，整表 replace 会把已删
     * 的节点复活、把新节点抹掉——而 `touch()` 对已在线节点不发事件，复活能一直挂到
     * 下一次状态翻转。所以先记下发出时的 `revision`，落地时若变了就以快照为底重放
     * 这期间的增量（见 `applySnapshot`）。
     */
    async function snapshot(): Promise<boolean> {
      const issuedRevision = streamRef.current.revision;
      const buffered: ParsedEvent[] = [];
      const ticket = ++snapshotTicket;
      inFlight = { buffered };
      try {
        const data = await api<NodeListResponse>('/admin/api/nodes');
        if (cancelled) return false;
        // 期间又发了新的快照：以新的为准，这份结果扔掉。
        if (ticket !== snapshotTicket) return true;
        const map: Record<string, NodeView> = {};
        for (const item of Array.isArray(data.items) ? data.items : []) {
          const node = whitelistNode(item);
          if (node) map[node.id] = node;
        }
        const current = streamRef.current;
        const during = current.revision === issuedRevision ? [] : buffered;
        commit(applySnapshot(current, map, during));
        setStatus('ready');
        setError('');
        return true;
      } catch (caught) {
        if (cancelled) return false;
        if (ticket !== snapshotTicket) return true; // 已被更新的快照取代，别覆盖它的结果
        const message = describeError(caught);
        if (message.length === 0) return false;
        setError(message);
        setStatus((current) => (current === 'ready' ? current : 'error'));
        return false;
      } finally {
        if (inFlight !== null && inFlight.buffered === buffered) inFlight = null;
      }
    }

    function startPolling(): void {
      closeSource();
      clearReconnect();
      setNextRetryAt(null);
      setLive('polling');
      if (pollTimer !== null) return;
      const tickOnce = (): void => {
        if (cancelled) return;
        void snapshot();
      };
      tickOnce();
      pollTimer = window.setInterval(tickOnce, POLL_MS);
    }

    function scheduleReconnect(): void {
      attempts += 1;
      // 从没连上过：大概率是 SSE 在这种会话形态下根本不通（webview 用 Bearer，
      // EventSource 不能加 header），三次之后换轮询，至少画布还能更新。
      if (!openedOnce && attempts >= POLL_FALLBACK_AFTER) {
        startPolling();
        return;
      }
      const delay = Math.min(RECONNECT_MAX_MS, RECONNECT_BASE_MS * 2 ** (attempts - 1));
      setLive('reconnecting');
      setNextRetryAt(Date.now() + delay);
      reconnectTimer = window.setTimeout(() => {
        reconnectTimer = null;
        setNextRetryAt(null);
        void (async () => {
          // 快照失败也继续开流：流可能先于注册表恢复。
          await snapshot();
          if (!cancelled) openStream();
        })();
      }, delay);
    }

    function handleEvent(raw: string, lastEventId: string): void {
      // 解析、归并、「是否落地」都在纯模块里（`ingestStreamEvent`）。这里只剩副作用。
      //
      // 不要在接线层再比一次 seq：resync 帧故意不带 `id:` 行，浏览器沿用的
      // lastEventId 与已应用水位相等，前置去重会把它静默丢掉（P0-1）。
      const ingested = ingestStreamEvent(streamRef.current, raw, lastEventId);
      if (!ingested) return;
      const { event, outcome, landed } = ingested;

      if (landed) {
        // 只缓冲「真的落地了」的事件：把被去重丢弃的旧帧也塞进缓冲，落地重放时
        // 会拿它把快照刚取回的新状态盖回旧值。
        if (inFlight !== null) inFlight.buffered.push(event);
        commit(outcome.state);
      }
      if (outcome.refreshId) scheduleRefresh(outcome.refreshId);
      // 环溢出的缺口只能靠整表重拉收口（P0-1）。
      if (outcome.needsSnapshot) void snapshot();
    }

    function openStream(): void {
      if (cancelled) return;
      closeSource();
      setLive('connecting');
      const es = new EventSource('/admin/api/stream');
      source = es;
      es.onopen = () => {
        if (cancelled) return;
        attempts = 0;
        openedOnce = true;
        setLive('live');
        setNextRetryAt(null);
        // 快照与订阅之间有一个窗口：服务端对新订阅者从 head 起不回放，
        // 窗口内发生的 node.remove 会静默丢失。订阅建立后再拉一次幂等快照收口。
        void snapshot();
      };
      es.onmessage = (message: MessageEvent<string>) => {
        if (cancelled) return;
        handleEvent(message.data, message.lastEventId);
      };
      es.onerror = () => {
        if (cancelled) return;
        closeSource();
        scheduleReconnect();
      };
    }

    setStatus((current) => (current === 'ready' ? current : 'loading'));
    void (async () => {
      const ok = await snapshot();
      if (cancelled) return;
      if (ok) openStream();
      else scheduleReconnect();
    })();

    return () => {
      cancelled = true;
      closeSource();
      clearReconnect();
      clearPoll();
    };
  }, [reloadKey, scheduleRefresh]);

  // 重连倒计时的 500ms 心跳；不在重连中就不开定时器。
  useEffect(() => {
    if (live !== 'reconnecting') return;
    const timer = window.setInterval(() => setTick((value) => value + 1), 500);
    return () => window.clearInterval(timer);
  }, [live]);

  useEffect(
    () => () => {
      for (const timer of refreshTimers.current.values()) window.clearTimeout(timer);
      refreshTimers.current.clear();
    },
    [],
  );

  const reload = useCallback(() => setReloadKey((key) => key + 1), []);

  const items = useMemo(() => Object.values(byId), [byId]);

  const retryIn = useMemo(() => {
    if (nextRetryAt === null) return null;
    // tick 只用于按时间推进重算。
    void tick;
    return Math.max(0, Math.ceil((nextRetryAt - Date.now()) / 1000));
  }, [nextRetryAt, tick]);

  return {
    items,
    byId,
    edgeStates,
    status,
    error,
    live,
    retryIn,
    disabledIds,
    markEnabled,
    reload,
    refreshNode,
  };
}
