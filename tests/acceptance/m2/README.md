# M2 无界面验收（01–20）

只运行 Python 3.12 客户端和 `python3.12 -m core.api`。不运行 App 可执行文件，不执行 `open`，不打开窗口，不运行 `tests/package/check-app.sh`。需要窗口的步骤在 [OWNER-TRIAL.md](OWNER-TRIAL.md)。

从仓库根目录：

```sh
export PY312="$HOME/.local/bin/python3.12"
PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m2/run.py --output tests/acceptance/m2/DEFAULT-RESULTS.json
```

默认记录见 [RESULTS.md](RESULTS.md)。

也可 `"$PY312" -m unittest discover -s tests/acceptance/m2 -v`。`--point 01 --point 07` 只跑列出的编号。

每项使用隔离数据目录。服务由 M1 驱动拉起：显式 `--data-dir`、`--test-config`、`ANPAI_TEST_MODE=1`，只听临时 `127.0.0.1` 端口。fake 走产品 Claude 适配器，不调用模型。故障走 `core.testing` 控制口。SQLite 只读核对。`ps` 和 `lsof` 固定 `LC_ALL=C`。

未实现的 HTTP 入口失败信息以 `未实现入口:` 开头（HTTP 501 / `NOT_IMPLEMENTED`，或契约里没有该方法时的 404）。E1 还不认识的故障同样以 `未实现入口: 测试故障 …` 失败，不改数据库补洞。

真连接器默认跳过。要复验时打开其中一个：

```sh
ANPAI_M2_REAL_ACP=1
ANPAI_M2_REAL_CODEX=1
ANPAI_M2_REAL_GROK=1
```

三个都没开时，18 整条跳过。05、06、13 的自动部分先跑；自动部分过了才跳过真连接器。11、12 记录无界面 fake 部分的结果，真实连接器统一留在 18、窗口交接留在 20 和 OWNER-TRIAL.md，不能据此宣称实测通过。原有七项跳过保持不变，不因接通 11、12 新增跳过。列表里出现某个连接器不算 18 通过。

01 让 fake 主管在自己的会话环境里执行真实 `anpai task` / `anpai run`（标准输入是契约 `TaskInput` / `RunInput` JSON）。03、04 把 owner 规则写在夹具 `workspace/m2/owner-rules.json`（`version`、`rules[]` 的 `id` / `op=disable|prefer|demote` / `target` / `quote`，可选 `since` / `until` 为 YYYY-MM-DD）。派工必须读这份文件。契约里还没有规则字段；产品若用别的入口，改验收去调那个入口，不要改规则含义。

19、20 只在 OWNER-TRIAL.md。后台跳过，不开窗口。
