# YTavern 框架开发指南

`backend/` 提供本地 HTTP API，`frontend/` 包含 Preact 源码，`stage/unity_player/` 是 Unity 工程。先检查[模板角色清单](characters/_template/pack.json)，从角色包读取文案、立绘、语音和衣装路径。用户自己的角色、设置与聊天记录存于 `user_data/`。发布包清单见 [assets_manifest.json](assets_manifest.json)。

## 按任务选指南

不确定如何开始时读[内置技能与离线练习](.agents/skills/README.md)。技能与本版工具配套，直接从当前项目读取。

| 接到的任务 | 打开的指南 |
| --- | --- |
| 安装、升级、排查启动或连接模型 | [安装与首次启动](.agents/skills/setup-tavern/SKILL.md) |
| 从资料还原角色、提炼记忆、对照验收和修正 | [还原角色](.agents/skills/recreate-character/SKILL.md) |
| 新建角色、编写世界设定或检查角色切换 | [角色包制作](.agents/skills/create-character-pack/SKILL.md) |
| 训练或试听一对 CosyVoice 3 LoRA | [音色训练](.agents/skills/cosyvoice3-lora-training/SKILL.md) |
| 导入 VRM 或 PMX 衣装、预览与热调 | [3D 衣装导入](.agents/skills/import-3d-outfit/SKILL.md) |

## 开发时验证

先按 [README.md](README.md) 安装所需档位。在新的 Windows PowerShell 窗口进入框架根目录，为本次测试使用独立的临时用户目录，再执行舞台 Python 测试。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$env:YTAVERN_USER_DATA = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
Remove-Item Env:YOUSATAVERN_USER_DATA -ErrorAction SilentlyContinue
python tools/setup_tavern.py --check --json
& .\.venv\Scripts\python.exe -B -m unittest discover -s tools/stage -p 'test_*.py' -v
& .\.venv\Scripts\python.exe -B -m unittest -v tools.test_character_lab
```

修改界面前阅读 [前端设计约定](DESIGN.md)。用可直接导入 `.ts` 的 Node.js 安装开发依赖、构建和验证角色切换。

```powershell
npm.cmd ci --prefix frontend
npm.cmd run build --prefix frontend
node --test frontend/tests/character-workspace.test.mjs
```

修改舞台时，保留现有表情曲线、触摸反馈与音效行为。安装 Chrome 后，从框架根目录运行 QOI 解码、适配器与触摸回归。

```powershell
npm.cmd install --prefix .runtime/web-preview-qa --no-save playwright-core
node --test tools/stage/test_qoi_decoder.mjs
node --test tools/stage/test_unity_stage_adapter.mjs
node --test tools/stage/test_warudo_pointer.mjs
```
