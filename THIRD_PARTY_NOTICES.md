# YTavern 第三方组件与署名

YTavern 自有代码采用 [PolyForm Noncommercial 1.0.0](LICENSE) 许可，仅限非商业使用。使用或再分发第三方组件时，请保留相应的版权声明、许可正文及随附的第三方声明。角色素材和声音权重的使用范围见各角色包的说明。

## 网页与本地服务

| 组件 | 用途 | 许可与署名 |
| --- | --- | --- |
| [Preact](https://github.com/preactjs/preact) | 网页界面 | MIT · Copyright (c) 2015-present Jason Miller |
| [@preact/signals、@preact/signals-core](https://github.com/preactjs/signals) | 界面状态 | MIT · Copyright (c) 2022-present Preact Team |
| [psd2live](https://github.com/tsunehimatoi/psd2live) v3.11.0 | 2D 舞台的 `p2l.js` 和 `p2l_runtime.wasm` | MIT · [随附声明](frontend/src/avatar/p2l/license.json) |
| [FastAPI](https://github.com/fastapi/fastapi) | 本地服务 | MIT · Copyright (c) 2018 Sebastián Ramírez |
| [Pydantic](https://github.com/pydantic/pydantic) | 数据校验 | MIT · Copyright (c) 2017 to present Pydantic Services Inc. and individual contributors. |
| [jieba](https://github.com/fxsjy/jieba/blob/master/LICENSE) | 中文分词 | MIT · Copyright (c) 2013 Sun Junyi |
| [ONNX Runtime](https://github.com/microsoft/onnxruntime) | CPU 模型推理 | MIT · Copyright (c) Microsoft Corporation |

网页组件版本见 [npm 锁文件](frontend/package-lock.json)。[Python 核心依赖](requirements-core.txt)由安装器安装。请按实际安装版本核对各依赖的许可证。

## BGE 记忆检索

北京智源人工智能研究院（BAAI）发布的 [BGE Small 中文模型卡](https://huggingface.co/BAAI/bge-small-zh-v1.5)标注了 MIT 许可。`embedding_bge_small_zh.zip` 使用 `bge-small-zh-v1.5` 的 ONNX INT8 量化版本。再分发前还需核对量化文件、分词器及其配置的实际来源和许可。

## Unity 播放器与 3D 舞台

`stage_player_win64.zip` 包含 Unity Runtime。请核对构建版本对应的 [Unity 软件条款](https://unity.com/legal/editor-terms-of-service/software)中有关运行时分发的规定，以及播放器各组件的随附声明。工程依赖见 [Unity 包清单](stage/unity_player/Packages/manifest.json)和[锁文件](stage/unity_player/Packages/packages-lock.json)。

| 组件 | 用途 | 许可与署名 |
| --- | --- | --- |
| [UniVRM](https://github.com/vrm-c/UniVRM/blob/v0.131.4/Packages/VRM/LICENSE.md) | VRM 模型加载 | MIT · Copyright (c) 2020 VRM Consortium |
| [UniGLTF](https://github.com/vrm-c/UniVRM/tree/v0.131.4/Packages/UniGLTF) | glTF 模型加载 | MIT · Copyright (c) 2018 ousttrue |
| [MToon](https://github.com/vrm-c/UniVRM/tree/v0.131.4/Packages/VRM/MToon) | 卡通材质 | MIT · Copyright (c) 2018 Masataka SUMI |
| [uLipSync](https://github.com/hecomi/uLipSync) | 口型同步 | MIT · Copyright (c) 2021 hecomi |
| [lilToon](https://github.com/lilxyzw/lilToon) | 材质着色 | MIT · Copyright (c) 2020-present lilxyzw，另见该包的第三方声明 |

## MIT 许可正文

```text
MIT License

Copyright (c) 2026 PSD2Live contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
