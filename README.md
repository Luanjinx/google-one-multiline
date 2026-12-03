# google-one-multiline

基于 **Google Play Billing 9.1.0** 多行订阅（Multi-line Subscription）与 Item 级替换 API 的三阶段辅助工具（跨平台支持 macOS / Linux / Windows）。

> **安全边界**：本工具**仅负责构造 Billing 9.1.0 参数并拉起 Google Play 收银台，绝不自动点击购买**。每一步均需人工核对价格、优惠与生效日期，手动确认订阅并输入 `y` 后，脚本通过读取设备 `library.db` 回查到匹配订单才继续。

## 三阶段流程（Plan A）

| 阶段 | 命令参数 | 订阅变更 | 说明 |
| :--- | :--- | :--- | :--- |
| 第 1 步 | `initial` | `基础存储 + g1.workspace_addon` | 自动查询账号可用的基础存储档位（默认候选 `g1.30gb` / `g1.100gb` / `g1.200gb` / `g1.2tb`，支持自定义 SKU），由用户交互选择后拉起组合收银台 |
| 第 2 步 | `add-ultra` | `保留基础存储 + g1.ai.pro` | 使用 Item 级替换 API：基础存储设为 `KEEP_EXISTING (6)`，`g1.workspace_addon` 替换为 `g1.ai.pro`（`WITHOUT_PRORATION (3)`） |
| 第 3 步 | `strip-base` | `仅保留 g1.ai.pro` | 仅在 `items` 中保留 `g1.ai.pro`（`KEEP_EXISTING (6)`），省略基础存储项以触发移除 |

## 核心特性

- **不写死基础存储档位**：第 1 步按月付价格列出当前账号可用的基础存储档位供交互选择，也支持通过 `--base-sku` 直接指定或输入任意自定义 SKU。
- **支持从已有订阅直接衔接**：即使本地没有状态文件，只要设备中已存在第 1 步（`基础存储 + g1.workspace_addon`）或第 2 步（`基础存储 + g1.ai.pro`）的活跃组合订阅，直接执行 `add-ultra` 或 `strip-base` 即可自动从设备恢复前置状态。
- **稳定订单回查**：直接拉取并解析 Play 商店的 `library.db`，避免 Frida Purchase 回调超时或类加载冲突。
- **多账号状态隔离**：通过 `--state`（或交互前端别名）将不同账号的 `purchaseToken`、`base_sku` 和历史记录保存在独立的 JSON 文件中。
- **自动环境管理**：自动定位 `adb`、检查 root、下载并启动与主机版本一致的 `frida-server`、推送 `modules/module_910.apk`，退出时自动清理 Frida 进程。

## 环境要求

- Python 3.9+（支持原生 `python` 或 `uv`）
- `adb`（Android platform-tools，可通过环境变量 `ADB_PATH` 指定）
- 已开启 **ROOT** 与 **ADB 调试** 的 Android 真机或模拟器（如 MuMu）
- 设备已安装 **Google Play 商店** 与 **Google One**，已登录目标 Google 账号并绑定付款方式

安装依赖：

```bash
pip install -r requirements.txt
# 或使用 uv
uv pip install -r requirements.txt
```

## 快速开始

### 1. 环境自检与修复

```bash
python plan_a_envcheck.py --fix --prefetch-frida-server
```

### 2. 只读查询可用 Offer 与当前订阅

```bash
python multiline_ultra.py --stage inspect
```

### 3. 执行完整三阶段

```bash
# 默认状态文件：multiline-ultra-report/plan-a-state.json
python multiline_ultra.py --stage auto

# 多账号建议使用独立状态文件
python multiline_ultra.py --stage auto --state multiline-ultra-report/acc1.json

# 跳过交互，直接指定基础存储 SKU
python multiline_ultra.py --stage auto --state multiline-ultra-report/acc1.json --base-sku g1.100gb
```

### 4. 分步执行 / 断点续跑

```bash
python multiline_ultra.py --stage initial    --state multiline-ultra-report/acc1.json
python multiline_ultra.py --stage add-ultra  --state multiline-ultra-report/acc1.json
python multiline_ultra.py --stage strip-base --state multiline-ultra-report/acc1.json
```

### 5. 中文交互前端

如果不希望手动拼接状态文件路径，可以使用中文前端：

```bash
python plan_a_launcher.py --stage menu
```

详细操作步骤、核对清单与故障排查请参阅 [使用说明.md](./使用说明.md)。

## 项目结构

```text
.
├── multiline_ultra.py        # 核心主程序（Frida 注入、Billing 9.1.0 参数构造、状态机、library.db 回查）
├── plan_a_device.py          # ADB / ROOT / frida-server / Google One 设备管理层
├── plan_a_envcheck.py        # 环境自检与自动修复脚本
├── plan_a_launcher.py        # 中文交互式命令行前端（多账号别名、清理、离线自检）
├── plan_a_menu.py            # 简洁版多账号交互菜单
├── modules/
│   └── module_910.apk        # 本地 Billing 9.1.0 模块
├── tests/
│   └── test_multiline_ultra.py # 离线单元测试
├── requirements.txt          # Python 依赖（frida>=16,<17）
├── README.md
└── 使用说明.md
```

## 离线验证

无需连接设备即可验证代码与模块完整性：

```bash
python plan_a_launcher.py --stage selftest
```

等价于：

```bash
python -m unittest discover -s tests -v
python -m py_compile multiline_ultra.py plan_a_device.py plan_a_menu.py plan_a_envcheck.py plan_a_launcher.py
python -m zipfile -t modules/module_910.apk
```
