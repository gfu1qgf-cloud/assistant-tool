# 正式发行增量复审 · 2026-12-27

状态：本地开发候选检查记录，不是正式发行审核通过证明。基线是个人仓库 `main` 的 `3029b73` 与 12 月 27 日的日常源码快照；未复用旧 PySide6 迁移分支作为发行版本。

## 本次变化

- GPT 图片翻版新增风格模板及本地示例图；视频风格化插件增加原尺寸 LUT 和本地 Mosaic-9 处理。新增源码和修改行未命中本次高置信度凭据特征；示例 JPEG 可解析，未发现 EXIF 或 XMP 元数据。未纳入配置、账号、任务数据、安装包或整个未跟踪的浏览器扩展目录。
- 视频风格化模型改用宿主的数据文件接口，限制读取长度并校验实际字节数及 SHA-256，非法权重不会交给 OpenCV。已用与上游摘要相同的本机文件对程序生成的空白帧做尺寸保持的推理检查。
- 修复视频风格化后台任务完成回调与 Qt 窗口自带的 `finished(int)` 信号同名的问题。旧连接会在任务已经提交后报错，实际界面却未接好完成通知。现已验证任务句柄与窗口收尾，线程仍由任务管理器回收。

## 不应沿用的旧结论

- 上一次全量回归对旧快照记录了 63 个失败模块；它不能代表昨晚修正后的版本。以新快照复测原失败模块和新功能共 71 个模块；首轮 69 个通过，剩余存储与线程两组修复后均复测通过。修复后视频风格化、存储、线程共 28 项断言测试通过。这是定向回归结果，尚不是新快照的全量通过记录。
- 上次测试 EXE 不是此快照的正式安装包。其静态检查发现 19 个被公开发行门禁拒绝的 Qt DLL，288 个 Qt PE 文件可解析；引用这些 DLL 的其余文件为可选 QML 插件及 QML 调试器组件，尚未完成剪除后的 LEX 和播放器冒烟。Qt 核心、Multimedia 和 WebEngine 不能一并删除。
- Mosaic-9 的版本与哈希已同 [ONNX Model Zoo 的固定发布记录](https://huggingface.co/onnxmodelzoo/mosaic-9/commit/9a267ba8540fba8fb12bc78f3770e0fd9c923c56) 核对。权重目前只来自本机已安装文件，没有加入源码或包；干净机器默认只能用 LUT，AI 模式的安装步骤及分发安排需要正式验收。

## 放行条件

在同一已提交源码上完成全量回归和干净机器构建，核对功能没有因打包裁剪而丢失，验证 Qt 和 FFmpeg/OpenCV 对应分发材料，再提交审核或打正式标签。不关闭已有门禁。许可参考：[Qt 许可说明](https://doc.qt.io/qt-6/licensing.html)、[FFmpeg 分发指引](https://ffmpeg.org/legal.html)。上一轮漏洞的细节见[安全审核阶段报告](audit-latest-20261226.md)。

## 全量回归与打包前置验证

- 本地源码 `00cc5e5`：553 个测试模块全部跑完；原始汇总为 551 组通过、2 组失败，7493 项测试，含 42 项跳过，未见 Qt 回调错误。原始日志与复测证据分开保留。
- 离线测试直接读取项目内的 FFmpeg / FFprobe。临时工作树起初没包含这两个不进 Git 的运行库；将既有已固定版本的运行库复制并核对字节后，在同一测试工作树复测 17 项全通过。
- 64 路压力测试的旧断言要求相互独立的任务按顺序写出文件，这与早已明确的「各自完成即可发布」行为冲突。现在分别验证确实达到 64 路、72 项恰好发布一次、返回路径按提交顺序、每个文件的内容都属于对应任务。未改生产调度；压力模块和渲染时序模块共 14 项复测通过。
- 构建规则只剪除未使用的 Qt 图表、图形、3D、时间线、QML 调试器和虚拟键盘。对上一次测试包的 288 个 Qt 二进制静态扫描：其中 58 个命中裁剪规则（含 19 个门禁标记的 DLL），剩余 230 个的静态及延迟导入未引用被移除的 DLL。新裁剪测试包构建成功，验证了 Qt 关键 DLL 是否在包内、19 个标记 DLL 已排除、播放器实际解码并跳转到第 1 秒。包含 LEX 修复的下一份测试包需再跑播放器与编辑器。

### 四套 FFmpeg 不共用同一份来源证明

| 随包组件 | 已对应的上游记录 | 仍需完成 |
| --- | --- | --- |
| Qt / PySide6 6.11.2 | [Qt 6.11.2 源码](https://download.qt.io/official_releases/qt/6.11/6.11.2/single/)；[PySide6 6.11.2 源码](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.11.2-src/)。从旧测试包的 `avutil-59.dll` 直接读回 [FFmpeg 7.1.5](https://github.com/FFmpeg/FFmpeg/tree/n7.1.5)，报告 LGPL 2.1 或更高版本，采用 MSVC 动态构建，配置包含 zlib 1.3.1。 | 核对最终包 DLL 构建信息；整理与该构建匹配的源码（包括 Qt 构建脚本、外部库）及许可；实测 DLL 替换。 |
| OpenCV contrib 4.14.0.94 的视频后端 | 旧测试包的 `opencv_videoio_ffmpeg4140_64.dll` SHA-256 为 `131d7657a173f659de69e1e331916e4a9c0d8cf7bde7201a6988af6056b94853`；其 MD5 与 [OpenCV 4.14.0 WIN64 构建固定值](https://github.com/opencv/opencv/blob/4.14.0/3rdparty/ffmpeg/ffmpeg.cmake) 一致。对应的[源码与构建提交](https://github.com/opencv/opencv_3rdparty/tree/33d5aa904ed04725cedd042394227520e49db453)已固定。MD5 仅用于与上游记录比对，不作安全校验。 | 核对最终包是否仍是同一二进制；整理源码、构建脚本、子依赖和对应许可材料。 |
| 独立 FFmpeg / FFprobe / FFplay 9.0.2 | [Gyan 9.0.2 发行记录](https://github.com/GyanD/codexffmpeg/releases/tag/9.0.2)对应 FFmpeg 源码 `946fcce07b`；当前 ZIP 由脚本固定 SHA-256，含上游许可和构建 README。 | 仍需核齐该构建的外部编码库源码、补丁及构建材料。它不是上面 Qt 或 OpenCV 的 FFmpeg，不能共用对应源码。 |
| PyAV 17.1.0 的音频解码依赖 | 本地测试版使用 LGPL 共享库。原下载地址已返回 404；替代者固定到 [FFmpeg-Builds 2026-11-30 月末发行版](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45)，二进制 ZIP 的 SHA-256 为 `ee25bbe9f737686b2184ff119cada3f3db3371e73d9a5839c63feaee84537d4e`，FFmpeg 源码提交 `945159fc5b`。 | 干净环境已通过 DLL 来源、许可、编码开关和真实音频解码验证。正式构建仍需核对打包后七个 DLL 与许可元数据、对应第三方源文件和构建材料。 |

以上是当前候选的工程验证记录，不是已发布公告或对再分发许可的最终结论。已按 `v3.5.4` 准备版本说明，未创建标签。

- 发布说明提取已用 12 项测试确认：只提取 v3.5.4 自己的内容，不夹带下面其他插件的历史详情。
- 将与上游 SHA-256 匹配的现有 Mosaic-9 文件放入模拟新装目录，使用本地合成 96×64、8 帧且有静音音轨的视频，实跑了 LUT、AI 关键帧及 AI 逐帧三种模式。三种输出均保留分辨率、视频帧数及音轨数量。随包 README 补充了独立安装模型的步骤；权重本身未随包再分发。
- 查出原 EXE 打包规则没有收录 LEX 的本地页面和 Monaco 编辑器资源。修复后公开构建先从固定 npm 包校验获取 Monaco 0.52.2，发布检查要求同时有编辑器资源和原始许可证／第三方公告，构建环境缺少 Monaco 会使测试失败。已用新下载的编辑器实测该页面的补全、参数提示、保存、F5 只读试跑与错误行提示；表格规则及打包检查也通过，冻结版另做启动验证。Monaco 内置的 DOMPurify 曾被[上游讨论 CVE-2025-26791](https://github.com/microsoft/monaco-editor/issues/4844)，上游指出其适用的模式未开启；LEX 只加载本地页面，补全和参数说明使用纯文本。仍应单独跟踪随包编辑器的依赖升级。

## 公开发行材料及实际 DLL 替换

- 最新隔离测试包已实际通过播放器解码与跳转、打包版 LEX 本地页面及 Qt 与 Monaco 握手。它仍是测试包，不可作为公开发行附件。
- Qt 6.11.2 源码 TAR.XZ 的 SHA-256 为 `6dcfbca271d76a6502741a2c0dc6fc98ef7dd0b7b4cfd0abcebb285a86a26f33`；PySide6/Shiboken6 6.11.2 为 `cba47efbaad1bedd529725cbc14e21f156c7a19366f07b3edfbb076ffd7afdf8`。已下载并与 Qt 官方 SHA-256 核对，归档含许可证原件。FFmpeg 7.1.5 与 9.0.2 的官方核心源码分别使用[上游公布的 PGP 密钥](https://ffmpeg.org/download.html#releases)验签通过；Qt 构建脚本、zlib、独立 CLI 静态依赖和发行声明是另外的材料。
- 可替换性实测：以 Qt 6.11.2 的同一冻结 EXE 为基线，从经哈希验证的 Qt 6.11.3 Windows wheel 只换 Qt 播放器的五个同 ABI FFmpeg DLL，替换前后五个文件哈希均不同，Windows 进程中确认载入了副本的 `avcodec-61.dll`。视频解码、跳转与独立 LEX 冒烟通过。这不等同于 Qt 本体 DLL 已验证可替换：单换 `Qt6Core.dll` 超时，整组测试用 Qt 6.11.3 本体与资源也没有通过。后续应取得匹配构建配置的兼容 Qt 6.11.2 本体来复测；不能把媒体 DLL 的成功外推到 Qt 本体。
- OpenCV：最新测试包 DLL 的 SHA-256 与上表一致。官方源码提交的说明直接标明二进制构建提交 `bd9418020a5c342be979c56d6e6434261959d3af`；已归档其许可、构建脚本和带版本的源码，其中含 FFmpeg n7.1、AOM 3.14.1、libvpx 1.16.0；OpenH264 2.5.0 的外部接口材料仍须按原构建方式核对。未用版本号相似的 DLL 代替。
- 独立 CLI：官方 `n9.0.2` 标签提交 `946fcce07b6dcd0331c8cc609192aeff5e1924f8` 与现有 Gyan 包记录一致，但[上游对应源码请求](https://github.com/GyanD/codexffmpeg/issues/260)尚未公开所需的完整外部库源码、补丁与构建材料。仅有 FFmpeg 主仓库或许可证不能消除此缺口。现有 CLI 和默认功能没有被替换。
- 在隔离区评估了公开构建脚本的另一套 CLI 9.1（[月末固定发行版](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45)，构建仓库提交 `c749f2e6531ef8ff4b83c5babe7af739d5243aa6`）。三个工具能启动，ASS 字幕、x264/x265、NVENC/QSV 等列于构建清单，实测 H.264 + AAC 编码通过。它不是原构建的无差异替代：滤镜清单没有原版 `drawvg`，外部编码器清单没有 `libvo_amrwbenc`、`libgsm`、`libgsm_ms` 和 `libspeex`；尚未验证所有目标机器上的硬件编码或旧媒体兼容。未切换默认版本。
- 干净 CI 改用独立虚拟环境的固定 LGPL PyAV，而不是依赖 PyPI wheel 解析结果；产物检查要求七个经过选择的动态库及对应许可与来源文本。版本审核报告在打包检查通过后才加入发布附件。


## 09:29–09:49 后续修复及源码环境验收

- Git本地提交 b73d7ac：锁定 PyAV 七个 LGPL DLL、上游许可的实际大小及 SHA-256；复用已有环境时先验字节再导入，正式包检查也实际计算归档成员摘要。此前测试 EXE 虽然具备正确文件名，但七个 DLL 与新固定归档均不一致；新的候选库全部匹配。针对篡改同长度文件的测试通过。没有放开任何公开发行门禁。
- Git本地提交 32567a0：在 761426e 隔离快照中对固定替代 FFmpeg 9.1 候选实跑16组媒体测试，首次6组失败。定位为 n9.1/夜间构建版本标记使滤镜脚本选项判断错误，以及9.1把输入队列选项改为只在输出端有效。修复按真实能力选择输入队列、兼容版本识别；六组失败回归和两组新增相关测试全部通过。候选累计18组共294项，284通过、10跳过；原9.0.2用修复后同样8组复测，99通过、3跳过、无失败。没有替换当前CLI，也没有宣称所有硬件及全部编码器兼容。
- 候选 FFmpeg 9.1 ZIP SHA-256 9eed0a1d7afe36f2ecb44c03104a545c62ef87cc017f7d862ea18bffe0204a14 已同[发行页校验清单](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/checksums.sha256)匹配。固定构建脚本提交 c749f2e6531ef8ff4b83c5babe7af739d5243aa6 ZIP SHA-256 022b306315be58186b80424d3b3cc17a643e3d8c78e90998f70f1e1c2d381089；精确 FFmpeg 核心源码提交 b19b76de5528db185d0887a931957afbb16d3194 tar.gz SHA-256 aab7b57247ee1720666494eb857fe779e43ff41284c897ac08f9b64de5b0b3e5。构建脚本源引用清单另见 [候选来源清单](ffmpeg-9.1-candidate-source-inventory.md)。尚未核齐选中配置的所有外部依赖及实际构建流程。
- OpenCV 源归档 SHA-256 e8b2f7513207b8ed28151f639668e708a357d49fe2d2236e9a508f55e9e19b4b 内部64位 DLL 同实际旧测试包、本机安装库 SHA-256 131d7657a173f659de69e1e331916e4a9c0d8cf7bde7201a6988af6056b94853 一致。原上游 OpenH264 API 归档只有32字节；构建及归档脚本引用旧 codec/api/svc 路径，而 v2.5.0 的官方源码实际为 codec/api/wels（四个 codec 头文件及 LICENSE 均存在）。已从 [v2.5.0 固定标签](https://github.com/cisco/openh264/tree/v2.5.0)下载完整源码 SHA-256 94c8ca364db990047ec4ec3481b04ce0d791e62561ef5601443011bdc00825e3。原测试包未包含单独 OpenH264 DLL，上游包装器按需动态加载。此记录补充了接口源码，但不证明旧脚本可原样重建，也不单独宣告授权放行。
- 日常源码环境已更新，而非生成 EXE：备份原 PyAV/filelock/pip 后，安装官方固定 wheel；PyAV 实际解码 AAC，OpenCV 实际读取 MP4，Qt 6.11.2。现有 FFmpeg 三个 EXE、LICENSE、README 与固定9.0.2上游归档逐字节匹配，不替换。此前本机缺失的 Monaco 0.52.2 通过原始 npm SHA-512 验证安装，106文件总14,008,004字节，目录清单 SHA-256 6474e87eccbae13810b772266e7eac30a2092bac963b4bb1ef8daf79cbbf7412。CI 明确先安装同样的官方 CPU Torch / Torchaudio wheel（2.13.0+cpu / 2.11.0+cpu），随后与本机共用 packaging/check_source_environment.py 验收；136项规范化依赖精确匹配，媒体字节及LEX完整目录通过，pip check无冲突。新环境9组回归共67项，66通过、1按原规则跳过；离屏WebEngine有图形后端警告，LEX功能测试通过。没有启动用户生产项目、上传、推送、打标签或生成EXE。

**公开发行仍未放行。** 本机已与当前正式版候选的固定依赖和资源对齐，可以用源码日常测试；若后续正式版候选切换FFmpeg/Qt/其他媒体依赖，必须再用同一个检查更新并复测。Qt本体兼容可替换验证、四套媒体对应源码及许可材料的最终审查、全量回归，以及真正的干净冻结包验证仍需完成。
