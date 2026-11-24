# Graph 就绪事件

源码服务发现随仓交付的 Graph 插件。通过现有插件设置启用 `graph`，授予 `events.emit`。
在服务数据目录的 `plugins/graph/projects.json` 登记项目 ID 和相对 `--workspace` 的项目路径。

```json
{"demo-project": "projects/demo-project"}
```

插件每隔五秒调用仓内控制器的 `read-project` 和 `read-node-directory`。
项目 ID、Graph 版本与事件游标一致时，才为控制器标记为 `ready` 的节点发送事件。
控制器运行环境沿用项目控制器的 Python 和 PyYAML 依赖。

正文包含 `kind: "node.ready"` 和 `graph_ref: {"project": "demo-project", "node": "build"}`。
每个项目节点使用一个稳定业务键 `node.ready:<project>:<node>`。宿主收到重投后复用原 Event。
插件目录的 `scan-status.json` 记录最近一次扫描的开始时间和各项目结果。只有本轮发现的就绪节点都已获持久回执，该项目才记为 `settled`。
