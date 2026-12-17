# 麒麟与 Windows 启动、升级和故障判断

版本以根目录的 [VERSION](../VERSION) 为准，浏览器完成初始化后显示同一版本。以下启动命令在应用根目录执行。

## 首装与升级

1. 首装请使用不含现场数据的纯程序副本。已有安装先按[离线备份与恢复](backup-restore.md)停写并检查备份，**不要把数据库和资料分开升级**。旧版启动脚本没有新版互斥锁；升级前还须确认旧服务、命令行和 MCP 进程确已停止。
2. 用目标机的解释器执行 `python3 -c "import sys, sqlite3; print(sys.version, sqlite3.sqlite_version)"`。需要 Python 3.8+ 及该解释器链接的 SQLite 3.24.0+；检查系统的 sqlite3 命令版本不能代替这一步。Windows 可用 `py -3` 代替 `python3`。若解释器缺 sqlite3 模块，请换用带该模块的发行包。
3. 在全新的演练目录放置程序文件（所有根目录 Python 模块、VERSION、启动脚本和 static），配对还原数据库、配置和工作区。不要把旧 parser.py 当作新版本的 gw_parser.py，或复用旧版启动脚本。
4. 首次升级建议先在本机用独立端口前台试启：`GW_LOCAL_ONLY=1 GW_PORT=18090 bash start.sh`。打开 `http://127.0.0.1:18090`，核对已有资料、标签、日程和检索，再做一次停止/重启，并完成[验收清单](audit-fix-checklist.zh-CN.md)。升级失败时保留现场，回到配套的升级前程序与完整备份；不要把旧程序直接连到新库。
5. 正式运行前确认访问设置、授权范围和工作区挂载有效。默认以本机及局域网模式启动；只在单机使用时每次启动指定 `GW_LOCAL_ONLY=1`。设置口令和访问范围后再对同事开放，不向公网暴露工作台。

## 启动与停止

| 操作 | 麒麟 / Linux | Windows |
|---|---|---|
| 前台 | `bash start.sh` | 双击 `start.bat`，成功后打开浏览器，保留控制台 |
| 后台 | `bash start.sh --bg` | 以原生控制台运行，不依赖 PowerShell 轮询端口 |
| 状态 | `bash start.sh --status` | `py -3 gw_runtime.py --status` |
| 停止 | `bash start.sh --stop` 或前台 Ctrl+C | 控制台 Ctrl+C 或 `py -3 gw_runtime.py --stop` |
| 桌面 | `bash start.sh --desktop` 创建或刷新快捷方式；双击后优先打开本机原生壳，不可用时回退浏览器 | 可为 start.bat 创建系统快捷方式 |

端口顺序：直接运行 server.py 的位置参数、环境变量 GW_PORT、环境变量 PORT、配置中的 port、默认 8090。仅运行一套应用实例；同目录再次后台启动会核对实例和端口，不能在后台切换端口。命令行要访问非默认端口时也需指定相同环境变量。Windows CMD 设定示例：`set GW_PORT=18090`、`set GW_LOCAL_ONLY=1`，随后在同一个窗口执行 `start.bat`。

- 服务就绪须通过本机 HTTP 状态核验，端口被其他程序占用不会被当成成功。后台日志在 `data/server.log`，下次后台启动时若超过 10 MiB 会保留一份旧日志。
- 已有旧版麒麟快捷方式需重新运行 `bash start.sh --desktop` 才会采用 4.3.0 的原生入口。也可直接运行 `bash start.sh --app`；浏览器入口仍为 `bash start.sh --open`。
- 后台启动等候超过 45 秒、打开浏览器等候超过 180 秒并不意味着初始化已失败。状态码 0 表示本实例已就绪，1 表示未运行，2 表示初始化中、停止中或响应异常。先检查状态和日志，不要连续重启。
- 停止会等已接收的请求和后台同步收尾。等待超过 35 秒不会强制杀进程；确认服务已退出后才开始备份。锁文件可以常驻，文件存在不等于服务仍在运行；不要靠手工删除锁文件或按 PID 强杀来处理。
- 出现工作区异常时，请先确认挂载恢复并重新定位原资料目录。数据库与目录中的隐藏标记必须匹配，切勿为了消除提示自行删改标记。

## 断网环境的可用能力

- 常用纯文本和标准 OOXML 文档可用内置提取器；FTS5 不可用时仍可使用兼容检索，但大库响应可能变慢。
- 文本型 PDF 需要本机可用的 pypdf、pdfplumber 或 pdftotext 之一；扫描页不等于可提取文本。旧二进制 Office/WPS 文档优先使用 LibreOffice 的 soffice 或 libreoffice 转换。
- 图片中文 OCR 需要 tesseract 及 chi_sim 语言包；可通过 `tesseract --list-langs` 核实。桌面直开依赖已登录的图形会话和默认应用；局域网客户端请使用预览或下载。在线模型不是本地启动前提。
- 断网交付前在同一架构、同一发行版和浏览器下，用脱敏样本验证 PDF、旧格式文档、OCR、中文长文件名、复制和桌面直开。未配解析工具时不能将“正文没搜到”等同于“文件不存在”。

回归命令：`python3 -m unittest discover -s tests -p test_release.py -v`；可选 Node 标准库测试 `node tests/clipboard.cjs`。在麒麟上安装 desktop-file-utils 后，测试会校验临时生成的桌面入口，不修改真实桌面。
