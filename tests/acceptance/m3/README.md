# M3 无窗口验收（01–20）

从仓库根目录运行：

```sh
LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py \
  --output tests/acceptance/m3/DEFAULT-RESULTS.json \
  --markdown tests/acceptance/m3/RESULTS.md
LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/driver_checks.py
```

`--point 01 --point 18` 可只运行选定编号。默认跑满 20 条，JSON 逐条写 PASS/FAIL/SKIP 和理由，有 FAIL 返回 1。12 的自动部分与窗口环节分别记账。19、20 仅因窗口限制 SKIP。没有使用 SKIP 隐藏未实现的产品或驱动入口。

第 13、14 项的隔离服务将事件接收时间和额度时钟设为同一个模拟时间，重启后保留起始时间；跨午夜和夏令时场景继续通过 F4 推进。默认起始时间均为 `2026-11-11T12:00:00+00:00`；可分别设置 `ANPAI_M3_POINT13_CLOCK` 或 `ANPAI_M3_POINT14_CLOCK` 验证其他起始日期，必须带时区。每项设置只作用于对应编号。第 13 项还明确断言：午夜前已准入的排队事件跨日后拒绝启动，同日推进时钟的同样事件必须放行（同日对照），并比较跨日前后的完整额度账目（所有桶）。

依赖与 M2 一样：Python 3.12 标准库、现有 M1 驱动、M2 HTTP/schema/WS 助手和 sqlite3 只读命令。所有子进程继承 LC_ALL=C；服务仅获 PATH、临时目录、隔离 HOME 等环境白名单。显式关闭真实 CLI 开关，不继承代理、云账号或真实模型凭据。数据和工作空间在独立短临时目录中。合成插件经真实宿主发现和 stdio 运行；钉钉只读合成离线上游。夹具输入文件只存测试生成的合成刺激，产品的持久化及日志另行核查。

本单不运行 App、swift test、ANPAI_WINDOW_TESTS、包窗口检查或 tests/ui。F7 只写试用说明。完整覆盖边界、接线入口及当前契约对照见 [SCOPE.md](SCOPE.md)，当前默认结果见 [RESULTS.md](RESULTS.md)。默认结果中的 FAIL 区分已复现产品缺陷与确实缺失的产品入口；不能视为产品完整安全验收。
