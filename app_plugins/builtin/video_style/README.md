# 视频风格化与调色

工具菜单 → 视频风格化与调色。一次添加或拖入多个视频，选择风格、强度、绿幕保护与输出目录；后台生成新 MP4，不覆盖源文件。

- LUT：清透明亮、温暖金光、清冷蓝调、古典柔光、鲜艳清晰，绿幕保护可独立开启。原创 33³ SDR RGB LUT；同一预设也在公共 LUT 节点中提供。不是 Log/HDR 色彩空间转换。
- AI：OpenCV DNN 本地 Mosaic 风格，整帧原始尺寸推理、仅为卷积步幅补边再裁回。关键帧模式仅把光流估计降采样，纹理仍从原尺寸帧取样；低置信度时补算。逐帧模式每帧推理再做时序融合。默认 CPU；目前限制约 1080p、恒定帧率，不会静默降低画质。风格会改变面部细节；绿幕保护基于像素色值，并非语义抠像。
- 原尺寸、时长、可核实帧数、音轨数在发布前校验。适合 MP4 等本地 SDR 视频；AI 不支持未转正的旋转/非方形像素或可变帧率。模型缺失时 LUT 仍可使用。

本机模型保存在被 Git 忽略的 PluginData/video_style/mosaic-9.onnx，原始来源 ONNX Model Zoo (Fast Neural Style, Mosaic-9)：https://github.com/onnx/models/tree/main/validated/vision/style_transfer/fast_neural_style 。SHA-256: fa646dedade881243f8d5a2ceb7de2b93675b21fc24f7482894ac4851a9a0a47 。模型权重不加入本次 Git 提交、不自动下载，也不声称已审查再分发授权。
