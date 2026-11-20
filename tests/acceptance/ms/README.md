# MS 无界面验收

从仓库根目录独立运行，传入要验收的产品源码目录：

```bash
PYTHON312="$(command -v python3.12)" bash tests/acceptance/ms/acceptance.sh "$PWD"
```

脚本逐项输出 01–20 的 `PASS` 或 `FAIL`；任何一项失败时返回非零。每项使用临时数据目录和测试模式服务，CLI 命令先解析到临时假夹具。脚本不属于冒烟或 CI。

正式模式隔离检查可独立运行：

```bash
python3.12 -B -m unittest discover -s tests/acceptance/ms -p test_production.py -v
```

当前基线的实际结果和尚缺的夹具能力见 `BASELINE.md`。
