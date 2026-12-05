# 第三方组件声明

新版桌面窗口使用 pywebview（BSD-3-Clause）和 Microsoft Edge WebView2 Runtime。页面随包分发编译后的 Tailwind CSS、Lucide 图标、Inter 与 JetBrains Mono 字体；许可文本位于 licenses 目录。

画外声使用以下开源组件。发布包中的 `licenses` 目录包含需要随产品分发的许可证文本。

- edge-tts 7.3.1 — LGPL-3.0-or-later；在线语音功能使用 Microsoft Edge 的在线语音服务。
- FFmpeg（由 imageio-ffmpeg 分发）— 具体配置对应 LGPL/GPL 条款，以随包二进制信息为准。
- Pillow、sounddevice、tkinterdnd2、OpenCC 及其传递依赖 — 各自许可证以安装分发包元数据为准。
- Lucide Icons（界面图标，固定源码版本 `66d8f9fc394b8530377e5f6112f0b8908ba01280`）— ISC；其中部分源自 Feather Icons（MIT）。完整许可证随发布包放在 `licenses/lucide-LICENSE.txt`。

默认“本地离线”不会调用云端视觉模型。使用“在线 AI 配音”或“音色试听”时，待合成字幕文字会发送给实际使用的 Microsoft Edge、阿里云百炼或 OpenAI 语音服务。默认使用 Microsoft Edge；切换到其他配音服务需由用户手动选择。用户主动选择 Qwen、DeepSeek 或 OpenAI 视频内容理解后，软件会在本地抽取最多 24 张压缩 JPEG 关键帧并发送给所选 API；完整视频文件及其音轨不会由该流程上传。画面仍可能包含人物、位置、屏幕文字或其他敏感信息，请在符合素材授权与服务商数据政策的前提下使用。所有生成语音均为 AI 合成语音。上述服务均非本软件自营服务，可用性、计费和数据处理规则以各服务商条款为准。

内置语音使用 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（Apache-2.0）、ONNX Runtime（MIT）和 [MeloTTS 中英双语模型](https://huggingface.co/csukuangfj/vits-melo-tts-zh_en)（MIT）。该模式在本机合成，模型随 Windows 发布包分发。

可选本地克隆使用 [ZipVoice](https://github.com/k2-fsa/ZipVoice) 和 Vocos；模型权重由用户首次使用时从 [sherpa-onnx 官方发布](https://k2-fsa.github.io/sherpa/onnx/tts/zipvoice.html) 获取。模型和声码器未随程序分发。

人声分离使用 [Deezer Spleeter](https://github.com/deezer/spleeter) 和 [sherpa-onnx 发布的双轨 ONNX 模型](https://github.com/k2-fsa/sherpa-onnx/releases/tag/source-separation-models)。Spleeter 许可见 licenses/Spleeter-LICENSE.txt。
