# b4-g5-toolcall 批次结果（G5 抓包验收：主用例真驱动 tools/call）

分支 `tmp/b4-g5-toolcall`，基线 `dev_gingshan@261f24e`。不 push。
本批**只改测试与测试夹具**（`core/tests/e2e/test_g5_wire_capture.py`、
`tests/fixtures/fake_module.py`），未改生产代码。

## 改前：G5 只证明了什么

主用例 `test_g5_the_wire_carries_no_plaintext_tool_arguments` 只发了
`module/heartbeat`：

```python
hb = client.call("module/heartbeat", {"probe": f"/tmp/{CANARY}.txt"})
```

因此绿灯只能证明两件事：

1. `module/register`（manifest description 里的 canary）与
   `module/heartbeat`（params 里的 canary）在解开 WS 掩码后看不到明文；
2. 两帧都是 Noise 密文（首字节 `0x01`、无 `jsonrpc`、可打印率 < 90%）。

它**从未走过 `tools/call`**——而文件路径、凭据这些工具参数才是 AC-3 真正要
保护的东西。`router/caller -> tools/call` 这条生产路径从没上过 wire，用它当
「工具参数 0 泄漏」的发布证据属于证据强度不足。

## 改后：多证明了什么

### 1. 主用例真的发起并完成了一次 `tools/call` 往返

- 新增 `loop_box`：`live_core` 里的 uvicorn 子类 `_LoopCapturingServer` 在
  `serve()` 里记录 `asyncio.get_running_loop()`，因为
  `uvicorn.Server.run()` 内部 `asyncio.run()` 新建的 loop 才是连接所属的
  loop；在别的 loop 上调度会让 pending-request future 跨 loop。
- 在模块注册成功后，用 `asyncio.run_coroutine_threadsafe(app.router.call(...), loop)`
  驱动生产 router：`tool_id = "com.example.fs/read_file"`（形状来自
  `dispatch.Router._targets` 的 `<module_id>/<tool>` 与 `build_snapshot` 的
  `f"{record.module_id}/{spec.name}"`），args 为 `{"path": "/tmp/<canary>.txt"}`，
  `session_id="g5-session"`。
- 阳性对照（真往返，不是「字节数变多」的间接推断）：
  - `result.ok is True`、`result.tool_id == "com.example.fs/read_file"`、
    `result.result == {"content": RESULT_TEXT}`；
  - 模块侧 `tools/call` handler 收到 1 次调用，`params.tool == "read_file"`、
    `params.args.path` 含 canary、`params.ctx == {"session_id": "g5-session"}`。
  - 模块能回答就说明请求帧确实过了被记录的 socket：`RecordingProxy._pump`
    先落盘再转发，请求字节在模块收到之前已记录。

### 2. `FakeModule` 从「纯客户端」变成「能应答 core 请求」

原夹具只有一个读者：`call()` 发请求后自己 `recv` 到自己的回复，无法响应
core 发来的 `tools/call`。重构为：

- `__init__` 完成握手后启动唯一读者线程 `_read_loop`（`websockets.sync`
  只允许一个读者）；
- 方法-less 帧按 `id` 投递给 `call()` 的 `queue.Queue` 等待者；
- 带 `method` 的帧按 `serve_requests({...})` 注册的 handler 分发，回了
  `{"jsonrpc":"2.0","id":...,"result":...}`；通知（无 id，如
  `module/config`、`tools/cancel`）只派发不应答；未注册方法回 `NOT_FOUND`；
- `seal + ws.send` 在同一把锁内完成：replay window 是严格字典序，两个线程
  并发 seal 可能让第 N+1 帧先上线、被 core 拒收；
- 连接关闭/坏帧会唤醒所有等待者（`VadeError("UNAVAILABLE", ...)`），
  不再永久挂住 `call()`。

现有 4 个使用该夹具的测试文件全部保持绿（`test_live_server.py`、
`test_ui_modules_ws.py`、`test_blob_token_ws.py`、本文件），夹具签名与默认
参数不变。

### 3. 明文扫描加严（只加不删）

原有断言全部保留（canary 双向 0 命中、`read_file` 0 命中、≥700B、首字节
`0x01`、无 `jsonrpc`、可打印率 < 90%），新增：

- `b"tools/call"` 不得出现在任一方向解封装后的载荷里（方法名本身也泄漏
  「正在调工具」）；
- 模块回答内容 `RESULT_TEXT` 不得出现（工具结果同样只能以密文上线）。

## 真实输出

验收命令（分支内）：

```
PYTHONPATH=core:protocol/core/python .../python -m pytest core/tests/e2e/test_g5_wire_capture.py -q
→ 3 passed, 1 warning in 10.83s
```

全量回归（连跑两遍）：

```
PYTHONPATH=core:protocol/core/python .../python -m pytest core/tests/e2e core/tests/transport -q
→ RUN 1: 73 passed, 10 warnings in 37.43s
→ RUN 2: 73 passed, 10 warnings in 32.87s
```

字节数（临时 print 实测后已移除）：

```
G5BYTES c2s=1263 decoded_c2s=1028 s2c=731
```

`decoded_c2s`（1028B）已明显超过「register + heartbeat」的量级；新增的
`tools/call` 请求帧与模块应答分别计入 c2s / s2c。

### 变异验证（证明新断言不是空转）

| 变异 | 结果 | 还原 |
|---|---|---|
| 不调用 `client.serve_requests(...)`（模块不答 `tools/call`） | 主用例在阳性对照处真红：`tools/call did not succeed: ... code='NOT_FOUND', message="fake module has no handler for 'tools/call'"` | `cp` 备份还原，md5 `660a92f9f4de8701463cac6882adab5c` 一致 |
| `tool_id` 改成 `com.example.fs__read_file`（错误形状） | 主用例真红：`code='UNAVAILABLE', message="no online instance for 'com.example.fs__read_file'"`，证明路由确实经 registry | 同上还原 |

这两条变异说明：`result.ok` / 模块 handler 断言承重，`tool_id` 形状不是猜的。

## 未做的事（诚实口径）

- 没有跑 Gradle / cargo；没有 push。
- 仍用记录型 TCP 代理代替 tcpdump（容器缺 `libpcap0.8t64`），真机/真网络
  tcpdump 复验仍未覆盖，沿用原文件的口径。
- 主用例直接驱动生产 `app.router.call`，没有起真 LLM 走完整回合——路由、
  实例选择、`ConnectionCaller`、Noise 传输都是生产对象，但「LLM 决定调工具」
  这一段不在本用例里。
- 端到端变异（把 `CryptoSession.seal` 改成明文发送）仍不可行：协议会先坏，
  得到 `TimeoutError` 而非断言红（原文件已记录该限制）。本批的替代自证是
  阴性对照 + 载荷熵断言 + AEAD 往返 + 新的模块侧真应答。
- 未给 `FakeModule` 增加主动发通知/事件的 API；只加了应答 `serve_requests`。
