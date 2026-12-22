# YTavern

[框架源码](https://github.com/HecO-J/YTavern)

资产版本 v0.1.1　｜　网页组件 1.0.0　｜　API 1.5.0

YTavern 是一个通用 AI 角色陪伴框架。首次启动时只有 `_template` 模板角色。你可以添加多个角色，为每个角色配置独立的档案、世界设定、立绘、声音和 3D 衣装。网页和记忆检索运行在本机，对话使用你在设置中选择的模型服务。

[安装框架](#在-windows-上安装) · [安装示范角色包](#安装示范角色包) · [添加自己的角色](#添加自己的角色)

## v0.1.1 更新

已安装 v0.1.0 的用户可在本机「设置 → 关于」检查更新。更新前建议先创建数据库快照，另行备份个人资料。请保留依赖清单原有换行，使用 Git 克隆时设置 `-c core.autocrlf=false`。

- 在[记忆](docs/memory-library.md)里查找、修正、停用与恢复记忆，按事件日期浏览。聊天菜单可记下选中文段，并查询有凭据的长期记忆。
- 在[上下文工作台](docs/context-budget.md)试算本轮输入并调整记忆召回流程。自动整理使用配置的模型服务，可能产生费用。
- 首次安装可下载[当前版本源码](https://github.com/HecO-J/YTavern/archive/refs/tags/v0.1.1.zip)，按下方步骤安装。新版网页搭配原有的 BGE 和 Unity 资源，安装器会按清单获取和校验。

## 完全不懂代码？把下面这段话直接发给 AI 助手

> 请按照 `.agents/skills/setup-tavern/SKILL.md` 帮我检查这台电脑和本地资产包，按我选择的档位安装框架，打开模板角色，再告诉我去哪里填写对话模型密钥。

项目内置[五个 Agent 技能和两套离线练习](.agents/skills/README.md)。在 Codex、Claude Code 或 Antigravity 中打开解压后的项目根目录，直接阅读[安装与首次启动指南](.agents/skills/setup-tavern/SKILL.md)，无需全局安装技能。

## 选一档开始

| 想体验的功能 | 安装档位 | 模板框架使用的通用资产 |
| --- | --- | --- |
| 文字聊天、本地记忆、2D 立绘 | `minimal` | 2 包。`frontend_dist.zip` 提供网页，`embedding_bge_small_zh.zip` 提供 CPU 向量检索。 |
| 为自有角色增加 Windows 3D 舞台 | `standard` | 共 3 包。在最小档上增加 `stage_player_win64.zip`，再导入自己的衣装。 |

通用版兼容 `full` 命令，与 `standard` 安装相同的三包。语音运行环境、参考音和角色权重按需另备。资产标签用于匹配[通用资产清单](assets_manifest.json)中的文件名和 SHA256。网页组件和 API 独立编号。

## 在 Windows 上安装

使用 64 位 Python 3.11，在含有 `start.bat` 的目录打开 PowerShell。先查看环境、角色和发行包状态。

```powershell
python tools/setup_tavern.py --check --json
```

下文以 `minimal` 为例。需要 Windows 3D 播放器时，将安装和清点命令中的 `minimal` 换成 `standard` 或 `full`。

### 在线安装

安装器从 GitHub Release 下载所选档位的资源包，核对 SHA256，并通过 pip 安装 Python 依赖。安装成功后直接跳到[启动与连接模型](#启动与连接模型)。

```powershell
python tools/setup_tavern.py --profile minimal
```

### 本地安装

准备 [v0.1.1 网页](https://github.com/HecO-J/YTavern/releases/tag/v0.1.1)及 [v0.1.0 的 BGE 和可选 Unity 播放器](https://github.com/HecO-J/YTavern/releases/tag/v0.1.0)，将所选档位的 ZIP 原样放到框架根目录下的 `release-assets/`。如果允许从 PyPI 获取 Python 依赖，执行这一条命令即可安装。

```powershell
python tools/setup_tavern.py --profile minimal --local-dir ".\release-assets" --pip-index https://pypi.org/simple
```

**全程离线**时，另需准备与 Windows 64 位 Python 3.11 匹配的核心依赖及其全部间接依赖，放在 `release-assets/wheels/`。先清点并查看磁盘需求，另为 Python 环境和升级备份预留空间。

```powershell
python tools/setup_tavern.py --verify-offline --profile minimal --local-dir ".\release-assets"
```

如果拿到的离线整包已经有 `release-assets/`，保留原目录结构。有 `wheels-sha256.txt` 时，清点和安装会逐个核对依赖文件。缺失、多余或内容发生变化时，请重新取得同版文件。缺少校验表时 `verified_wheels` 为 0，只能确认部分依赖名。请单独核实来源，清点通过后再安装。

```powershell
python tools/setup_tavern.py --profile minimal --local-dir ".\release-assets"
```

### 启动与连接模型

安装完成后启动文字模式并检查健康状态。

```powershell
.\start.bat --browser --engine none
if ($LASTEXITCODE) { throw '酒馆启动失败，请先检查上面的诊断信息' }
Invoke-RestMethod 'http://127.0.0.1:18790/api/health' | Select-Object status, active_character_id, embedding_ready
```

首次启动应显示 `ok` 和 `_template`。点击「接入模型」或进入「设置 → 对话模型」，选择服务商，核对接口地址并按需填写 API 密钥，点「保存设置」。没有可选模型时点「获取模型」或手动添加。点「测试连接」会向服务商发出一次请求，可能产生费用。成功后如看到「用此模型对话」，点击它，再点「完成」回到聊天页。

以后可以双击 `start.bat`。如需独立的 Windows 启动器，在 PowerShell 中运行 `.\tools\build_desktop_launcher.ps1` 生成 `YTavern.exe`。源码包只包含启动器源码和构建脚本。

## 安装示范角色包

[官方示范角色包](https://github.com/HecO-J/YTavern-Lengyuan)

示范角色包可选。先安装上面的通用框架，再从示范仓取得 v0.1.0 角色包源码，解压到与框架目录并列的 `demo-pack`。确认直接打开该目录就能看到 `characters/` 和 `assets_manifest.json`。在框架根目录运行以下命令。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 tools/setup_tavern.py --install-pack "..\demo-pack" --profile minimal
```

需要更多资源时，按示范仓说明选择 `standard` 或 `full`，同时安装对应档位的通用框架。离线加装时，在命令末尾加 `--local-dir "..\demo-zips"`，指向存放同版角色资源 ZIP 的目录。安装后重新启动 YTavern，在「设置 → 角色档案」切换角色。

## 添加自己的角色

可把这段话交给项目里的 AI 助手。Codex 也可以直接用 `$recreate-character`。

> 请按 `.agents/skills/recreate-character/SKILL.md` 用 YTavern 还原我喜欢的角色。先读我的材料，核对版本和允许的用途，制作独立文字角色。验证记忆的直接命中、换问法和无关问题，测试没见过的多轮场景。声音、Live2D 或 3D 按我的选择加入。交付能使用的成品、实测结果、未测项和恢复方法。

[完整流程](.agents/skills/recreate-character/SKILL.md) · [找素材](.agents/skills/recreate-character/references/sources.md) · [建包练习](.agents/skills/recreate-character/references/workshop.md) · [人设与记忆](.agents/skills/recreate-character/references/memory.md) · [参考音与切片](.agents/skills/recreate-character/references/voice.md) · [立绘和动态模型](.agents/skills/recreate-character/references/visuals.md) · [实装验收](.agents/skills/recreate-character/references/evaluation.md)

安装最小档后可离线试做一位原创电台剪辑师。下面的命令在新目录里生成示例并核对六个场景，不切换当前角色，不需要对话密钥。

```powershell
$demo = Join-Path ([IO.Path]::GetTempPath()) ('yt-demo-' + [guid]::NewGuid().ToString('N'))
& .\.venv\Scripts\python.exe -B -X utf8 -m tools.character_lab demo --work $demo --hybrid
```

已有角色设定时看[角色包制作指南](.agents/skills/create-character-pack/SKILL.md)。安装后在「设置 → 角色档案」切换角色。

给角色换装时阅读 [3D 衣装导入与热调](.agents/skills/import-3d-outfit/SKILL.md)。准备好授权语料后，可以按 [CosyVoice 3 音色训练指南](.agents/skills/cosyvoice3-lora-training/SKILL.md) 制作音色。

开发与验证命令见 [AGENTS.md](AGENTS.md)。框架代码适用 [MIT 许可证](LICENSE)。第三方模型、运行时与自行添加的素材各自适用原发布者的许可。详见[第三方组件与署名](THIRD_PARTY_NOTICES.md)。

再次分发前，用 `python tools/release_rights.py --init output/release-rights.local.json` 建立内部核准表。分发离线依赖时加 `--wheels-dir release-assets/wheels`。记录来源、版本、权利人、许可证、书面依据、分发范围、署名要求、复核人和日期。经授权人员逐件签核后将 `approved` 设为 `true`，把命令中的 `--init` 改为 `--check` 检查覆盖范围。权限记录请保密。未核准的文件暂缓分发。

默认忽略本地资料目录和模板之外的自建角色。把个人资料放在仓库外或 `user_data/`。自定义目录在仓库内时，请先把它写入 `.gitignore`。

