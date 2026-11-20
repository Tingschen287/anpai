# Plugin host

Python 3.12 标准库，异步接口。只做清单、进程、协议和授权检查；不持久化。
每个插件一组子进程；安装即信任，同 UID，不是 OS 沙箱。

- `PluginHost(authorize=..., emit=..., panel=None, project=None, gate=None, ...)`。
- `discover(directory)` 读取 `*/manifest.json`，返回 `{path: reason}`；重复 ID 全部拒载。
- `await activate(activation)` 按清单精确匹配激活词；不解释具体插件名称。
- `await start(plugin_id)` 先完成 initialize；`await request(id, method, params)` 只发送动作与生命周期。
- `status(plugin_id)` 返回内部 `state/reason/attempts/retry_at/pid`；由 F 映射到 A 的公开形状。
- `logs(plugin_id)` 最多 64 条 stderr 字节统计，正文全部替换为 `[filtered]`。
- `await stop(plugin_id)`、`await close()` 确保关闭整个进程组并回收直接子进程。

`authorize(plugin_id)` 是同步、即时读取调用方授权状态的回调，返回
`Authorization(enabled, grants, sources, trust)`；默认禁用。
`grants` 必须同时属于清单 permissions；source 必须同时属于清单 events 和授权 sources。
trust 只取此受信回调，插件包中不得携带 trust/plugin_id。
默认权限映射是 `events.emit/panels.update/tasks.project/lifecycle.read/actions.invoke`；
现有契约尚未限定完整词表，F 可用构造参数 `permissions={method: permission}` 对接 A 的词表。

`emit/panel/project` 是异步回调 `(plugin_id, params, authorization) -> RPC result`。
调用方必须在 emit 回调内完成凭据过滤、入账，再返回 `{accepted: true}`；宿主不存原文。过滤只是兜底，秘密仍须从源头隔离。插件不获得窗口 bearer；未来如需服务回调，只能另发不能当窗口凭据使用的代理凭据。
project 回调负责核对 Task 的投影源绑定和版本；panel 回调获得已验证的声明面板。
回调必须可取消且不能阻塞事件循环，超时会隔离插件。
`gate(plugin_id, action_descriptor, params)` 是同步受信动作闸门；缺省拒绝。
宿主只执行 local 动作；external 必须在上游产生影子结果，不能调用插件。

内部状态：stopped、initializing、running、stopping、lost、crashed、timed_out、quarantined。
RPC 默认 30 秒，停止默认 1 秒；测试可缩短。
不自动重放动作、不自动重启；调用方显式 start 也受指数退避与默认总计 3 次启动限制。
超时/断线的动作结果须由上游记 unknown。
每连接最多 16 个待处理包、16 个在途请求、4096 个请求 ID；
stdout 总量 16 MiB、stderr 总量 1 MiB，超限隔离。单行不含换行最多 1 MiB（字节）。
预算属于连接生命周期，耗尽后调用方可在退避内有界重连；历史 ID 不无限增长。
子进程只获固定 PATH/LANG/PYTHONUNBUFFERED，不继承 HOME 或服务环境。

验证：`.venv-dev/bin/python -m unittest discover -s tests/core/plugin_host -v`。
真实子进程、真实管道；不加载用户插件、不启动 GUI。
