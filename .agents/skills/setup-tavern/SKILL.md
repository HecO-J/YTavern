---
name: setup-tavern
description: 安装或升级 YTavern，排查发行包、Python 环境或启动问题，并引导用户第一次连接对话模型。
---

# 安装与首次启动

## 零前置拉取与路径对齐

1. 检查当前目录是否同时包含 `start.bat`、`assets_manifest.json` 和 `tools/setup_tavern.py`。已找到安装目录时直接进入。用户只要求体检或排障时，先定位已有目录，不要另装一份。
2. 首次安装还没有源码时，先向用户确认安装位置。若未指定，用 `Get-PSDrive -PSProvider FileSystem` 查看剩余空间，优先推荐有足够空间、可写的非 C 盘目录。说明还需为 Python 环境、角色素材和备份留出空间。已确认的路径无需重复询问。
3. 确认后，从[最新正式版](https://github.com/HecO-J/YTavern/releases/latest)下载 Source code (zip)，解压到新目录，进入直接含有上述三个文件的那一层。也可以在目标位置的上一级执行下方命令取得主分支。将 `YTavern` 换成确认的文件夹名。若目标已有其他文件，先核对，避免覆盖。Git 参数用于保留依赖文件的原始换行，便于日后在软件内升级。

```powershell
git clone -c core.autocrlf=false https://github.com/HecO-J/YTavern.git YTavern
Set-Location -LiteralPath .\YTavern
```

下文在框架根目录使用 Windows PowerShell 和 64 位 Python 3.11。需要手动升级或迁移时先读[从旧版升级](../../../docs/install.md#从旧版升级)，核对实际资料目录和备份，保留旧安装。

## AI 操作红线

助手可代做环境体检、目录建议、档位选择、创建虚拟环境、安装已选资源和校验文件。遇到下列情况必须暂停，说明影响并引导用户亲自确认。

- **填写 API 密钥**时，由用户在本机网页亲自输入并保存。不要索要、读取或代填密钥。
- **可能产生费用的模型测试**，包括两种「测试连接」和发送试聊消息，由用户确认费用后亲自操作。在此之前只验证本地服务。需要估算用量时可用[上下文工作台](../../../docs/context-budget.md)离线试算，不请求模型，不产生 API 费用。
- **覆盖、删除或改动已有用户资料**前，列明受影响的资料、备份和恢复方法，等用户确认。不要自行清空目录、还原快照或绕过文件冲突检查。

## 先做只读体检

```powershell
$bootstrap = '.\.runtime\python311\python.exe'
if (-not (Test-Path -LiteralPath $bootstrap)) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $bootstrap = & py.exe -3.11 -c "import sys; print(sys.executable)"
    } else {
        $bootstrap = & python.exe -c "import sys; print(sys.executable)"
    }
}
if (-not $bootstrap) { throw '请先准备 Windows 64 位 Python 3.11' }
& $bootstrap -B -c "import sys, struct; print(sys.version.split()[0], struct.calcsize('P') * 8)"
& $bootstrap -B -X utf8 tools/setup_tavern.py --check --json
```

确认解释器显示 `3.11.x 64`。查看 `python_version`、`gpu`、`venv_ready`、`issues`、`bundles` 和 `packs`。用户只要体检时，报告缺件和可用功能即可。遇到端口占用、虚拟环境损坏或显存问题时看[常见问题](../../../docs/faq.md)。

## 角色方案对齐

首次安装时，在体检后说明本机可用的功能，把尚未确定的档位和角色方案一起问清。已选定的方案直接沿用。

1. **只用默认模板**。保留可编辑的 `_template`，不下载角色素材。
2. **同时加装示范角色包**。从[主仓首页的示范角色包](../../../README.md#示范角色包)链接进入示范仓，核对素材使用说明。下载角色仓库源码，与框架目录并列放置，按下方「加装外部角色包」执行。
3. **稍后自建角色**。先完成模板安装，后续按 [recreate-character](../recreate-character/SKILL.md) 从用户提供的资料制作。

如果用户不熟悉档位或委托助手决定，优先保证稳定。无独显、显存无法确认或可用显存不足时选 `minimal`。需要 3D 且首张 NVIDIA 显卡达到自动高清档（`gpu.total_mib` 至少 6000、`gpu.free_mib` 至少 3500）时推荐 `standard`。这是保守建议，用户可稍后升档。说明选择理由，按用户授权继续安装。若连角色方案也交由助手选择，默认用模板。

- `minimal` 安装网页、CPU 记忆模型和清单中属于最小档的角色素材，适合文字对话、2D 立绘和 Live2D。
- `standard` 加上清单中的 Windows 3D 舞台和角色配套素材。
- `full` 再加入清单中的额外语音权重。模板框架只发行通用素材，`full` 与 `standard` 安装相同的三包。

## 按选择安装

检查 `assets_manifest.json` 中对应包的 `filename`、`urls` 和 `sha256`。下载地址已发布时，在命令中使用选定的档位。

```powershell
& $bootstrap -B -X utf8 tools/setup_tavern.py --profile minimal
```

若地址为空或仍含 `<owner>`，向发布者索取同版 ZIP 和离线依赖。原样保留 ZIP，放在 `release-assets\` 下。将兼容当前 Windows 和 Python 的核心 wheel 及全部间接依赖放在 `release-assets\wheels\`。全离线时先清点 ZIP、核心依赖名和磁盘空间。清点不会安装或联网，间接依赖和版本兼容性由后续安装验证。

```powershell
& $bootstrap -B -X utf8 tools/setup_tavern.py --verify-offline --profile minimal --local-dir ".\release-assets"
```

清点通过后运行下方安装命令。随包附有校验表的全离线安装会忽略系统 pip 配置、额外的 `PIP_FIND_LINKS` 和下载缓存。没有校验表的自备材料可沿用本地 `PIP_FIND_LINKS`。如果只有 ZIP 且用户允许联网安装 Python 依赖，可跳过离线清点，在下方安装命令末尾追加 `--pip-index https://pypi.org/simple`。

```powershell
& $bootstrap -B -X utf8 tools/setup_tavern.py --profile minimal --local-dir ".\release-assets"
```

安装器校验 ZIP 和已安装文件。如果发行目录有 `wheels-sha256.txt`，清点和安装都会在创建 Python 环境前核对所列 wheel 及其 SHA256。缺少、多出、重复、目录越界或散列不同，均先停下，重新取得原版依赖。没有这份表时只做基础清点，`verified_wheels` 为 0。核对随包清单不能证明发布者身份。下载中断可用原命令续传。遇到清单冲突时保留已有文件，对照 `changed_files` 说明具体哪个文件需要处理。

**用户需要的可选功能**可以另装。CosyVoice 3 用 `& $bootstrap -B -X utf8 tools/setup_tavern.py --install-cosyvoice3` 准备独立运行时和底模。GPT-SoVITS 用 `--gsv-root "已有整合包的根目录"` 绑定本机整合包。麦克风转文字用 `--install-asr` 安装 CPU 识别依赖和模型。离线模式下，CosyVoice 3 运行时和语音识别模型需已到位，安装器会校验。装好后再跑一次体检，确认 `venv_ready` 和选定包的 `installed` 均为真，并检查所选可选功能的状态。

读 `--check --json` 的 `tts_engines.gsv` 时分开看两个字段。`weights_available` 表示当前角色的两份权重均有非空文件，`installed` 表示整合包的运行文件已齐。只有权重时在「语音朗读」会显示「待关联」，此时查引擎路径。只有引擎时先查当前角色 ID、声明的文件名和对应目录。两项都真后再用一条新短句实际合成，确认加载、发音和播放，缓存的旧录音不算。

## 加装外部角色包

先装好相应档位的通用框架，退出正在运行的酒馆。只从信任的发布者取得角色仓库，解压后找到同时含有 `assets_manifest.json` 和 `characters/<角色 ID>/pack.json` 的目录。下面假设它与酒馆目录同级，名为 `demo-pack`。在酒馆根目录执行以下命令。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 tools/setup_tavern.py --install-pack "..\demo-pack" --profile minimal
```

默认档位是 `minimal`。也可选 `standard` 或 `full`，较高档包含较低档的资源。安装器只读取这一个角色的声明文件和专属 ZIP，不重复安装通用资源与 Python 依赖。若有同版 ZIP，原名放在同一目录，即可离线加装，无需 wheel。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 tools/setup_tavern.py --install-pack "..\demo-pack" --profile full --local-dir "..\demo-zips"
```

中断后用原命令重试。同版补齐资源时可以直接提高档位。出现同名用户角色、已有私人资料与新角色 ID 冲突、文件内容不同或 SHA256 不符时，保留现场，核对来源、角色 ID 和版本。不要删除用户资料来绕过检查。安装成功后，运行 `--check --json` 查看 `packs` 列表。重启酒馆，在「设置 → 角色档案 → 当前角色包」选择新角色。

## 打开网页并验证

```powershell
.\start.bat --browser
if ($LASTEXITCODE) { throw '酒馆启动失败，请先检查上面的诊断信息' }
Invoke-RestMethod 'http://127.0.0.1:18790/api/health' | Select-Object status, active_character_id, embedding_ready, stage_player_ready, tts_ready, asr_ready
```

首次验收加 `--browser`，等服务就绪再读健康接口。日常双击 `start.bat`，装有桌面依赖时会打开桌面窗口，否则使用浏览器。`status` 应为 `ok`，`active_character_id` 应是体检报告中启用的角色。安装向量模型后检查 `embedding_ready`。标准档和完整档另查 `stage_player_ready`。如果默认端口已被其他程序占用，可指定空闲端口，如 `.\start.bat --browser --port 18791`，并同步改用对应的健康接口地址。

引导用户点击首次启动的「接入模型」或打开「设置 → 对话模型」。

1. 选择已有服务，或在「添加服务」中按「国内主流」「海外主流」「聚合与本地」「自定义网关」选择模板。先启动所需的本地服务。按服务商说明核对地址和接口类型（OpenAI 兼容、OpenAI Responses API、Anthropic 或 Gemini）。自定义网关可选上游支持的「厂商方言」，不确定时保留「标准兼容」。
2. 由用户在本机网页按需亲自填写 API 密钥并点「保存设置」。没有可选模型时点「获取模型」或手动添加模型 ID。
3. 说明「快速测连」会关闭可关闭的思考，仅验证连通性。「按当前配置实测」会带上已保存的思考设置。两者都发送简短请求，可能产生费用。实际聊天耗时会随思考深度和输入长度变化。由用户确认费用后亲自点「测试连接」。
4. 成功后如看到「用此模型对话」，点击它，再点「完成」。如需试聊，由用户自行发送一条短消息。排队时可以等候或停止。以后可在输入区点模型名，仅切换本会话或设置全局默认。

启用语音合成时到「设置 → 语音朗读」核对自动选择的引擎并试听。若用户尚未配置模型，分别报告已验证的本地启动状态和待完成的模型连接。
