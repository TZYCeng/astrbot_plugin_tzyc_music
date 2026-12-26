# v1.6.0 安全维护交接（2026-12-26）

> 发布交接：按用户后续授权直接发布 v1.6.0，下文“未发布”和禁止推送的说明仅指上一轮。发布前已复核默认离线回归（146 通过、0 失败、2 跳过）和 Ruff 检查；不运行真实测试，留给部署者在远端手动验收。

## 1. 当前总目标与验收标准
在已有未提交工作树上收紧登录数据边界，避免明文落盘或通过输出泄漏。当前离线验收已通过：默认回归、静态检查、受控差异复核和文档同步完成。真实环境另行验收，不代表已发布。

## 2. 已完成改动清单
### 接手前已有（保留，未重复实现）
- core/credentials.py 的 LoginStore、core/auth.py 的 LoginValue 和 Cookie、core/ncm_api.py 的请求边界及 core/ncm_server.py 的子进程环境与日志白名单等是接手时已有实现。
- main.py：cmd_diagnose、_save_login 移除身份明细回显；_run_login 返回固定失败提示；_captcha_flow 使用 LoginValue；_login_flow 通过 Image.fromBytes 在内存发送二维码，去掉文件路径、写入与活动路径管理。core/cache.py 的旧二维码清理保留。core/auth.py 的 AccountState 禁用自动字段表示。
- core/http.py：public_endpoint 与 HttpClient 初始化；core/ncm_api.py：NetEaseAPI 初始化、代理设置与 set_api_sources；core/ncm_server.py：EmbeddedNcmServer 初始化。限制配置地址内的认证信息；普通查询兼容性见下方本轮新增回归。
- .gitignore：补充旧二维码、登录临时文件和备份忽略规则。
- tests/test_login_lifecycle.py：短信成功及二维码等待期间缓存检查；tests/test_plugin.py：登录及诊断不回显身份。相关测试模块和核心模块已做 Ruff 导入排序及格式整理。
- scripts/check_offline.py 的 main 默认禁用真实 Release，通过子进程隔离输出，仅发布计数；.github/workflows/tests.yml 使用该入口并保留手动 Release 条件。

### 本轮新增或补强
- `core/http.py` 的 `public_endpoint` 收紧地址类型、端口、反斜杠、片段和控制字符校验；兼容默认地址及 Meting 的九类公开查询参数。`main.py` 的 `NcmPlayerPlugin.__init__`、`_external_base` 在创建缓存和读取登录数据之前校验配置。
- `core/credentials.py` 的 `LoginStore.__init__`、`load` 检查 Fernet 密钥文件格式并限制解密后数据大小；无有效密钥仅在内存保留登录。旧明文或不可解密的存档不自动导入。
- `main.py` 的 `_login_flow` 在内存图片组件缺失或返回空时终止，不轮询、不回退到磁盘；更新 `_save_login` 注释。`core/ncm_server.py` 的 `EmbeddedNcmServer._spawn` 断开子进程标准输入。
- `scripts/check_offline.py` 的 `offline_only`、`run`、`main` 收紧默认离线子进程环境、临时目录和外部连接/进程限制，保持纯计数和显式手动发布分支。Windows 仅在启用用户站点时传递 Python 包根目录，避免用户级依赖丢失。
- `tests/test_login_lifecycle.py` 的 `OfflineBoundaryTests` 覆盖默认地址和业务查询、无效配置提前失败、旧存档及密钥与读写异常、二维码内存组件；`tests/test_server_monitor.py` 增加标准输入断开断言。`tests/test_check_offline.py` 的 `OfflineRunnerTests` 新增四项入口隔离、计数与失败行为回归。
- `README.md`、`CHANGELOG.md`、`docs/CONFIGURATION.md`、`_conf_schema.json` 同步升级、旧数据手工清理、独立文件路径、权限与失败行为，以及不输出原值的部署说明。保留展示名、兼容 ID 和原数据目录。

## 3. 已运行验证与真实结果
- `python -B scripts/check_offline.py`（无参数、默认离线）独立统计：146 通过、0 失败、2 跳过；上一轮为 138/0/2。本轮只接收三项计数，未逐项确认跳过原因。新增八项单独验证亦通过，不重复计入总数。
- `python -B -m ruff check --no-cache .`、`python -B -m ruff format --check --no-cache .`、`git diff --check HEAD` 均退出 0。未暂存、未提交、未回退。
- 专项代理受控复核 21 个已跟踪变更及 17 个未跟踪文件，扫描 49 份项目文本（含 32 个 Python 文件）；8 个图片资产不作文本扫描。未发现新增凭据字面值或默认输出直接泄漏。父代理仅独立复验非敏感契约和统计，未查看混合文件原始差异。

## 4. 未完成事项与下一步第一条指令
1. 当前离线范围无需重复实现。真实 AstrBot 未安装；如获准做集成验收，先在隔离实例中确认真实 `Image.fromBytes` 的返回及发送契约、失败时不产生二维码文件。本次仅验证替身。
2. 真实服务、真实 Release 和 CI 矩阵未运行。本地不要开启真实发布；联网和发布均需用户另行授权。历史配置、备份与会话的实际清理由部署者按 `docs/CONFIGURATION.md` 的“升级与部署”执行，本次未操作。

## 5. 关键约束与已排雷结论
- 严格遵循 `AGENTS.md` 的零接触分工。疑似敏感内容、测试夹具和混合文件仍由指定专项代理在本地受控处理；父代理只接收白名单信息。不得读取个人配置、宿主凭据或历史，不操作用户密钥，不联网、不推送、不回退已有工作。
- Windows 受限环境曾无法在新建的私有临时目录写入计数，入口会返回 0/1/0；权限问题不等于业务回归。已在获准的正常进程复跑成功。两处本轮遗留空目录已核实后清理，86 个既有临时目录未手工处理。未改系统权限。
- 禁止通过普通测试日志排查原值。默认离线入口的 Python 审计钩子用于约束项目测试，不替代操作系统沙箱。
