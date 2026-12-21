---
name: create-character-pack
description: 在 YTavern 里把确定的设定制作成新角色包，填写清单、角色卡、世界书、立绘和参考音。用于新建、导入卡片、检查角色切换与资料路径。
---

# 创建独立角色包

已有 JSON 或 PNG 角色卡时，在隔离资料中导入为新角色，检查卡内世界书和附加指令。选择替换当前角色卡会沿用当前的对话、记忆和世界设定。想从台词、回放或原始材料提炼人设，先用[还原角色](../recreate-character/SKILL.md)。

## 选新 ID 并创建草稿

从已安装 YTavern 的根目录打开 PowerShell。下列示例把草稿放在个人目录，保留现有包。`profile` 与启动器使用相同的资料目录解析规则。切换过终端或自定义目录时，先比对运行实例的实际资料路径。

```powershell
$py = '.\.venv\Scripts\python.exe'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$id = 'my_character'
$dataDir = (& $py -B -X utf8 -m tools.character_lab profile | ConvertFrom-Json).user_data
if ($LASTEXITCODE -or -not $dataDir) { throw '无法确认用户资料目录' }
$roles = Join-Path $dataDir 'characters'
$packDir = Join-Path $roles $id
if ((Test-Path -LiteralPath $packDir) -or (Test-Path -LiteralPath ".\characters\$id")) {
    throw '角色 ID 已被使用，请换一个 ID'
}
$private = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'YTavern-Workshop'
$work = Join-Path $private $id
$role = Join-Path $work "role\$id"
& $py -B -X utf8 -m tools.character_lab init --work $work --id $id --name '小星'
if ($LASTEXITCODE) { throw '检查 ID 和草稿目录，已有草稿不必再次初始化' }
```

## 编辑草稿

在 `$role` 里编辑 UTF-8 JSON。`init` 已写入匹配的 ID 并清空示例世界书。改 `$work` 下的素材台账时，每行写一个独立 JSON 对象。完整可运行的练习见[工坊操作册](../recreate-character/references/workshop.md)。

| 文件 | 要填的内容 |
| --- | --- |
| `pack.json` | 保留与目录一致的 `id` 和应用名 YTavern。填写 `display_name`、`character_nickname`、`default_user_name`、`audition_sample_text`、`quick_replies`。保留 `is_default_pack=false` 和 `legacy_data_fallback=false` |
| `card.json` | 至少填写 `data.name`、`description`、`first_mes`。再写 `personality`、`scenario`、`mes_example`。对话宏用 `{{user}}` 和 `{{char}}` |
| `world_info.json` | 每条有唯一 `uid`、`comment`，用 `keys`、`content`、`enabled` 控制触发与正文。常识少时保留空数组即可 |
| `themes/` | 无自制图片时保留原模板。另加 PNG 或 WebP 后，同时改 `cover_image`、`cutout_image` 和主题清单的 `/assets/pack/themes/…`，登记 `assets.jsonl`。见[形象](../recreate-character/references/visuals.md) |
| `emotions/emotion_presets.json` | 文字模式保留空参考。配音时填写 `ref_wav_rel` 和同条音频的 `ref_text`，让 `default_emotion`、`anchor_id` 指向已有预设。见[参考音](../recreate-character/references/voice.md) |

写一条能证实新角色描述进入提示词的测试。例如在 `data.description` 写入“我叫小星，在北岸看守灯塔。”，然后把下列内容存到 `$work\checks.jsonl`。加入记忆后按实际预期调整。

```jsonl
{"id":"identity","ask":"你平常在哪儿工作？","contains":["北岸看守灯塔"],"world":[],"seeds":[]}
```

## 检查与安装

```powershell
& $py -B -X utf8 -m tools.character_lab check --work $work
if ($LASTEXITCODE) { throw '按工坊输出修订草稿' }
& $py -B -X utf8 -m tools.character_lab install --work $work
if ($LASTEXITCODE) { throw '未安装，请核对资料目录、已有角色、覆盖文件和测试结果' }
```

只想导出时把 `install` 改成 `build` 并传 `--out` 加新的父目录，不会更改当前资料。`install` 不会切换当前活动角色。

1. 打开或刷新酒馆，在「设置 → 角色档案 → 当前角色包」选择刚填的名字。确认来源为自建，核对网页标题、头像、立绘、卡和开场白。`/api/characters/active` 应返回目标 ID。
2. 在「设置 → 语音」核对试听台词。引擎选纯文字时，`/api/health` 的 `tts_ready` 为 `false`。已准备参考音时可选 CosyVoice 3，或另行配置带本角色权重的 GPT-SoVITS。引擎缺件时按[安装指南](../setup-tavern/SKILL.md)处理。
3. 切到其他包再切回，确认历史、形象和音色没有串用。验收与升级前的备份方法见[实装验收](../recreate-character/references/evaluation.md)。
