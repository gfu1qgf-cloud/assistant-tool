# 验证、截图与发布

[返回目录](README.md)

## 可重复的最小验证

在已准备好的项目 venv 中、仓库根目录执行：

```powershell
$env:QT_QPA_PLATFORM='offscreen'
.\.venv\Scripts\python.exe -m unittest -v tests.test_developer_documentation
.\.venv\Scripts\python.exe -m unittest -v tests.test_plugin_host tests.test_background_tasks
```

完整隔离模块测试入口是 `python packaging/run_tests_isolated.py`，耗时可能较长，且旧问题可能导致失败；不能把某一个新测试通过写成全仓全部通过。它按模块新进程运行，降低 Qt/原生库相互污染，但**不是自动隔离真实账号、生产配置或付费网络**。业务测试必须自行用临时数据、替身和禁网策略。

测试至少覆盖：成功、空输入、非法参数、源文件不存在、网络失败、取消、超时、重试、重复点击、窗口关闭重开、旧回调迟到、资源释放与多任务隔离。必须验证失败后的下一项仍能继续，而不只是断言抛出异常。

## 示例与截图

[`test_developer_documentation.py`](../../tests/test_developer_documentation.py) 载入文档中的插件，不将其安装进正式主窗口；验证真实宿主注册、设置页协议、节点计算和后台结果。只使用临时存储，不读取真实任务和 Key。

生成本目录示例截图：

```powershell
$env:QT_QPA_PLATFORM='offscreen'
$env:LZX_DOC_SCREENSHOTS='1'
.\.venv\Scripts\python.exe -m unittest -v tests.test_developer_documentation
Remove-Item Env:LZX_DOC_SCREENSHOTS
```

这是显式的开发动作，会覆盖 `docs/developer/assets/plugin-*.png`。正常测试不写截图。截图来自宿主实际挂载的 Qt 控件，标明隔离示例，不从生产界面复制账号/Key。字体/DPI不同可能有像素差异，更新后肉眼检查溢出和截断，不要求逐像素相同。

## 提交边界

- 文档、公开示例、截图、测试与源码可以提交；配置、凭据、历史、临时项目、个人待办不提交。
- 先看 `git status`、逐文件审查 diff，当前工作区可能有其他开发者未提交修改。
- 文档引用使用仓库相对路径，不使用开发者绝对路径或过期行号。
- 修改公共 API 时同步更新文档、完整示例及测试，记录兼容/迁移条件。
- 新增依赖需验证许可证、固定策略、原生运行栈与发行包，不为写文档引入网站构建依赖。

## 打包排除

当前 [`AssistantTool.spec`](../../packaging/AssistantTool.spec) 是数据资源显式白名单，不打包整个仓库。发行工作流只另外复制根 README、CHANGELOG、示例配置与必要图标；开发手册不在资源清单。文档示例不放进 `app_plugins` 包，因此 `collect_submodules('app_plugins')` 不会把它作为内置插件收集。

[`check_release_artifact.py`](../../packaging/check_release_artifact.py) 会拒绝项目开发文档路径；防止以后改成整目录复制时悄悄把手册、截图和示例带给用户。第三方依赖自带的合法文档/许可证不应被通用的“删所有 README”规则误删。

组内分享配置是独立的私有分发资料，不随公开源码或 EXE 发布。检查器拒绝任何层级的“组内分享配置”目录／ZIP（含日期后缀）、密盘启动绑定和配置备份；即使已经清理凭据，也不能把组内列名、分类和业务设置顺带公开。更新私有分享包时必须核对 ZIP 与展开目录一致，避免只修改目录却分发旧 ZIP。此检查只覆盖已知路径，不替代内容审查。

本机固定入口为程序根目录 `本地分发/`：内部版保留内部工作配置；外部版只维护通用基础列名，各自有 `当前配置/`、配置 ZIP 和 `配套资源/`。旧版本只进入 `历史归档/`，`分发清单.json` 记录当前包。整个根目录由 Git 忽略且被公开发行包检查拒绝；不能以“外部版”或“通用配置”为理由强行加入 Git。维护脚本必须使用清单／固定路径，不再扫描、猜测多个 config 副本。

Flow 扩展是运行必需的数据资源，不是开发文档。spec 在 `COLLECT` 后通过 [`flow_bridge_resources.py`](../../packaging/flow_bridge_resources.py) 从固定上游及桥接源码重新构建，并仅复制白名单内且已校验的文件到 EXE 同级 `browser_extensions/flow_bridge/`。不要直接复制开发者正在使用的扩展目录，更不要复制整个仓库。主程序要求版本、构建器版本、manifest 与来源清单必须一致；缺文件、额外配置、空文件或危险资源引用均阻止打包。上游新增资源时，须同步审查资源白名单及发行包必需文件测试。

冻结程序从 EXE 同级查找扩展；`_internal` 中的 Python 模块路径不作为 Chrome 安装路径。完整发行包已带构建后的资源，运行时不需要 `tools/` 或上游源码；若 EXE 与扩展版本不匹配，应恢复完整包，不在用户机器上临时运行源码构建工具。`test_flow_release_bundle` 会真实执行本地固定构建器、检查模拟冻结目录和 ZIP 缺项；它不启动 Chrome、不发起生成，也不等于完成真实 EXE 验收。

发行包隐私检查同时覆盖节点工作流、AI 试用台、素材分配／视频检索缓存、卷内数据副本及迁移暂存。`test_release_privacy_inventory` 将源码私有目录清单与拦截规则对照，避免增加新数据目录却忘记更新发布保护；依赖自己的深层 `config/` 资源和内置公开日历仍允许携带。

```powershell
python packaging/check_release_artifact.py dist_final/AssistantTool-Windows.zip
```

打包与发布分开：本地修改或 commit 不等于授权创建 tag、推送、Release 或 PR。正式版本还需要 CHANGELOG 独立记录、原生媒体依赖、构建身份和发行包隐私检查。

### 闭源发行 · PySide6 迁移核验

本分支只供本机验证。发行工作流在打包后使用 `check_release_artifact.py --public`，在未解决下列授权事项时拒绝发布。裸调用该检查器只做结构／隐私检查，通过不等于可以分发。包内必须没有 PyQt；原开发分支和已发行旧版另行处理。主程序不改授权。

| 实际组件 | 已核实 | 对外发布前 |
| --- | --- | --- |
| PySide6／Shiboken6／Qt 6.11.2 | 采用 Qt for Python 的社区包。现有 PyInstaller 目录式布局保留原生库。实际 Qt Multimedia 的 `avcodec-61.dll` 自报 LGPL 2.1 或以后版本、按共享库构建，未报 GPL 或 nonfree 编译开关。 | 盘点最终 ZIP 内的 Qt 模块及其附属组件，排除仅 GPL 的模块；补齐许可、归属和对应源码获取安排，实测兼容 DLL 可更换，分发条款不得禁止 LGPL 所允许的调试修改。 |
| 独立 FFmpeg／ffprobe／ffplay | Gyan 9.0.2 essentials：`ffmpeg -L` 显示 GPL 3 或以后版本，包含 libx264、libx265；主程序以独立进程调用。包内保留 LICENSE、README 和构建信息；README 链接的 FFmpeg 提交为 `946fcce07b`。 | 确认组合分发边界，补齐对应构建的源码、构建脚本及外部组件（不能只把 FFmpeg 主仓库链接当作完整源码），或改为正式安装包不附带 CLI、由用户独立安装，之后复测渲染和软件编码回退。 |
| PyAV 17.1.0（faster-whisper 的音频解码依赖） | Windows wheel 的 `avcodec-62-*.dll` 自报 LGPL 3 或以后版本，但编译配置包含 x264/x265，PE 导入表也确实直接引用 wheel 自带的两份 DLL。没有核实这些二进制的另一套授权，不能以 Python 外层 BSD 或 FFmpeg 自报字符串放行。 | 推荐以可追溯的 FFmpeg LGPL-only 共享库重建 PyAV，不包含 x264/x265、`--enable-gpl` 或 `--enable-nonfree`；验证 PyAV 音频解码、Whisper 推理和 EXE 重新打包。若考虑替换依赖则单独决策，不应为过门禁静默删字幕功能。 |
| OpenCV 4.14.0 的视频读取库 | 包内另有 `opencv_videoio_ffmpeg4140_64.dll`，不是上述三套 FFmpeg 中的任一套。opencv-python 上游及 wheel 的第三方声明将其 FFmpeg 列为 LGPL 2.1。 | 按实际发布的 DLL 核对对应构建源码和声明是否齐全；不要只查命令行 FFmpeg。见 [opencv-python 第三方声明](https://github.com/opencv/opencv-python/blob/4.x/LICENSE-3RD-PARTY.txt)。 |
| Flow Bridge | 重建 ZIP 保留固定上游源码、桥接补丁、GPL 3.0 正文以及原许可报告；源码包不含桌面端 Python 模块。程序包内扩展和独立扩展逐字节核验。 | 固定快照的上游 `LICENSE` 声明 GPL-3.0-only 但正文是自动生成合规报告；还需确认权利人授权、上游快照是否为对应的首选可修改源码及第三方成分。扩展应独立授权，核查与闭源宿主的组合分发边界；证据不齐时不要对外附带。 |

依据：[Qt for Python 许可](https://doc.qt.io/qtforpython-6.11/)、[Qt LGPL 义务](https://www.qt.io/development/open-source-lgpl-obligations)、[PySide6 6.11.2 官方源码](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.11.2-src/)、[FFmpeg 许可说明](https://ffmpeg.org/legal.html)、[PyAV Windows 二进制构建说明](https://github.com/PyAV-Org/pyav-ffmpeg)、[FlowCue 上游](https://github.com/dedeyuyu/FlowCue)、[GPLv3 分发义务](https://www.gnu.org/licenses/gpl-3.0.en.html)。这不是整体许可证清关或法律意见。

冻结播放器验收：在隔离环境中构建时设置 `ASSISTANTTOOL_LOCAL_MEDIA_SMOKE=1`，再通过 `AssistantTool.exe --isolated-media-smoke` 运行。不加载用户配置，用同包 FFmpeg 渲染蓝色 MP4，再通过 Qt Multimedia 定位并核对实际解码帧；0 成功，21 超时，22 解码错误，23 帧颜色或时间错误。该构建有 `LOCAL-TEST-ONLY.txt`，不允许正式分发。

### 本地源码 · 字幕与渲染分开准备

`packaging/install_source_media.py` 只用于 Windows x64 的独立 Python 3.14 虚拟环境。它对 conda-forge 的 PyAV 17.1.0 原生模块和 FFmpeg-Builds 8.1.3 快照核对固定 SHA256，先暂存验证，再安装兼容的本地 wheel。只取字幕用的 7 个共享库和许可，不安装下载包中的 EXE。运行验证检查 FFmpeg 的 LGPL 声明、编译选项、ABI 和解码器。渲染仍以独立进程调用开发机的原有 FFmpeg，不改变 x264/x265、硬件回退或输出预设；播放器继续用 PySide6 的 Qt Multimedia。

这不是公开发行流程：它没有更改 PyInstaller／CI 的分发授权门禁；新建的本地 wheel 和下载归档不提交。已准备好的源码工作树通过 `启动程序.cmd` 运行，不需要 EXE。
