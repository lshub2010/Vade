/**
 * 拓扑流的纯归并逻辑：SSE 事件 / 全量快照 → 下一份视图。
 *
 * 抽出来的唯一目的是可测：`useTopology` 里所有状态推导都走这里，测试用
 * `node --test` 直接跑（Node 原生 type stripping），不需要 jsdom / React。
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
 */

import type { NodeView } from '../../app/types';

export type Raw = Record<string, unknown>;

export interface EdgeOverlay {
  /** 后端给的边状态，原样使用。 */
  state: string;
  /** 只有 rejected 才有（`reason` 不进 NodeView 白名单，只从事件来）。 */
  reason: string | null;
  since: number | null;
}

export interface ParsedEvent {
  seq: number | null;
  type: string;
  data: Raw;
}

/** 归并状态。byId/edgeStates 是不可变的 map，每次变更换一个新对象。 */
export interface StreamState {
  byId: Record<string, NodeView>;
  /** Explicit operator state only. Missing entries are unknown, not enabled. */
  enabledById?: ReadonlyMap<string, boolean>;
  edgeStates: Record<string, EdgeOverlay>;
  /** 已应用的最大 seq；0 = 无水位（新连接 / 刚做过全量快照）。 */
  appliedSeq: number;
  /** 单调递增的落地计数：快照在途时用它判断这期间有没有增量被应用。 */
  revision: number;
}

export function emptyStreamState(): StreamState {
  return { byId: {}, edgeStates: {}, appliedSeq: 0, revision: 0 };
}

export interface ApplyResult {
  state: StreamState;
  /** 这条事件说明增量已经有缺口，必须整表重拉。 */
  needsSnapshot: boolean;
  /** 这条事件要求回头拉一次该节点的真值（`NON_VIEW_KEYS`）。 */
  refreshId: string | null;
}

function isRecord(value: unknown): value is Raw {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function asString(value: unknown): string | null {
  return typeof value === 'string' ? value : null;
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function asStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((entry): entry is string => typeof entry === 'string');
}

/**
 * 白名单化：只复制契约里有的字段。
 * `id` 与 `state` 是「这是一个完整节点」的最低要求；缺任一个返回 null，
 * 调用方会走增量/刷新分支，而不是拿着半条数据覆盖画布。
 */
export function whitelistNode(raw: unknown): NodeView | null {
  if (!isRecord(raw)) return null;
  const id = asString(raw.id);
  const state = asString(raw.state);
  if (!id || !state) return null;

  return {
    id,
    kind: raw.kind === 'device' ? 'device' : 'module',
    module_id: asString(raw.module_id) ?? '',
    instance_id: asString(raw.instance_id) ?? '',
    label: asString(raw.label),
    capabilities: asStringArray(raw.capabilities),
    state,
    endpoint: asString(raw.endpoint),
    protocol: asString(raw.protocol) ?? 'vade/v1',
    version: asString(raw.version),
    auth_mode: asString(raw.auth_mode),
    rtt_ms: asNumber(raw.rtt_ms),
    last_seen: asNumber(raw.last_seen),
    x: asNumber(raw.x),
    y: asNumber(raw.y),
    revoked: raw.revoked === true,
    tool_count: asNumber(raw.tool_count) ?? 0,
    tool_names: asStringArray(raw.tool_names),
  };
}

/** 增量补丁：只接受 NodeView 里存在的字段，且类型要对得上。 */
function patchNode(node: NodeView, changes: Raw): NodeView {
  const next: NodeView = { ...node };
  if (typeof changes.label === 'string' || changes.label === null) next.label = changes.label as string | null;
  if (typeof changes.state === 'string') next.state = changes.state;
  if (typeof changes.endpoint === 'string' || changes.endpoint === null) {
    next.endpoint = changes.endpoint as string | null;
  }
  if (typeof changes.version === 'string' || changes.version === null) next.version = changes.version as string | null;
  if (typeof changes.auth_mode === 'string' || changes.auth_mode === null) {
    next.auth_mode = changes.auth_mode as string | null;
  }
  if (typeof changes.rtt_ms === 'number' || changes.rtt_ms === null) next.rtt_ms = changes.rtt_ms as number | null;
  if (typeof changes.last_seen === 'number' || changes.last_seen === null) {
    next.last_seen = changes.last_seen as number | null;
  }
  if (typeof changes.revoked === 'boolean') next.revoked = changes.revoked;
  if (typeof changes.tool_count === 'number') next.tool_count = changes.tool_count;
  if (Array.isArray(changes.tool_names)) next.tool_names = asStringArray(changes.tool_names);
  return next;
}

/** 这些键只影响 core 的治理状态，不体现在 NodeView 上 → 需要回头拉一次真值。 */
const NON_VIEW_KEYS = ['enabled', 'concurrency', 'risk'];

/** `data: {"type":"node.upsert",...}` + SSE `id:` 行。格式见 stream.py。 */
export function parseStreamEvent(raw: string, lastEventId: string): ParsedEvent | null {
  let payload: unknown;
  try {
    payload = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isRecord(payload)) return null;
  const type = asString(payload.type);
  if (!type) return null;
  const seq = Number.parseInt(lastEventId, 10);
  return { seq: Number.isFinite(seq) ? seq : null, type, data: payload };
}

function withoutKey<T>(record: Record<string, T>, key: string): Record<string, T> {
  if (!(key in record)) return record;
  const next = { ...record };
  delete next[key];
  return next;
}

/** 变更计数 +1：只有真的改了 map 才调用。 */
function bumped(
  base: StreamState,
  patch: Partial<Pick<StreamState, 'byId' | 'edgeStates'>>,
): StreamState {
  return { ...base, ...patch, revision: base.revision + 1 };
}

/**
 * 一条 SSE 事件 → 下一份状态。
 *
 * 纯函数：不碰 React、不发请求；需要副作用时由调用方按 `needsSnapshot` /
 * `refreshId` 去触发（快照重拉、对单节点回拉真值）。
 */
export function applyStreamEvent(state: StreamState, event: ParsedEvent): ApplyResult {
  const unchanged: ApplyResult = { state, needsSnapshot: false, refreshId: null };

  // P0-1：resync 必须先于 seq 去重判定。`stream.py` 对 resync 帧故意不发 `id:` 行，
  // 浏览器于是沿用上一条帧的 lastEventId → 这条帧的 seq 与 appliedSeq 相等。
  // 若先做去重，它会当成「重连重放」被丢弃，环溢出留下的空洞就永久固化：
  // node.remove 丢了 = 幽灵节点，而且不会有任何报错。
  if (event.type === 'resync') {
    // 环溢出：服务端不重放历史，只说明「你的 cursor 已经追不上了」。
    // 丢掉水位并整表重拉，否则 node.remove 会永久丢失（幽灵节点）。
    return { state: { ...state, appliedSeq: 0 }, needsSnapshot: true, refreshId: null };
  }

  let base = state;
  if (event.seq !== null) {
    if (event.seq <= base.appliedSeq) return unchanged; // 重连重放：丢弃
    base = { ...base, appliedSeq: event.seq };
  }

  const data = event.data;
  const rawId = asString(data.id) ?? asString(data.node_id);
  const id = rawId ? rawId.replace(/^edge[:/]/, '') : '';

  if (id && (event.type === 'node.upsert' || event.type === 'node.remove')) {
    const changes = isRecord(data.changes) ? data.changes : null;
    const full = whitelistNode(isRecord(data.node) ? data.node : data);
    const remove = event.type === 'node.remove' || full?.revoked || full?.state === 'pending'
      || full?.state === 'rejected';
    if (remove && base.enabledById?.has(id)) {
      const updated = new Map(base.enabledById);
      updated.delete(id);
      base = { ...base, enabledById: updated, revision: base.revision + 1 };
    } else if (!remove && typeof changes?.enabled === 'boolean'
      && (base.byId[id] || full?.id === id)) {
      const updated = new Map(base.enabledById);
      updated.set(id, changes.enabled);
      base = { ...base, enabledById: updated, revision: base.revision + 1 };
    }
  }

  if (event.type === 'node.remove') {
    if (!id) return { state: base, needsSnapshot: false, refreshId: null };
    const byId = withoutKey(base.byId, id);
    const edgeStates = withoutKey(base.edgeStates, id);
    if (byId === base.byId && edgeStates === base.edgeStates) {
      return { state: base, needsSnapshot: false, refreshId: null };
    }
    return { state: bumped(base, { byId, edgeStates }), needsSnapshot: false, refreshId: null };
  }

  if (event.type === 'node.upsert') {
    if (!id) return { state: base, needsSnapshot: false, refreshId: null };
    const full = whitelistNode(isRecord(data.node) ? data.node : data);
    if (full && full.id === id) {
      return {
        state: bumped(base, {
          byId: { ...base.byId, [full.id]: full },
          edgeStates: withoutKey(base.edgeStates, id),
        }),
        needsSnapshot: false,
        refreshId: null,
      };
    }
    const changes = isRecord(data.changes) ? data.changes : null;
    if (!changes) return { state: base, needsSnapshot: false, refreshId: null };
    const refreshId = NON_VIEW_KEYS.some((key) => key in changes) ? id : null;
    const current = base.byId[id];
    if (!current) return { state: base, needsSnapshot: false, refreshId };
    return {
      state: bumped(base, { byId: { ...base.byId, [id]: patchNode(current, changes) } }),
      needsSnapshot: false,
      refreshId,
    };
  }

  if (event.type === 'edge.state') {
    if (!id) return { state: base, needsSnapshot: false, refreshId: null };
    const stateValue = asString(data.state);
    if (!stateValue) return { state: base, needsSnapshot: false, refreshId: null };
    const overlay: EdgeOverlay = {
      state: stateValue,
      reason: asString(data.reason),
      since: asNumber(data.since),
    };
    return {
      state: bumped(base, { edgeStates: { ...base.edgeStates, [id]: overlay } }),
      needsSnapshot: false,
      refreshId: null,
    };
  }

  return { state: base, needsSnapshot: false, refreshId: null };
}

/**
 * 一条原始 SSE 帧 → 解析 + 归并 + 「是否真的落地」判定。
 *
 * 存在的理由只有一个：让接线层（`useTopology.handleEvent`）无判断可做。
 * 之前 `handleEvent` 自己先比一次 seq 再调 `applyStreamEvent`，会把 P0-1 重新引回来
 * ——resync 帧没有 `id:` 行，`lastEventId` 沿用上一条，seq 与 `appliedSeq` 相等，
 * 前置去重静默丢帧，环溢出的空洞永久固化。归并顺序（resync 先于去重）必须只有
 * 一处实现，所以「解析 + 归并」也一起收进来，接线层只剩下发副作用。
 *
 * `landed` 是「这条帧改了状态」：`applyStreamEvent` 对丢弃的帧原样返回同一个 state
 * 引用。调用方据此决定 commit 与否——resync 必须 landed，否则水位永远不会归 0。
 */
export interface IngestResult {
  /** 解析出来的事件（调用方要拿它进快照在途缓冲，重放用）。 */
  event: ParsedEvent;
  outcome: ApplyResult;
  /** 状态引用变了 = 这条帧真的落地了；false = 被去重丢弃或空操作。 */
  landed: boolean;
}

export function ingestStreamEvent(
  current: StreamState,
  raw: string,
  lastEventId: string,
): IngestResult | null {
  const event = parseStreamEvent(raw, lastEventId);
  if (!event) return null;
  const outcome = applyStreamEvent(current, event);
  // 引用比较：丢弃路径返回的是入参 state 本身，所以这一个判断就够。
  return { event, outcome, landed: outcome.state !== current };
}

/** A second list at SSE open often exactly matches the first. Reuse the
 * graph inputs in that case, but compare every public field (including
 * ordered capabilities and tool names) so real changes are never hidden. */
function sameSnapshot(a: Record<string, NodeView>, b: Record<string, NodeView>): boolean {
  const ids = Object.keys(a);
  if (ids.length !== Object.keys(b).length) return false;
  return ids.every(id => {
    const one = a[id];
    const other = b[id];
    if (!other) return false;
    if (one === other) return true;
    const keys = Object.keys(one) as Array<keyof NodeView>;
    return keys.length === Object.keys(other).length && keys.every(key => {
      const x = one[key];
      const y = other[key];
      return x === y || (Array.isArray(x) && Array.isArray(y) && x.length === y.length &&
        x.every((value, i) => value === y[i]));
    });
  });
}

/**
 * 快照落地。`buffered` 是快照在途期间已经应用过的增量事件。
 *
 * P1-E：快照请求与增量是同一条连接上的两条路，快照返回的是「发出请求那一刻」的
 * 服务端全量。如果这期间应用过 node.remove / node.upsert，直接 replace 会把已删的
 * 节点复活、把新节点抹掉，而且 `touch()` 对在线节点不发事件，复活能一直挂到下一次
 * 状态翻转。所以：以快照为底，把在途期间的增量按原序重放一遍（last-write-wins，
 * 重放幂等），代价只是一次内存 map 复制，比「丢弃快照再重拉」少一次往返、也不自激。
 */
export function applySnapshot(
  state: StreamState,
  snapshotById: Record<string, NodeView>,
  buffered: readonly ParsedEvent[] = [],
  disabledIds?: unknown,
): StreamState {
  const enabledById = new Map<string, boolean>();
  // Older C-08 snapshots have no governance marker. A malformed list must
  // not silently mark every disconnected module as enabled either.
  if (Array.isArray(disabledIds) && disabledIds.every((id) => typeof id === 'string')) {
    const disabled = new Set(disabledIds);
    for (const node of Object.values(snapshotById)) {
      if (!node.revoked && node.state !== 'rejected' && node.state !== 'pending') {
        enabledById.set(node.id, !disabled.has(node.id));
      }
    }
  }
  let next: StreamState = {
    byId: { ...snapshotById },
    enabledById,
    edgeStates: {},
    appliedSeq: 0,
    revision: state.revision + 1,
  };
  for (const event of buffered) {
    // resync 只是「你必须重拉」这句话本身，重放没有意义（它的 seq 还是被继承来的）。
    if (event.type === 'resync') continue;
    next = applyStreamEvent(next, event).state;
  }
  // 水位回 0：这份快照是服务端当前全量，之后的帧（含服务端重启后重新计数的 seq）
  // 一律照收。去重只服务于「同一条连接上的重复投递」。
  return {
    ...next, appliedSeq: 0,
    byId: sameSnapshot(state.byId, next.byId) ? state.byId : next.byId,
    edgeStates: !Object.keys(state.edgeStates).length && !Object.keys(next.edgeStates).length
      ? state.edgeStates : next.edgeStates,
  };
}
