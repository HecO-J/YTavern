# YTavern

运行在本机的 AI 角色陪伴框架，提供对话、长期记忆、本地语音、点歌互动以及 2D、Live2D 与 3D 舞台支持。

聊天记录与记忆数据均保存在本地，对话模型可接入常见服务（如 DeepSeek 及其他 OpenAI 兼容接口）。框架默认内置可编辑的模板角色，可按需导入现成角色包，或结合内置指南制作自己的角色。

> **使用许可**　本项目自有代码采用 [PolyForm Noncommercial 1.0.0](LICENSE)（Copyright © 2026 HecO-J），个人学习、使用、修改和分享须遵守许可条款，**仅限非商业使用，禁止打包售卖**。

[快速部署](#快速部署推荐交给-ai-助手) · [功能概览](#功能概览) · [YTavern 示范角色包 · 泠鸢yousa](https://github.com/HecO-J/YTavern-Lengyuan) · [更新日志](CHANGELOG.md) · [反馈与交流](#反馈与交流)

---

![YTavern 主界面与舞台效果](docs/images/showcase-main.webp)

> *图示为[YTavern 示范角色包 · 泠鸢yousa](https://github.com/HecO-J/YTavern-Lengyuan)的实机运行效果，对话和记忆均为虚构示例。示范角色仅作展示，不包含在框架源码与默认安装中。框架首次启动时提供可编辑的 `_template` 模板角色。*

---

## 快速部署（推荐交给 AI 助手）

使用 **Codex、Claude Code、Antigravity 或 Cursor** 等 AI 助手时，可将以下指令发给助手。

```text
请帮我部署 YTavern（仓库地址：https://github.com/HecO-J/YTavern）。

1. 先询问安装目录。如我未指定，请推荐一个空间充足的非 C 盘目录，确认后再拉取仓库。
2. 阅读仓库内的 `.agents/skills/setup-tavern/SKILL.md`，先检查本机配置，用通俗中文说明本机适合启用哪些功能。
3. 与我确认安装档位以及角色方案（仅使用内置模板 / 同时安装 YTavern 示范角色包 · 泠鸢yousa https://github.com/HecO-J/YTavern-Lengyuan / 或后续自建角色）。若我表示不熟悉或由你决定，请根据本机硬件选择稳妥的配置完成部署。
4. 部署完成后启动服务并打开网页。遇到填写模型 API 密钥、可能产生费用的连接测试，或涉及改动、覆盖本地已有资料的操作时，必须暂停并引导我亲自确认，不要代为执行。
```

<details>
<summary>手动安装与离线安装入口（Windows 64 位 / Python 3.11）</summary>

1. 下载[最新版本源码（Source code (zip)）](https://github.com/HecO-J/YTavern/releases/latest)并解压，进入包含 `start.bat` 的目录。
2. 在 PowerShell 中执行以下命令安装并启动。
   ```powershell
   python tools/setup_tavern.py --profile minimal
   .\start.bat
   ```
3. 完整的手动步骤、全程离线安装（含依赖校验）、Git 克隆注意事项、独立桌面启动器构建与升级迁移说明，见 [详细安装指南](docs/install.md)。

</details>

---

## 功能概览

- **长期记忆与上下文透明**　中文向量记忆检索运行在本机 CPU 上，不占用显存。可在「设置 → 记忆」中检索、修正、停用或恢复记忆，在「上下文工作台」查看每轮输入占比与召回明细。
- **多形态角色舞台**　无独立显卡时可使用 2D 立绘与 Live2D。具备合适 Windows 显卡时可启用内置 Unity 3D 舞台并自由换装。
- **本地语音与音乐互动**　支持按需接入 CosyVoice 3 或 GPT-SoVITS 本地语音合成，支持点歌、清唱、接唱、合唱与随机猜歌。
- **角色卡与制作指南**　支持 SillyTavern V2/V3 角色卡与世界书导入导出。项目内置 5 套面向 AI 助手的操作指南（安装部署、从资料还原角色、创建角色包、导入 3D 衣装、CosyVoice 3 音色训练）。
- **数据留在本地**　聊天记录、记忆库、备份快照与 API 密钥默认保存在本机 `user_data/` 目录，支持局域网及安全配对后的移动端访问。使用在线模型时，本轮输入会发往所选服务商，可能产生费用。

---

### 查看和修改记忆

在「设置 → 记忆」中搜索关键词，选中一条记录即可修改或停用。下图用虚构的周末约定演示检索结果。

![在记忆库中检索湖边的约定](docs/images/showcase-memory.webp)

### 查看本轮输入

在「上下文工作台」输入下一句提问，离线试算各部分用量。试算不会向对话模型发送消息。

![上下文工作台展示本轮输入的估算用量](docs/images/showcase-context.webp)

---

## 安装档位

安装时可按本机硬件选择合适档位，后续可随时升档补装。

| 档位 | 适用场景 | 通用框架包含内容 |
| :--- | :--- | :--- |
| **`minimal`** | 普通电脑 / 无独立显卡 / 先体验对话与记忆 | 预编译网页界面 + CPU 中文记忆检索模型（支持 2D 立绘与 Live2D） |
| **`standard`** | Windows 独立显卡 / 需要 3D 舞台 | 最小档 + Windows 3D 舞台播放器 |
| **`full`** | 搭配包含额外语音权重的角色包 | 通用框架内容同 `standard`。加装角色包时一并启用对应高档资源 |

> 语音合成运行环境（CosyVoice 3 / GPT-SoVITS）及本地麦克风语音识别均为可选组件，可按需另行安装。

---

## 示范角色包

[YTavern 示范角色包 · 泠鸢yousa](https://github.com/HecO-J/YTavern-Lengyuan)由粉丝制作，提供角色档案、世界书、记忆、Live2D、3D 衣装与音色权重。安装步骤见[加装指南](docs/install.md#安装示范角色包)。

## 文档索引

- **自建角色**　[内置技能与练习导航](.agents/skills/README.md) · [从资料还原角色](.agents/skills/recreate-character/SKILL.md) · [角色包制作](.agents/skills/create-character-pack/SKILL.md)
- **进阶参考**　[详细安装与离线部署](docs/install.md) · [记忆管理说明](docs/memory-library.md) · [上下文工作台](docs/context-budget.md) · [常见问题与隐私边界](docs/faq.md)
- **版本变更**　[更新日志 (CHANGELOG.md)](CHANGELOG.md) · [开发与测试说明](AGENTS.md)

---

## 反馈与交流

- **报告问题 / 提出功能建议**　请前往 [Issues](https://github.com/HecO-J/YTavern/issues/new/choose) 选择对应表单提交，便于复现与跟进。
- **使用交流 / 分享角色与舞台**　欢迎前往 [Discussions](https://github.com/HecO-J/YTavern/discussions)。

---

## 致谢与许可

感谢以下开源项目的作者和贡献者。

### 设计参考与生态兼容

- [SillyTavern](https://github.com/SillyTavern/SillyTavern)　角色卡（CCv2、CCv3）与世界书格式兼容。
- [Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber)　实时语音交互与视觉功能设计参考。
- [LangCore Live2D Studio](https://github.com/Misakago/langcore-live2d-studio)　2D 角色动画制作流程参考。

### 基础框架与工具链

- **本地服务与界面**　[FastAPI](https://github.com/fastapi/fastapi)、[Preact](https://github.com/preactjs/preact)、[pywebview](https://github.com/r0x0r/pywebview)。
- **记忆检索与模型推理**　[BGE](https://huggingface.co/BAAI/bge-small-zh-v1.5)、[ONNX Runtime](https://github.com/microsoft/onnxruntime)、[PyTorch](https://github.com/pytorch/pytorch)。
- **语音合成与识别**　[CosyVoice](https://github.com/QwenAudio/CosyVoice)、[GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS)、[FunASR](https://github.com/modelscope/FunASR)。
- **音频处理与歌本制作**　[FFmpeg](https://ffmpeg.org/)、[python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator)、[Demucs](https://github.com/facebookresearch/demucs)、[Qwen3-ASR 与 Qwen3-ForcedAligner](https://github.com/QwenLM/Qwen3-ASR)。
- **2D 与 3D 舞台**　[psd2live](https://github.com/tsunehimatoi/psd2live)、[UniVRM](https://github.com/vrm-c/UniVRM)、[lilToon](https://github.com/lilxyzw/lilToon)、[uLipSync](https://github.com/hecomi/uLipSync)。
- **模型制作与转制**　[Blender](https://github.com/blender/blender)、[MMD Tools](https://github.com/MMD-Blender/blender_mmd_tools)。
- **移动端与远程连接**　[EasyTier](https://github.com/EasyTier/EasyTier)、[ZXing](https://github.com/zxing/zxing)。

部分组件仅在启用相应功能或制作素材时使用。主要组件的来源、署名及许可见[第三方组件说明](THIRD_PARTY_NOTICES.md)。

本项目自有代码采用 **[PolyForm Noncommercial 1.0.0](LICENSE)** 许可（Copyright © 2026 HecO-J），仅限非商业使用，禁止任何形式的商业盈利、收费服务或打包售卖。第三方模型、运行时及用户自行导入的素材均适用其原权利人许可。
