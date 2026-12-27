# Qt Windows 正式发行专项验收

基线：`ff2241b29117190d0c9b204898ff50697aaea0d8`。复用已完成的 554 模块回归，不改变业务代码、已验证媒体组件、授权门槛或用户日常安装。

## Qt DLL：同版本、不同字节的实测通过

用 Qt 官方 Windows x64 MSVC2022 的 6.11.2 在线 SDK 构建替换，验证了 QtBase 归档的[官方 SHA-256](https://download.qt.io/online/qtsdkrepository/windows_x86/desktop/qt6_6112/qt6_6112_msvc2022_64/qt.qt6.6112.win64_msvc2022_64/6.11.2-0-202608131017qtbase-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-X86_64.7z.mirrorlist)和 Qt Multimedia 归档的[官方 SHA-256](https://download.qt.io/online/qtsdkrepository/windows_x86/desktop/qt6_6112/qt6_6112_msvc2022_64/qt.qt6.6112.addons.qtmultimedia.win64_msvc2022_64/6.11.2-0-202608131017qtmultimedia-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-X86_64.7z.mirrorlist)。没有安装 SDK，也没有下载新的 Python 运行环境。

- 原始 `Qt6Core.dll` SHA-256：`d6a3c37c5263c5d418fc0e80b722bc9fca7c0859e6f635f9624a2fde00bdc653`；替换件 `22c113a5644b875b2c85482723cd5d2e6a3a4029169778fcc78adde08ef3b6aa`。
- 替换集合包括 QtCore、Gui、Widgets、Network、Multimedia、Windows 平台和媒体插件，以及 Qt Multimedia 自己的五个 FFmpeg DLL。保留原 PySide6/Shiboken Python 绑定。
- 在隔离冻结探针的实际程序进程中验证播放器解码与跳转、LEX 本地编辑器握手均通过；Windows 模块清单确认加载副本中的替换 Qt6Core、Qt6Gui、Qt6Widgets；播放器另外验证了 Qt6Multimedia、ffmpegmediaplugin、avcodec-61。该结果仅覆盖这些已替换组件，不等同于重建并替换 Shiboken、全部 Qt 模块或 WebEngine 引擎。
- 历史跨补丁版本 6.11.3 混搭失败与本次同版成功并不矛盾。替换说明采用同 ABI/同版，禁止把混搭当成升级方式。

## 许可、来源及 Qt Multimedia

- Qt 6.11.2、PySide6/Shiboken 6.11.2 源码归档已同官方 SHA-256 比对。Windows 公开打包步骤现在收录 `ThirdPartyQt/`，其中含 Qt/PySide LGPL v3、配套 GPL v3、Chromium 主许可证、Qt Multimedia 自用 FFmpeg LGPL 2.1 和 zlib 原件。主 `NOTICE.md` 指向该目录，并保留第三方许可和替换权。
- Qt Multimedia Windows SDK 与 PySide6 wheel 的 FFmpeg DLL 字节不同，但两边的实际 DLL 均自报 7.1.5、LGPL 2.1 或以后和相同 MSVC 共享库构建配置。Qt 6.11.2 对应的 [COIN provisioning `713a3653`](https://github.com/qt/qt5/tree/713a36536903d172f9e6737584d428753c119496/coin/provisioning) 中，Windows FFmpeg 脚本实际固定 n7.1.5；Windows zlib 采用 1.3.1，下载摘要与已保留的源文件一致。该树包含构建时的 zlib 兼容调整。源码归档、FFmpeg 官方签名和 Qt 构建脚本可追溯；没有执行上游构建脚本，也不把这条对应证据扩展到另三套 FFmpeg。
- Qt WebEngine Chrome/Chromium 的所有实装第三方版权/组件清单以及最终源码交付方式尚未盖章。基础 Chromium 许可证和源代码链接不是“全部第三方通知齐全”的证明。未删除发行门槛。

## 新增安全发现：不能把 6.11.2 当作已完成安全验收

实际 PySide6 6.11.2 环境的 Qt WebEngine 基础 Chromium 为 `140.0.7339.225`，安全补丁基线为 `151.0.7922.71`。已用上游版本声明区分 Chromium 主版本和 Qt 回移补丁号。抽查的安全结论如下（未制作或运行漏洞复现）：

| 公告 | 包内和调用证据 | 发行处理 |
| --- | --- | --- |
| [CVE-2026-95611（Qt SVG）](https://www.qt.io/blog/security-advisory-cve-2026-95611-qt) | `Qt6Svg.dll` 和 `qsvg.dll` 都在包内，应用在部分本地/远端图片预览路径使用 Qt 的通用解码。不能仅凭常用文件扩展名判定不可达。 | 建议补官方修复；若整体升级，使用一整套绑定与 Qt 模块重建，重新核对包内素材和首屏。 |
| [CVE-2026-95620（QNetworkAccessManager）](https://www.qt.io/blog/security-advisory-cve-2026-95620)；[CVE-2026-105939（WebSockets）](https://www.qt.io/blog/security-advisory-cve-2026-105939-qt)；[CVE-2026-114366（WebSockets）](https://www.qt.io/blog/security-issue-cve-2026-114366) | 发行包有相关 DLL；源码未见直接建立相关 HTTP/2 或 Qt WebSocket 会话，Qt 网络守卫或导入不等于使用受影响业务路径，间接调用范围待核对。 | 不当作误报；跟随官方修复，并检查不需要的模块可否安全排除。 |
| [CVE-2026-101201（Qt JSON）](https://www.qt.io/blog/security-advisory-cve-2026-101201)；[CVE-2026-103645（QTextCodec）](https://www.qt.io/blog/security-advisory-cve-2026-103645)；[CVE-2026-107472（TSCII）](https://www.qt.io/blog/security-advisory-cve-2026-107472)；[CVE-2026-82292（Qt XML）](https://www.qt.io/blog/security-advisory-cve-2026-82292) | `Qt6Core.dll` 在包内；跨语言会话等 Qt 间接调用面未经穷尽。未发现 `Qt6Core5Compat.dll`、`Qt6Xml.dll`，不把其专属路径误记为已到达。 | 跟随修复并确认最终 DLL 清单；无项目侧触发证明。 |
| [CVE-2026-124750（Qt WebEngine TLS）](https://www.qt.io/blog/security-advisory-cve-2026-124750-qt-webengine) | 目前 WebEngine 使用位置为本地 LEX，页面拒绝普通网络导航和请求；存在于包内的受影响版本不等于应用当前暴露远端 TLS 通道。 | 6.11.3 仍在公告范围，升级计划需另核 Qt WebEngine 补丁或供应商所列修复版本。 |
| [CVE-2026-137940（Pillow）](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) | OSV 命中目前的 13.0.0；项目对 `ImageMath` 的静态搜索无结果，没有发现业务使用公告中的运算接口，未穷尽所有打包依赖间接调用。 | GHSA 暂无可升级版；跟踪正式修复并记录调用路径，不降低现有门槛。 |

同次 OSV 抽查未返回 filelock 4.3.0、protobuf 7.36.2、PyInstaller 6.22.3、pypdf 7.2.0、requests 2.34.2、urllib3 2.8.0、PySide6 与 Shiboken6 的 PyPI 版本告警。它不覆盖 Qt 原生 C++ 告警，也不是全面依赖清关；Qt 已另查官方公告。
