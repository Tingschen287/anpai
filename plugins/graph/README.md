# Graph 就绪事件

源码服务发现随仓交付的 Graph 插件。通过现有插件设置启用 `graph`，授予 `events.emit`。
在服务数据目录的 `plugins/graph/projects.json` 登记项目 ID 和相对 `--workspace` 的项目路径。

```json
{"demo-project": "projects/demo-project"}
```

插件每隔五秒调用仓内控制器的 `next`，以成功返回的节点为准。
调用前后通过 `read-project` 核对项目绑定、Graph 版本和事件游标。
任一项目的 `next` 退出非零时，本轮暂停投递所有就绪事件。
控制器运行环境沿用项目控制器的 Python 和 PyYAML 依赖。

正文包含 `kind: "node.ready"` 和 `graph_ref: {"project": "demo-project", "node": "build"}`。
每个项目节点使用一个稳定业务键 `node.ready:<project>:<node>`。宿主收到重投后复用原 Event。
插件目录的 `scan-status.json` 记录最近一次扫描的开始时间和各项目结果。控制器退出非零时，诊断记录命令和退出码。只有本轮发现的就绪节点都已获持久回执，该项目才记为 `settled`。

## Task 投影

给已启用的 Graph 授予 `tasks.project` 后，服务根据 Task 的 `graph_ref`
登记投影源。插件只收到该源绑定的 Task ID 和项目节点引用。
控制器的 `read-node-directory` 提供状态，`read-events` 提供该节点最近事件的 seq。
节点有第一条本节点事件后才产生可持久化的观察。查看原始状态和应用结果可调用
`GET /v1/tasks/{id}/projection`。

Graph 已接受的节点还要等本地 Run 全部结束，并由独立 reviewer 通过现有 Review
入口提交匹配当前 Task 修订和 Run 水位的通过记录。宿主重新检查来源的启用状态和授权，
重试最新已保存的观察；这一步不依赖插件连接或控制器在线。插件重连后会跳过宿主已
保存且内容相同的观察，状态或修订变化仍会重新投递。
控制器读不到时，插件设置的运行状态会提示来源不可用；已应用的投影和待重试的
终态观察仍可查看。
当前契约只提供 `REVIEW_REQUIRED` 一种未应用原因；撤权后即使 Review 已通过，
投影仍会显示该值，直到授权恢复且宿主完成重试。

## 右栏目录

启用 Graph 并授予 `panels.update` 后，插件发布右栏 `graph/directory` 列表。
行 ID 是服务绑定的项目 ID，标签是控制器返回的简称（无简称时使用 ID）。
只显示通过控制器校验的项目，按 ID 排序，面板最多 50 行；完整目录通过 Graph 分页接口取得。
选择项目后使用相同项目 ID 读取节点目录；改变选择或项目版本时，客户端须丢弃旧的节点和证据响应。
撤销授权或停用后不再发布更新，恢复授权后重新核验并发布。
未启用、未获授权或未通过内置身份校验时，插件目录不暴露 Graph 面板；直接读取旧面板返回 403。
