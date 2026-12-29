# YTavern 安装与升级

资产版本 v0.2.0　｜　网页组件 1.0.0　｜　API 1.5.0

第一次安装，请先[准备源码与 Python](#准备源码与-python)，再按网络条件选择一种方式。已安装的用户请直接看[从旧版升级](#从旧版升级)。

| 已有材料 | 安装方式 |
| --- | --- |
| 只有框架源码，可以联网 | [在线安装](#在线安装) |
| 已有资源 ZIP，可以联网安装 Python 依赖 | [本地 ZIP 安装](#本地-zip-安装) |
| 已有资源 ZIP 和全部 Python 依赖，安装时不联网 | [全程离线安装](#全程离线安装) |

## 准备源码与 Python

1. 在 Windows 64 位系统上准备 **64 位 Python 3.11**。选择可写、空间充足的目录，给解压文件、Python 环境和升级备份留出空间。
2. 在[最新正式版](https://github.com/HecO-J/YTavern/releases/latest)的 Assets 中下载 **Source code (zip)**，解压到新文件夹。首次安装不要解压 `ytavern-update.zip`，那是软件内更新用的附件。
3. 打开同时含有 `start.bat`、`assets_manifest.json` 和 `tools/` 的文件夹。以下命令都在这里用 PowerShell 执行。

也可用 Git 取得主分支。在安装目录的上一级执行以下命令，目标文件夹应为空或尚未创建。主分支可能有尚未发布的改动，想安装稳定版可用上面的源码 ZIP。

```powershell
git clone -c core.autocrlf=false https://github.com/HecO-J/YTavern.git YTavern
Set-Location -LiteralPath .\YTavern
```

保留原始换行很重要。软件内更新会逐字节比对根目录和 `tools/voice/` 中的 `requirements-*.txt`。即使只改了换行，更新器也会提示手动升级。上面的参数只影响此次克隆的仓库。

检查 Python 版本、位数和安装状态。

```powershell
python -c "import sys, struct; print(sys.version.split()[0], struct.calcsize('P') * 8)"
python tools/setup_tavern.py --check --json
```

第一条应显示 `3.11.x 64`。若 `python` 指向其他版本，后续命令开头可换成已安装的 `py -3.11`，或发行目录已有的 `.\.runtime\python311\python.exe`。第二条只检查环境。新装前 `venv_ready` 和部分 `installed` 为 `false` 属于正常情况。若 `issues` 提示已有环境损坏，先看[常见问题](faq.md)。

## 选择档位

| 档位 | 需要的通用资源 | 用途 |
| --- | --- | --- |
| `minimal` | `frontend_dist.zip`、`embedding_bge_small_zh.zip` | 网页与 CPU 记忆检索，可使用立绘和 Live2D |
| `standard` | 上述两包加 `stage_player_win64.zip` | 需要 Windows 3D 舞台，另备角色衣装 |
| `full` | 与 `standard` 相同 | 加装角色包时可选择该包提供的额外资源 |

首次体验可选 `minimal`，无需安装 Node.js。想升档时，在下面的清点和安装命令中将 `minimal` 换成相应档位。角色素材和语音运行环境按需另装。

### 在线安装

```powershell
python tools/setup_tavern.py --profile minimal
```

安装器按[资源清单](../assets_manifest.json)下载 ZIP、核对 SHA256，在项目的 `.venv/` 中安装依赖。若清单中没有可用下载地址，请向发布者索取配套文件，改用本地安装。完成后可直接[启动与连接模型](#启动与连接模型)。

### 本地 ZIP 安装

按清单的 `tag`、`filename` 和 `sha256` 从[发布页](https://github.com/HecO-J/YTavern/releases)取得同版资源。网页组件与 API 各自编号，配套文件以清单为准。将所选档位的 ZIP 原名放入框架目录下的 `release-assets/`，保留压缩格式。若可以从 PyPI 安装 Python 依赖，执行以下命令。

```powershell
python tools/setup_tavern.py --profile minimal --local-dir ".\release-assets" --pip-index https://pypi.org/simple
```

### 全程离线安装

已有离线整包时保留原目录结构。自行准备时，除上述 ZIP 外，还需将适配 Windows 64 位 Python 3.11 的全部核心依赖及间接依赖放入 `release-assets/wheels/`。可以在另一台系统和 Python 版本相同的联网电脑上，用同版源码准备这些文件。

```powershell
python -m pip wheel -r requirements-core.txt --wheel-dir ".\release-assets\wheels"
```

将材料复制到离线电脑，在框架目录执行清点。这一步不联网、不安装，会核对 ZIP 的 SHA256 和文件列表，检查核心依赖名称、wheel 可读性与磁盘空间。

```powershell
python tools/setup_tavern.py --verify-offline --profile minimal --local-dir ".\release-assets"
```

- 随包提供 `release-assets/wheels-sha256.txt` 时，清点和安装都会逐一核对 wheel。文件缺失、多出、重复登记、路径无效或摘要不符时，请重新取得配套文件，保留校验表。
- 没有校验表时，清点命令加 `--json` 可看到 `verified_wheels` 为 0。请单独确认来源。即使有校验表，文件一致也无法证明发布者身份。
- 清点通过后，执行下面的离线安装命令。依赖版本是否兼容、间接依赖是否齐全，要通过实际安装确认。带校验表的离线安装会忽略系统 pip 配置、额外的 `PIP_FIND_LINKS` 和下载缓存。没有校验表时请先确认 pip 没有指向网络的额外来源。

```powershell
python tools/setup_tavern.py --profile minimal --local-dir ".\release-assets"
```

全程离线指安装过程。之后使用在线对话模型仍需联网。

## 启动与连接模型

安装后再次执行 `python tools/setup_tavern.py --check --json`，确认 `venv_ready` 和所选档位各包的 `installed` 均为 `true`。首次可用浏览器打开文字模式。

如果你从源码构建网页，或沿用已有的 GPT-SoVITS 整合包，发行包清单与本机文件名、存放位置可能不同。体检还会单独报告以下结果。

- `frontend_ready` 检查当前网页入口和直接引用的脚本、预加载模块与样式文件是否齐全。它不替代发行包的文件校验。
- `asr_ready` 同时检查识别环境和本地模型。`asr_runtime` 为 `gsv` 时，识别使用 GPT-SoVITS 自带的 Python，此时 `dependencies.asr.ready` 可以为 `false`。
- 使用外部 GPT-SoVITS 目录时，分别看 `tts_engines.gsv.installed` 和 `tts_engines.gsv.weights_available`，确认引擎文件和当前角色的权重均可用。

```powershell
.\start.bat --browser --engine none
if ($LASTEXITCODE) { throw '启动失败，请检查上方提示' }
Invoke-RestMethod 'http://127.0.0.1:18790/api/health' | Select-Object status, active_character_id, embedding_ready, stage_player_ready
```

全新框架应返回 `ok`、`_template` 和 `embedding_ready=True`。装了 3D 播放器还应看到 `stage_player_ready=True`。端口被占用时见[常见问题](faq.md)。

点击「接入模型」或打开「设置 → 对话模型」，按以下步骤连接。

1. 选择已有服务，或在「添加服务」中按「国内主流」「海外主流」「聚合与本地」「自定义网关」查找模板。本地模型需先启动服务。
2. 核对接口地址和类型。按服务商说明选择 OpenAI 兼容、OpenAI Responses API（界面显示「OpenAI Responses」）、Anthropic 或 Gemini。自定义网关可选「厂商方言」，让酒馆按上游要求发送思考等参数。不确定时保留「标准兼容」。
3. **在本机网页亲自填写所需的 API 密钥**，点「保存设置」。无需密钥的本地服务可留空。没有可选模型时，点「获取模型」或手动添加模型 ID。
4. **两种测连都会发送简短请求，可能产生费用。请先确认计费方式，再亲自点「测试连接」。** 首次可选「快速测连」，会关闭模型允许关闭的思考，只检查能否接通。要验证思考设置，选「按当前配置实测」。实际聊天耗时还会随思考深度和输入长度变化。
5. 成功后如看到「用此模型对话」，点击它，再点「完成」。以后点聊天输入区的模型名，可选「仅本会话切换」或「设为全局默认」。

只想估算一轮用量时，可用[上下文工作台](context-budget.md)离线试算。试算不调用模型，不产生 API 费用。

## 桌面启动器与可选功能

日常双击 `start.bat` 即可打开酒馆。需要桌面窗口和托盘时，可在联网环境安装桌面依赖。若希望双击 `YTavern.exe` 启动，再运行第二条命令生成图标启动器。源码只附构建脚本与启动器源码，生成的程序应与 `start.bat` 放在一起。

```powershell
python tools/setup_tavern.py --install-desktop
.\tools\build_desktop_launcher.ps1
```

未安装桌面依赖时，启动器会使用浏览器。上面的 `--engine none` 会在启动新服务时关闭朗读。准备好语音后，退出该服务，再正常启动。

| 需要的功能 | 按需执行的命令 |
| --- | --- |
| CosyVoice 3 独立运行环境和底模 | `python tools/setup_tavern.py --install-cosyvoice3` |
| 关联已有 GPT-SoVITS 整合包 | `python tools/setup_tavern.py --gsv-root "已有整合包的根目录"` |
| 本机麦克风转文字 | `python tools/setup_tavern.py --install-asr` |

请将整合包路径替换为实际目录。离线加装桌面或识别依赖时还需提供对应的 wheel。指定 `--local-dir` 时，CosyVoice 3 运行环境和语音识别模型须已备好，安装器只校验这些资源。角色参考音及专用权重按角色包说明准备。

## 安装示范角色包

1. 先装好对应档位的通用框架。从[主仓首页的示范角色包](../README.md#示范角色包)进入示范仓，阅读素材使用说明并下载角色包源码。
2. 将它解压到与框架并列的 `demo-pack` 文件夹，打开后应直接看到 `characters/` 和 `assets_manifest.json`。如果保留了其他文件夹名，请相应替换下方路径。
3. 退出运行中的酒馆，在框架根目录执行以下命令。加装时使用与框架相同的档位。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 tools/setup_tavern.py --install-pack "..\demo-pack" --profile minimal
```

离线加装时，将角色仓库中对应档位的 ZIP 原样放到与框架并列的 `demo-zips`，改用下面这条命令。无需重复准备框架 ZIP 和 Python 依赖。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 tools/setup_tavern.py --install-pack "..\demo-pack" --profile minimal --local-dir "..\demo-zips"
```

安装后重启，在「设置 → 角色档案 → 当前角色包」切换。加装同一版的更多资源时可提高档位。若遇到同名角色或文件冲突，保留原文件，先核对来源、版本和角色 ID。

## 制作自己的角色

已有设定时看[角色包制作指南](../.agents/skills/create-character-pack/SKILL.md)。从资料还原角色可按[完整流程](../.agents/skills/recreate-character/SKILL.md)准备，另有 [3D 衣装](../.agents/skills/import-3d-outfit/SKILL.md)和[音色训练](../.agents/skills/cosyvoice3-lora-training/SKILL.md)指南。

安装最小档后，可以离线试做一位原创电台剪辑师。命令会在新的临时目录生成示例并核对六个场景，保留当前角色，无需对话密钥。

```powershell
$demo = Join-Path ([IO.Path]::GetTempPath()) ('yt-demo-' + [guid]::NewGuid().ToString('N'))
& .\.venv\Scripts\python.exe -B -X utf8 -m tools.character_lab demo --work $demo --hybrid
```

## 从旧版升级

**升级前先备份。** 在本机「设置 → 记忆」找到「数据库快照」，点击「创建今日快照」。快照包含所有角色的数据库记录。请另行备份实际资料目录（默认是 `user_data/`）、自建角色及配套素材。完整复制前请退出酒馆。若设置了 `YTAVERN_USER_DATA`，请核对它指向的目录。备份可能包含密钥，请妥善保管。

### 软件内更新

从正式版 v0.1.0 至 v0.1.4 升级时，若依赖清单与发行版一致，可在本机操作。

1. 重新打开酒馆，在「设置 → 关于」选择稳定版，点击「检查更新」，阅读发布说明。
2. 要在软件内下载，请开启「空闲时自动更新」，等对话、朗读和后台整理结束。该选项与「启动时自动检查更新」默认都关闭。
3. 下载校验完成后，保存手头工作，点击「立即重启应用更新」。重启后核对版本、当前角色、对话和记忆。如只想更新这一次，可关闭自动更新。

旧版更新器只更新发行清单和允许替换的程序、网页等运行文件。个人资料、角色包、模型及 Python 依赖保留原样。`LICENSE`、`README.md`、`.agents/` 和 `docs/` 不会随软件内更新同步。请到[项目仓库](https://github.com/HecO-J/YTavern)查看新版许可和指南，或下载完整源码。

### 手动升级与迁移

若提示依赖不同、需手动更新，或旧版资源地址已失效，请按发布说明取得新版本完整源码与配套资源。保留旧目录，在新的空目录重新安装。先补齐原来使用的角色包和自建素材，再在两边服务都已退出的情况下，将备份的资料副本放到新安装的空资料目录。不要让新旧服务同时写同一份资料，也不要把旧的 `.venv/`、网页或依赖清单复制到新版。

自定义资料目录可用 `YTAVERN_USER_DATA` 指向独立的迁移副本。相对路径以安装目录为起点。若同时设置了旧变量 `YOUSATAVERN_USER_DATA`，会优先使用旧路径。迁移前请核对两项设置，避免写入旧资料目录。核对角色、聊天记录、记忆、附件和设置均可用后，再决定如何处理旧目录。更新失败时先保留备份和错误提示，参见[更新与回滚说明](update-package.md)。

## 再次分发前

核对[代码许可](../LICENSE)、[第三方组件与署名](../THIRD_PARTY_NOTICES.md)及所用素材的许可。发布者可运行 `python tools/release_rights.py --init output/release-rights.local.json` 生成内部核准表。附带离线依赖时加 `--wheels-dir release-assets/wheels`。请有权限的人员逐项核对来源、版本、权利人、许可、分发范围、署名和依据，记录复核人、日期及核准结果。再把命令中的 `--init` 换成 `--check` 检查覆盖范围与文件摘要。保密材料、核准表和未经核准的文件均不随包发布。
