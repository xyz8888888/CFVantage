# CFVantage v2.0.0

首个公开版本：一个本地运行的 Cloudflare 优选 IP 扫描与测速 Windows 桌面工具。

## 下载

- `CFVantage.exe` — 单文件绿色版（约 15 MB），双击运行，免安装 Python / Go，无需管理员权限
- `SHA256SUMS.txt` — 文件校验值

## 主要功能

- **官方优选**：IPv4 / IPv6 采样（内置 6534 条 /24 与 633 条 /48 网段，离线可用）、HTTPing / TCPing、数据中心汇总（按国家/城市中文化）、多次精细测试、单点与批量下载测速、多选数据中心累加结果
- **非标优选**：txt / CSV 导入（自动识别中英文表头、分隔符、URL 行与协议）、两阶段流程（延迟阈值筛选 → 按国家/地区汇总 → 按需测速 → 速度阈值筛选）、结果累加、停止任务
- **结果与导出**：筛选 / 排序、CSV 与 TXT 字段驱动导出、自定义导出位置、UTF-8 BOM / GBK 编码、防公式注入
- **易用性**：测速地址管理（预检 / 下拉选择 / 删除 / 自定义添加）、一键自检与诊断建议、4 套界面皮肤、`--browser` 浏览器兜底模式
- **隐私安全**：全部在本机运行，回环服务随机端口 + 一次性 Token，无遥测、无上传

## 运行要求

- Windows 10 1809+ / Windows 11 x64
- Microsoft Edge WebView2 运行时（Win11 自带；Win10 缺失时可安装微软官方运行时）
- 若窗口空白，运行 `CFVantage.exe --browser` 使用浏览器界面

## 从源码构建

```powershell
pip install -r requirements.txt
python -m unittest discover -s tests -v
python build.py
```

产物位于 `dist/CFVantage.exe`。

## 致谢

感谢以下开源项目及其作者：

- [XIU2/CloudflareSpeedTest](https://github.com/XIU2/CloudflareSpeedTest)（@XIU2）
- [xiaolin-007/CloudFlareScan](https://github.com/xiaolin-007/CloudFlareScan)（@xiaolin-007）
- [PoemMisty/CFData-WEB](https://github.com/PoemMisty/CFData-WEB)（@PoemMisty）

完整说明见仓库 [README](https://github.com/xyz8888888/CFVantage#readme)。
