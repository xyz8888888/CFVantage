# CFVantage

**Cloudflare 优选 IP 扫描与测速工作台** —— 一个双击即用的 Windows 桌面工具：自动采样 Cloudflare 边缘 IP，按数据中心/国家筛选，测量延迟、丢包与下载速度，并导出可直接使用的优选结果。

<p align="center">
  <img src="assets/icon.png" width="128" alt="CFVantage icon" />
</p>

<p align="center">
  <a href="https://github.com/xyz8888888/CFVantage/releases/latest"><img src="https://img.shields.io/github/v/release/xyz8888888/CFVantage?color=2563eb&label=release" alt="Release" /></a>
  <a href="https://github.com/xyz8888888/CFVantage/actions/workflows/build-release.yml"><img src="https://img.shields.io/github/actions/workflow/status/xyz8888888/CFVantage/build-release.yml?label=build" alt="Build" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16a34a.svg" alt="License" /></a>
  <img src="https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0ea5e9.svg" alt="Platform" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg" alt="Python" />
</p>

> 本项目在功能设计上参考了社区优秀的开源作品（见下方 [致谢](#-致谢)），但代码与界面均为独立重写实现，未复制任何参考项目的源码。

![主界面截图](docs/screenshot-main.png)

---

## ✨ 功能特性

### 官方优选（Cloudflare IP 段）

- **IPv4 / IPv6 随机采样**：内置离线数据兜底（IPv4 6534 条 /24 网段、IPv6 633 条可路由 /48 网段、351 个数据中心中文地区码）；勾选「联网更新 IP 段」后优先在线更新，失败自动回退本地缓存/内置数据，断网也能扫描。
- **真实网页响应（HTTP）/ 快速扫描（TCP）**：默认 HTTPing（首字节时间 TTFB），也可切换 TCPing（握手延迟）；HTTP 系端口（80 / 8080 / 8880 / 2052 / 2082 / 2086 / 2095）自动走明文 HTTP，HTTPS 系端口（443 / 2053 / 2083 / 2087 / 2096 / 8443）走 TLS。
- **严格延迟阈值**：默认 500 ms（0 = 不限），按界面显示的延迟值直接比较，不做隐式放大。
- **数据中心汇总**：按 `colo` 汇总并显示中文国家/城市；支持勾选多个数据中心（或全选）后一次性「选择测试」，多次选择结果**累加不覆盖**。
- **精细测试**：默认「3 次 HTTP」（可切「10 次 TCP」），统计丢包率与平均延迟。
- **单点 / 批量下载测速**：EWMA 平滑计算下载吞吐；可对当前结果全量测速，也可在「详细结果」里任意勾选不同数据中心的 IP 混合测速；全程可点「停止任务」，已得结果保留。

### 非标优选（自行导入目标）

- **导入即用**：支持拖拽 / 选择文件 / 粘贴 txt、csv；导入后立即显示「识别 / 忽略 / 重复」条数与自动识别出的格式。
- **CSV 自适应转换**：自动识别逗号 / Tab / 分号 / 竖线分隔、中英文表头与任意列顺序；单元格支持 `https://IP:端口`、`http://域名:端口/path`、`IP:端口`、`[IPv6]:端口`、纯 IP、纯域名；行内显式协议优先于全局「启用 TLS」。
- **两阶段流程**：先对**全部**导入目标做延迟探测并按阈值剔除 → 再按「国家/地区」汇总（同一国家的多个数据中心合并为一行）→ 手动勾选国家/地区或数据中心测速 → 按「速度合格阈值」与「最终结果上限」过滤。
- **结果累加**：对多个国家/地区分别测速时，之前合格的结果会保留，不会覆盖。
- 默认参数：并发 100、延迟阈值 500 ms、速度合格阈值 1 MB/s、最终结果上限 1000。

### 结果、导出与管理

- **筛选与排序**：按延迟 / 丢包 / 下载速度 / 数据中心 / 国家地区 / IP 类型筛选与排序，支持点击复制与一键复制 Top 10。
- **导出 CSV / TXT**：字段勾选同时作用于两种格式，CSV 输出对应列，TXT 按字段拼接（示例：`104.18.37.153:443#新加坡01-20.47MB/s`）；编码可选 UTF-8 BOM / GBK / UTF-8。
- **自定义导出位置**：可填写路径或调用系统保存对话框；留空时写入程序所在目录，文件名形如 `cfvantage_results_20261229_203000.csv`；CSV 已做公式注入防护。
- **测速地址管理**：下拉选择、删除、自定义添加（先真实请求验证可用性，通过才加入）、一键重新预检。
- **一键自检**：检测 IPv6 连通性、Windows 系统代理与本地代理端口（Clash / Karing / v2rayN 等）、直连 Cloudflare IPv4/IPv6 测试、内置数据规模、测速源可用性与最近失败原因分布。
- **界面皮肤**：深空黑 / 翡翠绿 / 暖阳橙 / 星云紫 4 套配色，自动保存。
- **本地运行**：`127.0.0.1` 随机端口 + 一次性 Token，无任何上传、遥测或云端依赖。

---

## 📦 下载与运行

1. 前往 [Releases](https://github.com/xyz8888888/CFVantage/releases/latest) 下载 `CFVantage.exe`（单文件，约 15 MB）与 `SHA256SUMS.txt`。
2. 双击 `CFVantage.exe` 即可弹出独立程序窗口，**无需安装 Python / Go，无需管理员权限**。
3. 程序目录只读；配置、缓存与日志写入 `%LOCALAPPDATA%\CFVantage\`。

> **环境说明**
> - 系统要求：Windows 10 1809+ / Windows 11，x64。界面基于系统自带的 Microsoft Edge WebView2 运行时（Win11 自带；Win10 如缺失可安装微软官方 Evergreen 运行时）。
> - 在少数远程桌面 / 特殊显示环境下若窗口空白，可运行 `CFVantage.exe --browser`，程序会用默认浏览器打开界面并保持本地服务运行，点击弹窗「确定」退出。
> - 本程序未做代码签名，首次运行若 SmartScreen 提示"未知发布者"，请用 `SHA256SUMS.txt` 校验文件哈希后选择「仍要运行」。
> - 重新编译或复制 EXE 后若资源管理器仍显示旧图标，属于 Windows 按路径缓存图标，刷新资源管理器或复制到新目录即可。

---

## 🚀 三步上手

1. **官方优选**：保持默认（IPv4、端口 443、真实网页响应 HTTP、并发 100、延迟阈值 500 ms），点「开始扫描与测试」。
2. 扫描结束后在「数据中心汇总」勾选一个或多个地区，点「测速所选数据中心」，或点行内「选择测试」进入精细测试。
3. 在「详细结果」勾选 IP 点「批量测速」或「测速已勾选」，然后「导出结果」。

> 更完整的流程说明、非标两阶段逻辑、CSV 导入规则、导出与常见问题，见 **[docs/使用说明.md](docs/使用说明.md)**。

### 导出示例

选择 TXT，勾选「排名、IP 地址、端口、国家/地区、下载速度」时，每条结果为：

```
104.18.37.153:443#新加坡01-20.47MB/s
```

CSV 则输出为对应的列，UTF-8 BOM 编码可直接用 Excel 打开。

---

## 🛠 从源码构建（二次编译）

环境：Windows 10/11 x64，Python 3.11+（开发环境为 3.13），可访问 PyPI。

```powershell
git clone https://github.com/xyz8888888/CFVantage.git
cd CFVantage

python -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install -U pip
python -m pip install -r requirements.txt

# 运行测试（41 项单元 / RPC 集成测试）
python -m unittest discover -s tests -v

# 打包单文件 EXE → dist\CFVantage.exe
python build.py
```

- 打包脚本 `build.py` 已内置界面、图标、内置数据与 WebView2 互操作 DLL；无需安装 Go / Node。
- 图标可通过 `python scripts/make_icon.py` 重新生成（需要 Pillow，输出 `assets/icon.ico`、`assets/icon.png`、`ui/icon.png`）。
- 每次推送 `main` 分支或手动触发 `Build & Release` 工作流时，GitHub Actions 会自动运行测试、打包 EXE，并创建 / 更新对应版本的 Release 与 `SHA256SUMS.txt`。

### 项目结构

```
CFVantage/
├─ main.py                 # 入口：WebView2 窗口、--browser 兜底、旧配置迁移
├─ build.py                # PyInstaller 一键打包脚本
├─ core/                   # 本地引擎
│  ├─ orchestrator.py      # 单活动任务状态机（官方 / 非标 / 测速 / 复验）
│  ├─ probe.py             # TCPing / HTTPing / TLS 解析与端口协议判定
│  ├─ speed.py             # 下载测速（EWMA）与测速源可用性预检
│  ├─ ip_source.py         # CIDR 分层采样、清单 / CSV 自适应解析
│  ├─ results.py           # 结果集、筛选排序、CSV / TXT 导出
│  ├─ geo.py               # 数据中心 → 国家 / 城市中文映射与汇总
│  ├─ diagnostics.py       # 环境检测、直连测试与诊断建议
│  ├─ config.py / storage.py / bridge.py / models.py / integrations.py
├─ ui/                     # 内嵌界面（原生 HTML / CSS / JS，无前端构建链）
├─ data/                   # 内置离线数据（IPv4 / IPv6 网段、地区码）
├─ tests/test_core.py      # 单元测试与 RPC 集成测试
├─ scripts/make_icon.py    # 图标生成脚本
├─ assets/                 # 图标资源
├─ docs/                   # 使用说明、截图、发布说明
└─ .github/workflows/      # 自动测试、打包与发布
```

### 技术栈

- **引擎**：Python `asyncio` + `aiohttp`，原始 TCP / TLS 套接字探测与 HTTP 下载测速。
- **界面**：内嵌原生 HTML / CSS / JS，通过 `127.0.0.1` 回环 WebSocket RPC 与引擎通信（随机端口 + 一次性 Token）。
- **窗口**：`pywebview` + Microsoft Edge WebView2。
- **打包**：PyInstaller `--onefile`，产物约 15 MB。

---

## 🔐 数据、隐私与安全

- 所有扫描、测速、解析均在本机完成；除「联网更新 IP 段」和「下载测速」外无任何外发请求，不收集任何使用数据。
- 程序不会修改系统代理、不写注册表启动项、不需要管理员权限。
- 「一键自检」读取 Windows 系统代理设置与检测常见本地代理端口，仅用于提示，不改变程序的直连行为。
- 扫描与测速始终直连目标；如使用 Clash TUN / 虚拟网卡模式，系统层会接管全部流量，测速结果将反映代理节点线路。

---

## ❓ 常见问题

| 现象 | 处理建议 |
|---|---|
| 扫描命中 0 个 IP | 点「一键自检」查看直连测试与失败原因；适当提高延迟阈值、切换端口（443 / 80 / 8443）或降低并发 |
| IPv6 扫描 0 命中 | 本机 / 路由器需具备原生 IPv6 出站；程序会从实际路由的 /48 子网采样，若仍为 0 请改用 IPv4 |
| HTTP 端口（8080 / 2082 / 2086 等）测速为 0 | 程序已自动对 HTTP 端口使用明文 HTTP 下载，可切换测速地址重试 |
| 测速显示 0 MB/s | 在「设置 → 测速地址管理」重新预检，或切换 / 添加其他可用测速地址 |
| 自检提示「检测到本机代理设置」 | 正常提示：程序扫描始终直连，不经过 Windows 系统代理；想在测速中走代理节点可开启 TUN 模式 |
| CSV 导入识别条数偏少 | 确认文件为 UTF-8 / GBK；已支持常见表头与 URL 格式，可将前几行内容提交 Issue 补充规则 |
| 窗口空白 | 使用 `CFVantage.exe --browser` 通过默认浏览器打开界面 |

---

## 🙏 致谢

CFVantage 的功能设计与使用体验深受以下三个优秀开源项目的启发，在此向三位作者及所有贡献者致以诚挚感谢：

- **[XIU2/CloudflareSpeedTest](https://github.com/XIU2/CloudflareSpeedTest)** — 感谢 [@XIU2](https://github.com/XIU2)。多次 TCP 握手统计延迟与丢包、下载测速 EWMA 平滑、测速源与参数设计等思路为本项目的测速内核提供了重要参考。
- **[xiaolin-007/CloudFlareScan](https://github.com/xiaolin-007/CloudFlareScan)** — 感谢 [@xiaolin-007](https://github.com/xiaolin-007)。内置 Cloudflare CIDR 采样、紧凑的本地桌面工具形态，以及"扫描 → 复验 → 测速"的完整体验给了本项目很多启发。
- **[PoemMisty/CFData-WEB](https://github.com/PoemMisty/CFData-WEB)** — 感谢 [@PoemMisty](https://github.com/PoemMisty)。官方 / 非标优选流程、按数据中心汇总与筛选、字段驱动导出等产品能力，是本项目界面与功能设计的重要参照。

本项目为独立重写实现（Python + WebView2），在架构、状态管理、结果一致性、非标流程、IPv6 采样与异常处理上做了重新设计；未直接复制上述项目的源码。

同时感谢 [aiohttp](https://github.com/aio-libs/aiohttp)、[pywebview](https://github.com/r0x0r/pywebview)、[PyInstaller](https://github.com/pyinstaller/pyinstaller) 等开源项目。

---

## ⚠️ 免责声明

本项目仅供网络学习、研究与个人测试使用，仅对 Cloudflare 官方 IP 段及用户自行导入的目标做连通性与速率测试。请勿用于任何未经授权的网络探测或违法用途；使用者应遵守所在地区的法律法规，作者不对使用后果承担责任。

## 📄 License

[MIT](LICENSE) © 2026 xyz8888888
