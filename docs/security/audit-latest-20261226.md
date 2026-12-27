# 最新日常源码安全审核（阶段报告）

基线：日常源码 `pyqt6-local`，HEAD `3a7f43b`，含审查时在工作区中的未提交改动。旧的 `codex/pyside6-licensing` 仅作比较，不作为测试或发布基线。当前报告不是发布放行结论。

## 范围与依赖清单

Windows 桌面程序使用 Python 3.14、PySide6、pip、PyInstaller；包含 FFmpeg/mpv、Rust DNxHR 辅助程序，仓库使用 GitHub Actions。新版已移除 Flow 批量调度和旧扩展，保留独立的参数守卫。另有未跟踪的 Manifest V3「SOL 浏览器工具箱」，已初筛，但尚未纳入发布候选。

运行时 29 项直接钉定版本见 [requirements.txt](../../requirements.txt)；构建直接依赖见 [requirements-build.txt](../../packaging/requirements-build.txt)（3 项，setuptools 与运行时重复）；135 项 Windows/Python 3.14 钉定值见 [版本约束](../../packaging/constraints-win-py314.txt)。这些是源码约束，不是带轮子哈希的锁文件，也不证明日常环境已安装全部项目。Rust（包括间接依赖）的实际锁定条目见 [Cargo.lock](../../app_plugins/builtin/batch_text_video/native/Cargo.lock)。历史 Python 3.10 约束不作为本次构建输入。

关键间接版本：aiohttp 3.14.4、urllib3 2.8.0、requests 2.34.2、httplib2 0.32.0、OAuthLib 4.0.1、PyASN1 0.6.5、protobuf 7.36.2、Hugging Face Hub 1.33.0、tokenizers 0.22.2、CTranslate2 4.8.2、PySide6 Addons/Essentials 与 Shiboken6 均为 6.11.2；filelock 从 4.2.1 改为 4.3.0。py7zr 1.1.4 为本轮相对旧分支新增的直接依赖。

OSV 逐条查询了 145 个版本组合（含构建 pip、Rust锁定项、yt-dlp 的两个等价版本拼写）。最新版环境的 pip-audit 交叉核对得到同样 4 个命中包、33 条公告（filelock 30 条）；PyPI 未收录本机两个带 `+cpu` 后缀的 PyTorch wheel，不能把跳过算作通过。GitHub 公告用于核对修复范围。OSV 不会自动覆盖未归类的新公告、原生组件或 Chrome 权限，因此还做了人工核对。

## 风险与处置

| 编号 | 类别/严重级别 | 位置与条件 | 状态和方案 |
| --- | --- | --- | --- |
| D-01 | 依赖 / Medium、Low | [版本约束](../../packaging/constraints-win-py314.txt#L30)，filelock 4.2.1；多项涉及共享锁目录、软锁和并发行为。 | **已修复源码约束**：4.3.0，隔离环境验证 `pip check` 和实际锁生命周期；未替换用户正在用的环境。见 [上游公告列表](https://github.com/tox-dev/filelock/security/advisories)。 |
| D-02 | 依赖 / High | [日历解析](../../app_plugins/builtin/waste_reminder/parser.py#L121)、[公告读取](../../app_plugins/builtin/waste_reminder/update.py#L247) 使用 pypdf；旧版 6.21.4 解析异常 PDF 时可能耗尽内存。 | **已升级源码约束和日常项目环境至 7.2.0**。升级前隔离验证和升级后日常环境复测均通过日历与天气 104 项测试；其中运行时解析出的 365 天与校对数据完全一致。两个内置样本的提取结果一个完全相同，另一个只多一个空白字符。OSV 查询未见 7.2.0 命中；不是对未来漏洞的保证。见 [CVE-2026-150312](https://github.com/advisories/GHSA-vxwm-8m4v-3m2w)。 |
| D-03 | 依赖 / High，应用入口未发现 | Transformers 5.11.0；公告影响对外提供的 `transformers serve` 模型服务；目前只发现桌面端模型类导入和另外的本地 llama-server，未发现启动该 Transformers 服务。实际构建的内嵌模块中仍有 `transformers.cli.serving`，这不表示服务在运行。 | **待决定**：5.25.0 本来是同主版本，但隔离验证确认它要求 Hugging Face Hub 2.4+、tokenizers 0.23.1+ 和新增 kernels；未改模型栈。可先在后续构建中验证排除未使用的服务模块，再决定何时升级整套模型依赖。见 [CVE-2026-145808](https://github.com/advisories/GHSA-p9cj-vqc4-6qf6)。 |
| D-04 | 依赖 / Medium，应用入口未发现 | Pillow 13.0.0；影响特定 ImageMath 整数运算，项目没有找到对 ImageMath 的调用。 | **待决定**：上游未列修复版；保持图像功能，继续监控。见 [CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)。 |
| D-05 | 依赖 / Medium（未审定公告） | [7z 解压](../../model/InventorySevenZip.py#L73) 使用自身的有界写入器，不交给库管理输出路径；下游流程拒绝链接条目。新公告涉及多工作线程并发解压符号链接的条件，未确认适用于本实现。 | **建议关注**：保留写入器和链接限制，不以 OSV 未命中代替这项判断。见 [CVE-2026-152865，GitHub 未审定](https://github.com/advisories/GHSA-mjwp-h3r7-gr32)。 |
| D-06 | 依赖 / 待确认 | PyTorch 原生 CPU wheel、FFmpeg/mpv、Qt Multimedia 自带编解码器需要逐项二进制验证；源码未找到 AOTI/PT2 加载调用。 | **待确认**：不能从 pip-audit 的跳过推导原生组件安全。见 [PyTorch 上游跟踪](https://github.com/pytorch/pytorch/issues/199027)、[FFmpeg 安全公告](https://ffmpeg.org/security.html)。 |
| C-01 | 代码 / Medium | [构建规格](../../packaging/AssistantTool.spec#L43) 之前递归收入提醒静态数据和 Rust 原生目录；有权写入这些目录的人，或误放的本地文件，可能改变分发内容。 | **已修复**：固定发布资源列表，拒绝重定向文件，不收入未使用的第三方网页快照。 |
| C-02 | 代码 / Medium | [发布 ZIP 校验](../../packaging/check_release_artifact.py#L109) 之前不能识别大小写重名、内层冒号、尾点/空格、软链接和文件目录冲突。条件是合成异常 ZIP 进入发布步骤。 | **已修复**：拒绝歧义成员；目录不能代替必需文件，补回归用例。 |
| C-03 | 代码 / 待确认 | 未跟踪的 SOL 浏览器工具箱有 `webRequest`，允许经用户授权扩展至任意 HTTP/HTTPS 站点；含请求观测和网络诊断数据。 | **不纳入此次发布候选**：17 个 JS 文件语法全部通过；已看到部分入口验证扩展来源、顶层框架及页面归属，网络诊断屏蔽了查询参数值。最小权限、实际会话留存和 Chrome 运行行为未验收。没有安装或运行该扩展，也没有从磁盘删除。该扩展不是已移除的 Flow Bridge。 |
| S-01 | 凭据 / Low | 当前跟踪源码、新增功能文本及当前 HEAD 可达的 6,497 个历史文本对象（每个对象最多 2MiB）做了特征扫描；高置信度命中仅为两个第三方网页快照中的 Maps 网页公开调用标识。未验证外部标识的限制策略。 | **已从打包移除快照**；未删来源材料，也不轮换第三方凭据。`.env.example` 只有空值，`.env`、`.env.local` 被忽略。实际泄露过的用户凭据必须到对应服务撤销，不能只删本地文件。 |

维护观察：[stable-ts 上游已归档](https://github.com/jianfch/stable-ts)；[pydub](https://pypi.org/project/pydub/) 和 [langdetect](https://pypi.org/project/langdetect/) 长期未出新版。它们不是已确认仿冒包，也不能因无公告视为安全；字幕引擎替换需单独验证切段与词级时间。

## 代码审查范围与未完成项

本轮核对了发布流水线固定 Action 版本与触发条件（未见 `pull_request_target`）；检查了部分普通运行路径的 OAuth 回调、凭据脱敏、任务表 ODS/ODT 输入大小、7z/ZIP 写入边界、模型下载入口，以及新版未提交模块的范围。历史特征扫描不覆盖全部引用、二进制内容或所有凭据格式。未完成全部文件逐行、所有二进制文件内容和 SOL 扩展完整审查，不能据此声明“无致命漏洞”。旧隔离分支的结果不能替代这些核验。

## 合并与验证门禁

- 本地 `main` 与日常源码没有共同祖先，不覆盖其历史。已直接核对个人 GitHub 的 `main` 为 `42eb6d3`，它与日常分支有共同祖先。普通合并预演出现 46 个冲突文件。开发者随后明确以最新分支代码为准，因此留存原预演，仅用最新开发快照 `17c3472` 的代码树制作候选 `dcc125e`。候选保留个人 `main` 和最新快照两条历史；候选与最新快照的代码树逐项相同，包含音频时间线、星云、达芬奇循环和 Flow 参数守卫，未恢复 Flow 批量功能。
- PySide6 来源改造已由 `c8e773a` 进入日常代码；旧队列分支的“仅勾选已完成/未完成、勾选或清空筛选结果”已能在最新版代码中找到，不重复移植旧提交。已移除的 Flow 批量功能不从旧分支恢复。
- 发布包/隐私/Google 帐号/安全边界/星云/达芬奇共 63 项定向测试通过。日常虚拟环境首轮缺少 py7zr；隔离补齐同一版本约束后，库存归档 8 项也通过，总计 71 项。升级 PDF 和修复翻版空表之前的全量回归已结束：552 个模块中 63 个未通过，其中 2 个超时（智能剪辑和并发压力测试）。未通过项包含文案视频循环和混合叠化的逐帧一致性检查，尚未确定是渲染回归还是测试基准问题。这轮基线失败仍阻断正式发布，后续两个专项修复并不等同于全量重新通过。
- 此次随后修复的 GPT 图片翻版空表问题已在旧 UI 复现：草稿恢复自动补空行、删空自动添一行、历史无记录仍显示表格框架。新版空状态、行变化通知、草稿恢复、参考图与即时／Batch 共 233 项插件测试通过；未提交任何付费任务。
- **升级前的本地 PyInstaller 测试构建完成**：核对到 12,931 个构建文件；星云、文案视频音频时间线、7z 与 Flow 参数守卫确实内嵌，已移除的 Flow 批量模块不存在。只核验了真实目录的清单和内嵌模块，没有生成或上传正式 ZIP。该测试 EXE 尚未包含 pypdf 7.2.0，SHA-256 为 `E06E1623630B4B7FEC6ACDB4A90CCB580688C46E0EC6E3890970E5454E235BEA`。
- **公开发行门禁未通过**：本机构建携带 Qt Graphs、Qt Quick 3D、Qt Quick Timeline 等待排除或单独授权的 DLL，且项目仍未关闭 Qt/PySide6/Qt Multimedia、独立 FFmpeg 及 OpenCV 内置 FFmpeg 的对应源码与再分发材料问题。参阅 [Qt 授权说明](https://doc.qt.io/qt-6/licensing.html) 和 [FFmpeg 分发清单](https://ffmpeg.org/legal.html)。本报告随源码提交也不代表门禁关闭；没有据此打正式标签或发布 EXE。

## 12 月 26 日晚间接续修复（Dot）

截至当地 22:20，直接修改日常工作目录中的代码，原有未提交工作保留，各次修改另存备份。以下是本轮复现与隔离验证结果，不是正式发行通过结论。

- 真实功能修复：循环叠化缓存键未区分编码器、滤镜线程数改变画面；已固定有界滤镜线程数、区分缓存。字幕极小字号的 Qt 字形可能为空；同字体较大字号矢量缩放回原字号。循环 AI 抠像补洞时没有传原始 RGB，已恢复原始颜色路径。节点资源池快照因未指定主抠像开关而丢失已保存抠像，已将记录冻结与消费开关分离。智能剪辑多轨导出仍使用 FFmpeg 9 已移除的 `-filter_complex_script`，改用通用版本兼容门。表格规则试跑 QThread 结束后通过 native join 及身份门再清理。素材整理的自动修复回调改为窗口所有且可停止的定时器，避免窗口/索引生命周期结束后仍访问数据库。
- 文件安全：将静态扫描发现的直接文件 I/O 纳入原有宿主存储层，传递 ManagedFile 时保留既有授权；成品发布在同名文件竞争出现时不覆盖，保留接收记录。测试隔离仅允许 Packet 测试进程自己创建并处于监听状态的回环 HTTP 服务，其余连接仍拒绝。未访问真实云实例、浏览器个人资料或调用真实付费请求。
- 测试适配：更新已经迁移到长驻 Resolve 模拟会话、异步任务加载、默认达芬奇导出目的地、抠像主开关、字体初始化和临时缓存生命周期的旧替身/断言。未移除原有画面、时长、重复提交、权限拒绝和异步响应核验；新增小字形、补洞色彩、编码器缓存区分、同名竞争、受控文件句柄验证。
- 以下原先失败的 26 个模块已分别隔离复测通过（合计 466 项测试），未对全部 552 模块重跑：
  - `test_batch_cycle_throughput` 2，`test_task_result_builtin_profiles` 4，`test_smart_resolve_transfer` 79，`test_task_path_loading` 13，`test_task_loading_performance` 32。
  - `test_batch_subtitle_cloud` 5，`test_visual_loop_dissolve` 14，`test_smart_advanced_editor` 14，`test_matting_studio` 34，`test_matting_memory` 16。
  - `test_packet_video` 36，`test_speech_workflow_node` 12，`test_qt_thread_lifecycle` 15，`test_table_rule_samples` 6，`test_smart_srt_only` 12，`test_smart_video_only` 9，`test_smart_video_segments` 14，`test_smart_seam_cover` 19，`test_plugin_storage_boundary` 6。
  - `test_material_organizer` 10，`test_video_sorter_watch` 6，`test_protected_integration` 9，`test_batch_image_background` 13，`test_batch_node_effects` 44，`test_batch_preview_parity` 18，`test_color_palettes` 24。
- 项目自带 FFmpeg 9.0.2 已用于实测多轨混合、字幕及透明循环；其他定向回归也通过，仍不替代完整套件。最初 552 模块的 63 项失败是修改前基线，不能直接用专项测试结果相减推定新的全量失败数。
- 发行门禁仍未关闭。未发布 EXE、未打正式标签、未宣称无漏洞。Qt 模块/FFmpeg 再分发材料需按最终包实际二进制和对应版本独立核对；亦需完成其余失败模块、两项超时的调查与全部回归。

### 22:36 CET：原失败模块专项复测结束

- 原 63 个失败模块已逐个使用隔离 worker 复测成功，累计 1073 项测试，最后各模块报告零错误、零失败、零 Qt 回调错误。两项此前 600 秒超时的模块分别通过 83、17 项测试。不是一次整套测试结果；不能据此宣称可发行。
- 新增实质修复：逐行字幕颜色、光晕和字号倍率此前有渲染字段但无明确编辑控件；现支持空值关闭、逗号分隔值和原字段校验，非空样式自动使用对应渲染器。智能剪辑审阅页的上下间距各减 2px，恢复 820px 最小高度；原按钮与操作完整保留。缩略图观察器使用显式 Qt 槽、弱引用和销毁生命周期检查，避免模型销毁时继续调度；补加真实视图删除回归。真实 FFmpeg 字符描边校验继续检查保护区、外描边与 Qt/native 像素匹配，不降低匹配率；扩大测试字形取样。
- 余下原失败项包含新版分页、按钮位置、设置集中到“后台任务与并发”、随机字号预设行为、Qt 类型/生命周期以及其他模拟对象更新。以当前实际控件/配置行为验证，而非删掉原有功能断言。GPU 模型选择同时验证 float16 和 int8_float32 两条分支，保持本地模型加载限定；未进行真实联网或付费 API 调用。
- 完整 552 模块隔离回归已启动（22:36 CET），使用项目内置 FFmpeg 9.0.2、真实缩略图测试、临时数据及禁止外部网络。结果尚待统计。发布及许可证审计结论保持未完成。

### 22:39 CET：发行前媒体依赖实物核对（不是发行许可确认）

待完整回归期间核对了项目专用虚拟环境和内置命令行程序，避免把四套 FFmpeg 错当成同一套：

| 实际组件 | 本机证据 | 尚需发行材料 |
| --- | --- | --- |
| 独立 FFmpeg 9.0.2 CLI (gyan essentials) | ffmpeg -buildconf 明示 GPL、version3、static、x264、x265、xvid；runtime/ffmpeg/BUILD_INFO.txt 已记录 ZIP 校验值、提交 946fcce07b、原 GPLv3 文本 | 对应源码、所有静态链接外部库与构建材料；安装包附上声明和源码取得方式。 |
| PySide6 / Addons / Essentials / shiboken6 6.11.2 | Qt DLL avcodec-61.dll 直接调用 avcodec_version 得 61.19.101，许可 LGPL 2.1 or later；配置中源目录 FFmpeg-n7.1.5、MSVC、shared、zlib 1.3.1 | Qt、绑定层、Qt Multimedia 对应版本源码和全部实际分发声明；可替换 DLL 的安装包实测。 |
| PyAV 17.1.0 (本项目 source-only assembly) | av/_assistant_ffmpeg/avcodec-62.dll 直接报告 62.28.103、LGPL 3 or later；configure 明确关闭 x264/x265/xvid；现有 AssistantTool-source-media.txt 记录 conda 包及 DLL ZIP 哈希、提交 a8029b6528 | 最终包要确认只带此版本对应 DLL，并汇集该版本源码、外部库和相应声明。 |
| OpenCV contrib wheel 4.14.0.94 | cv2.getBuildInformation() 显示 OpenCV 4.14.0、预构建 FFmpeg 组件 avcodec 61.19.100 / avformat 61.7.100 / avutil 59.39.100 / swscale 8.3.100；实际含 opencv_videoio_ffmpeg4140_64.dll | 核实该 wheel 内 DLL 的原始构建、对应源码和完整声明，不能用 Qt/PyAV/CLI 的来源替代。 |

Qt 6.11 官方授权文档明确 Graphs、Quick 3D、Quick Timeline 等属于 GPLv3 模块；当前虚拟环境中存在相关 DLL，且应用实际使用 Qt WebEngine、Qt Multimedia，不能直接删除 Qt 模块后就认为无影响。应先核对打包依赖树、排除真实未使用的 GPL 模块，再对内部候选包进行启动、播放、预览、LEX、网络插件等冒烟验证。已有 check_release_artifact.py 公开发行门禁不应取消。官方参考：[Qt 6.11 licensing](https://doc.qt.io/qt-6.11/licensing.html)、[Qt 6.11 third-party credits](https://doc.qt.io/qt-6.11/licenses-used-in-qt.html)（网页当前覆盖 6.11.3，不可替代本机 6.11.2 的对应源码）、[FFmpeg legal](https://ffmpeg.org/legal.html)。实际分发是否满足各项许可需以最终产物和实际许可条件复核。

### 22:46 CET：完整回归中的两项并发测试波动

本轮完整套件在第 120 和 121 个模块记录两项失败：64 路压力测试等待真实主机资源，并使用 8 秒 barrier；3 路重叠测试用 55/120ms 模拟编码时长，其他进程抢占时只测到峰值 2。原模块重跑结果分别仍失败和通过。在保持原真实调度器、内存余量策略及 64/3 峰值、72 项顺序提交、不重复覆盖断言的前提下，仅调整两个测试夹具：固定充足的模拟系统内存计数，64 路同步窗口 30 秒，3 路使用明确 barrier 证明同时进入编码。物理内存不足逻辑仍由独立测试覆盖，不改变生产代码。两个模块和三个直接引用其夹具的模块（memory_admission、read_ahead、render_timing）在完整套件继续运行的负载下另行复测均通过，共 75 项测试，零失败、零错误、零跳过、零 Qt 回调错误。此前已完成的相应完整套件日志原样保留，以新复测做补充，不将本轮原始汇总伪报为零失败。

### 22:56 CET：完整隔离回归及补充验证结论

- 完整套件原始汇总：552 模块，548 首轮通过，4 首轮失败（共运行 7481 项，失败 5、错误 6、跳过 34、Qt 回调错误 0，超时 0）。
- 四项失败均已处理并重新实测成功：两个并发测试夹具的确定性修正见上一节；7z 环境缺失经用户明确授权，在项目 .venv-py314 中依据 requirements/constraints 安装 py7zr 1.1.4、brotli 1.2.1、inflate64 1.0.4、multivolumefile 0.2.3、pybcj 1.0.8、pycryptodomex 3.24.2、pyppmd 1.3.1、texttable 1.7.3，保留已安装 psutil；pip check 成功。真实 7z 解压、密码/损坏/取消、素材同步和路径隔离 18 项验证通过。另一个发行测试 runner 旧静态断言检查已替换的网络禁用函数名；改为验证绑定/连接守卫并新增行为测试（未改守卫）：拒绝外部及任意本地端口，仅允许指定合成模块自身监听地址。runner 4 项与真实合成网络断线模块 36 项复测全通过。
- 按完整首轮日志与最新对应补充复测合并统计（不改写原始 summary）：552 个模块均已验证，7482 项计入结果，其中 **7448 通过、34 条件跳过、0 未解决失败、0 错误、0 Qt 回调错误、0 超时**。新增的 1 项为网络守卫行为测试。跳过主要是未授权实际用户素材、真实硬件编码（NVENC/QSV/混合）、DNxHR Alpha 文件、未安装 Fredoka、系统不允许创建符号链接或明确 opt-in 的长批处理/性能/截图测试；不是通过。不存在真实账号、在线付费 API 或实际项目数据验证结论。
- 原始完整运行与补充复测日志独立保存；此次未在最终固定环境与测试快照重新执行全 552 模块，不能声称一次最终全绿的完整门禁。正式版仍须按最终包实际二进制完成独立许可合规审计、核对源材料、复验必要硬件/真实素材功能及发行检查。未提交/推送 Git、未发布安装包。当前项目文件留在本机，原有未提交内容保持不变；各次修订有原始字节备份。
