# b1-adminui-resync 批次结果

基线 `dev_gingshan@b029760`，分支 `tmp/b1-adminui-resync`。范围：只动 `admin-ui/`。

## 缺陷与修法

### P0-1 resync 帧被 seq 去重吃掉（死代码）

`stream.py:format()` 对 resync 帧**故意不发** `id:` 行（`core/vade/admin/stream.py:92,110`），
浏览器的 `MessageEvent.lastEventId` 于是沿用上一条帧的值。`parseStreamEvent` 的 `seq` 正是从
`lastEventId` 解析来的，所以 resync 帧到达时 `event.seq === appliedSeq`：

```
:312  if (event.seq <= appliedSeq) return;   // ← 先命中这里
:321  if (event.type === 'resync') { appliedSeq = 0; snapshot(); }  // ← 永不执行
```

慢消费者落后超过缓存环容量后，服务端只发 resync 不回放历史；这条帧被丢弃 = 空洞永久固化，
`node.remove` 丢失即幽灵节点，且没有任何报错。

**修法**：`applyStreamEvent` 把 `resync` 判定提到 seq 去重**之前**，仍然 `appliedSeq = 0` 且
`needsSnapshot = true`（hook 侧继续 `void snapshot()` 整表重拉）。

### P1-E 快照覆盖已应用的增量

`snapshot()` 原文结尾无条件 `setById(map); appliedSeq = 0`。快照请求在途期间到达并应用的
`node.remove` / `node.upsert` 会被旧全量盖回去（已删节点复活、新节点消失）。`touch()` 对
已在线节点不发事件（`core/tests/admin/test_node_contracts.py:322-325` 钉住），复活会一直挂到
下一次状态翻转。

**修法（选「重放在途增量」，不选「丢弃重拉」）**：`snapshot()` 记下发出请求时的
`streamRef.current.revision`（下称 `issuedRevision`），并把期间**真正落地**的事件按原序收进
`buffered`；落地时若 `revision` 已变，则 `applySnapshot(state, snapshotMap, buffered)` =
以快照为底 + 重放缓冲。理由：重放是幂等的（同一 seq 不会重复应用，事件本身 last-write-wins），
比「丢弃结果再重拉」少一次往返，也不会自激（重拉又撞上增量再重拉）。

两个配套细节：

- 只缓冲「真的落地了」的事件（`outcome.state !== streamRef.current`）。把被去重丢弃的旧帧也
  塞进缓冲，会在重放时把快照刚取回的新状态盖回旧值。
- 加 `snapshotTicket`：被更新快照取代的过期结果直接丢弃，不再整表 replace（并发快照
  —— 重连快照 + `onopen` 快照 —— 否则会把状态倒回去）。

## 前端测试基础设施（零新增依赖）

- `admin-ui/package.json` 加 `"test": "node --test test/"`，其它 script 未动。
- 新增 `admin-ui/test/topology-stream.test.ts`，`node:test` + `node:assert/strict`，靠 Node 原生
  type stripping 直接 import `.ts`，不装 jsdom、不渲染 React。
- 为可测把归并逻辑抽成纯模块 `admin-ui/src/canvas/state/topologyStream.ts`
  （`applyStreamEvent` / `applySnapshot` / `parseStreamEvent` / `whitelistNode` /
  `emptyStreamState` / 类型）。`useTopology` 只是连接、退避与副作用触发；状态真源收敛成一个
  `streamRef` + `commit()`。具名导出，测试直接 `import`。
- `test/` 不在 `tsconfig.json` 的 `include` 里，所以 `src` 仍然碰不到 node 内置模块
  （`types: []` 不破）。

覆盖点：resync（无 id 行 + lastEventId 沿用上一条）必须触发重拉且水位归 0 / 正常去重仍生效
（重复与更小 seq 丢弃、更大接收）/ resync 之后紧接的 `node.remove` 不被误丢 / P1-E 在途
`node.remove` 不被复活 / P1-E 在途新增节点不被抹掉 / 无在途增量时仍是整表替换。

## RED（修复前，真实输出）

先做了一次纯搬运（`b16238f`，行为与基线一致：resync 判定仍在去重之后，`applySnapshot`
仍是无条件 replace），再跑测试拿 RED：

```
✖ P0-1 resync 无 id 行、lastEventId 沿用上一条 seq 时，仍必须触发整表重拉 (33.111307ms)
✔ 正常帧的 seq 去重仍然生效：重复与更小的 seq 丢弃，更大的接收 (5.664077ms)
✖ resync 之后紧接的 node.remove 不会被去重误丢 (12.056077ms)
✖ P1-E 快照在途期间应用了 node.remove，落地时不得复活该节点 (16.888307ms)
✖ P1-E 快照在途期间新增的节点，落地时不得被旧全量抹掉 (4.355923ms)
✔ 没有在途增量时快照仍是整表替换（服务端已删的节点要消失） (9.448ms)
ℹ tests 6
ℹ suites 0
ℹ pass 2
ℹ fail 4
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
ℹ duration_ms 1228.939307

✖ failing tests:

test at test/topology-stream.test.ts:43:1
✖ P0-1 resync 无 id 行、lastEventId 沿用上一条 seq 时，仍必须触发整表重拉 (33.111307ms)
  AssertionError [ERR_ASSERTION]: resync 不能被 seq 去重吃掉，必须置 needsSnapshot

  false !== true

      at TestContext.<anonymous> (file:///root/HermesWorkspace/Vade-wt/b1-adminui-resync/admin-ui/test/topology-stream.test.ts:50:10)

test at test/topology-stream.test.ts:69:1
✖ resync 之后紧接的 node.remove 不会被去重误丢 (12.056077ms)
  AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:

  9 !== 0

      at TestContext.<anonymous> (file:///root/HermesWorkspace/Vade-wt/b1-adminui-resync/admin-ui/test/topology-stream.test.ts:72:10)

test at test/topology-stream.test.ts:80:1
✖ P1-E 快照在途期间应用了 node.remove，落地时不得复活该节点 (16.888307ms)
  AssertionError [ERR_ASSERTION]: 旧快照不能把已删节点复活
      at TestContext.<anonymous> (file:///root/HermesWorkspace/Vade-wt/b1-adminui-resync/admin-ui/test/topology-stream.test.ts:93:10)

test at test/topology-stream.test.ts:97:1
✖ P1-E 快照在途期间新增的节点，落地时不得被旧全量抹掉 (4.355923ms)
  AssertionError [ERR_ASSERTION]: 在途新增的节点不能被旧快照抹掉
      at TestContext.<anonymous> (file:///root/HermesWorkspace/Vade-wt/b1-adminui-resync/admin-ui/test/topology-stream.test.ts:105:10)
```

关键一条：resync 那条断言拿到的是 `false !== true`（`needsSnapshot` 没置），
紧随其后的 `9 !== 0` 证明水位也没归零 —— 正是「去重先 return、resync 分支不可达」。

## GREEN（修复后，真实输出）

```
✔ P0-1 resync 无 id 行、lastEventId 沿用上一条 seq 时，仍必须触发整表重拉 (10.626539ms)
✔ 正常帧的 seq 去重仍然生效：重复与更小的 seq 丢弃，更大的接收 (1.798154ms)
✔ resync 之后紧接的 node.remove 不会被去重误丢 (2.402692ms)
✔ P1-E 快照在途期间应用了 node.remove，落地时不得复活该节点 (2.154385ms)
✔ P1-E 快照在途期间新增的节点，落地时不得被旧全量抹掉 (1.55977ms)
✔ 没有在途增量时快照仍是整表替换（服务端已删的节点要消失） (12.955693ms)
ℹ tests 6
ℹ suites 0
ℹ pass 6
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
ℹ duration_ms 1160.549846
```

## 收尾验证

| 项 | 结果 |
|---|---|
| `cd admin-ui && npm run typecheck` | 通过（`tsc --noEmit`，`noUnusedLocals/noUnusedParameters/strict`，`types: []`） |
| `node --test test/` | 6 pass / 0 fail |
| `npm run build` | 通过（`tsc --noEmit && vite build`，1.13s） |
| dist 与源码同步 | 已重建并提交；**再构建一次** `git status --porcelain -- admin-ui/dist` 为空（可复现） |
| `admin-ui/node_modules` 软链 | 用完即删，`git status` 干净，未提交 |
| 产物自证 | `grep -l resync admin-ui/dist/assets/*.js` → `canvas-CH0nl637.js` |

## 改动文件清单

| 文件 | 改动 |
|---|---|
| `admin-ui/src/canvas/state/topologyStream.ts` | **新增**：归并纯逻辑（白名单/parse/applyStreamEvent/applySnapshot/类型） |
| `admin-ui/src/canvas/state/useTopology.ts` | 改为调用纯模块；`streamRef` + `commit` 单一真源；snapshot 记 `issuedRevision` + `buffered` + `snapshotTicket`；`handleEvent` 只用 `applyStreamEvent` 的结果 |
| `admin-ui/test/topology-stream.test.ts` | **新增**：6 条回归 |
| `admin-ui/package.json` | 只加 `"test": "node --test test/"` |
| `admin-ui/dist/**` | 重建（`index.html` + 两个 JS chunk 换 hash；CSS 未变） |

提交（未 push）：

```
b16238f refactor(admin-ui): 抽出可测的流归并纯逻辑 topologyStream
b90808c fix(admin-ui): resync 判定提到 seq 去重之前，并补前端测试基础设施
78224ff chore(admin-ui): 重建 dist（resync 修复同步进产物）
```

## 未做的事 / 风险

1. **CI 没接 `npm test`**。`ci.yml` 的 admin-ui job 用 Node **22**，而 22.x 需要
   `--experimental-strip-types` 才能跑 `.ts`（23.6+ 默认开启）。要接 CI 得把该 job 的
   `node-version` 提到 24/26，或把 script 写成 `node --experimental-strip-types --test test/`。
   本批没有改 CI（避免和其它批次抢同一个 workflow 文件）。
2. **没有 DOM/组件级测试**：`EventSource`/`fetch`/`setTimeout` 的重连、退避、轮询降级仍未覆盖，
   只覆盖了归并逻辑。要覆盖那层就得引 jsdom 或假 EventSource，超出「零依赖」的前提。
3. **两个并发快照**用 `snapshotTicket` 做了「新的赢、旧的结果丢弃」，但没有单测（属于 hook 层）。
4. **`revision` 是新增的内部字段**，不进 `TopologyApi`，外部不可见；快照落地会 +1，语义是
   「落地次数」而非「seq 水位」。
5. 未跑 Gradle / cargo / pytest（不在本批范围）。

---

## 返工：接线级覆盖

### 问题

上一轮的 6 条用例只打纯函数 `applyStreamEvent`。审查实测：把 `handleEvent` 恢复成
「先自己比一次 seq，再调归并」的旧写法，6 条**全绿**——P0-1 可以完整复原而测试毫无反应。
缺的不是逻辑覆盖，是**接线覆盖**：归并顺序错了，和归并之前又被人插了一刀去重，是两种缺陷。

### 改法

| 文件 | 改动 |
|---|---|
| `admin-ui/src/canvas/state/topologyStream.ts` | **新增** `ingestStreamEvent(current, raw, lastEventId)`：解析 → 归并 → 返回 `{ event, outcome, landed }`（解析失败返回 `null`）。`landed` 由 `outcome.state !== current` 引用比较得出 |
| `admin-ui/src/canvas/state/useTopology.ts` | `handleEvent` 只剩副作用：`landed` 决定是否 `buffered.push` + `commit`；`refreshId` → `scheduleRefresh`；`needsSnapshot` → `snapshot()`。**函数体内不再出现任何 seq 比较**，也不再 import `parseStreamEvent`/`applyStreamEvent` |
| `admin-ui/test/topology-wiring.test.ts` | **新增** 4 条：3 条打 `ingestStreamEvent`（喂真实 SSE 帧文本，含「没有 `id:` 行时沿用上一条 lastEventId」的浏览器语义）+ 1 条扫 `useTopology.ts` 源码 |

`handleEvent` 现在全文：

```ts
const ingested = ingestStreamEvent(streamRef.current, raw, lastEventId);
if (!ingested) return;
const { event, outcome, landed } = ingested;
if (landed) {
  if (inFlight !== null) inFlight.buffered.push(event);
  commit(outcome.state);
}
if (outcome.refreshId) scheduleRefresh(outcome.refreshId);
if (outcome.needsSnapshot) void snapshot();
```

### 校验

```
cd admin-ui && npm run typecheck     # 通过
cd admin-ui && node --test test/     # tests 10 / pass 10 / fail 0（原 6 + 新 4）
npm run build                        # 通过（vite 1.37s），dist 已重建并提交
```

### 三条变异（真实输出，跑完逐字节还原，`sha256sum -c` 全 OK）

**变异 A：`applyStreamEvent` 里把 resync 判定挪到 seq 去重之后** → 3 红

```
✖ P0-1 resync 无 id 行、lastEventId 沿用上一条 seq 时，仍必须触发整表重拉
✖ resync 之后紧接的 node.remove 不会被去重误丢
✖ 接线 P0-1：resync 帧沿用上一条 lastEventId 时，必须 landed 且水位归 0、要求重拉
ℹ tests 10  ℹ pass 7  ℹ fail 3
  AssertionError: resync 不能被 seq 去重吃掉，必须置 needsSnapshot
  false !== true                  (topology-stream.test.ts:51)
  AssertionError: 9 !== 0         (topology-stream.test.ts:73)
  AssertionError: resync 必须 landed，否则接线层不 commit，空洞固化
  false !== true                  (topology-wiring.test.ts:94)
```

**变异 B：`handleEvent` 里加回前置 seq 去重** → 1 红（**只有源码守卫能抓**）

```
✖ 源码守卫：handleEvent 内不得出现任何 seq 比较（否则归并顺序可被接线层推翻）
ℹ tests 10  ℹ pass 9  ℹ fail 1
  AssertionError: handleEvent 里出现了 seq 比较：归并顺序必须只由 applyStreamEvent 决定
  actual:   'const peek = parseStreamEvent(raw, lastEventId); ... if (peek.seq <= streamRef.current.appliedSeq) return; ...'
  expected: /\.seq\s*(<=|<|>=|>|===|==|!==|!=)/
```

这条变异**功能测试抓不到**，因为 `handleEvent` 是 `useEffect` 内的闭包，直接调用它需要
`EventSource`/`fetch`/`window`（那层要 jsdom，违反本批「零依赖」前提）。所以守卫扫源码：
截取 `function handleEvent` 到下一个 `function ` 之间，去掉注释后断言不含
`event.seq`、`.seq <=`、`appliedSeq`，并正向断言它确实调了 `ingestStreamEvent(` 且用 `landed` 决定 commit。
「有人在接线层把去重加回来」这个真实发生过的回归，从此必然变红。

**变异 C：`ingestStreamEvent` 把 `landed` 恒返 `false`** → 3 红

```
✖ 接线 P0-1：resync 帧沿用上一条 lastEventId 时，必须 landed 且水位归 0、要求重拉
✖ 接线 P0-1：resync 的 seq 大于水位时同样必须落地（不是「只有撞车才特殊」）
✖ 接线：普通帧的 seq 去重仍生效——重复/更旧的帧 landed 为 false
ℹ tests 10  ℹ pass 7  ℹ fail 3
  AssertionError: 水位推进 = 落地            false !== true   (topology-wiring.test.ts:85)
  AssertionError: false !== true                               (topology-wiring.test.ts:109)
  AssertionError: false !== true                               (topology-wiring.test.ts:121)
```

还原复核：`sha256sum -c` → `topologyStream.ts: OK`、`useTopology.ts: OK`；
`git status --short` 为空（`node_modules` 软链构建后已删）。

### 仍然没覆盖的

`EventSource` 重连/退避/轮询降级、`inFlight` 缓冲的真实时序、并发快照的 `snapshotTicket`
仍属 hook 层，要覆盖得引 jsdom 或假 EventSource。本批只把「归并 + 接线判定」这一步钉死。
