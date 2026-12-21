---
name: import-3d-outfit
description: 用户要把 VRM 模型或 PMX 服装加入角色衣橱，或用 LookDev 调整新服装的舞台效果时使用。
---

# 把衣装加入角色包

在酒馆根目录打开 PowerShell。先在「设置 → 角色档案」选定目标角色；`/api/health` 的 `stage_player_ready` 为 `true` 时可预览。需要播放器时，根据 [安装指南](../setup-tavern/SKILL.md) 安装 `stage_player_win64`。

以下示例把衣装随一个已创建的自建角色交付。把角色 ID 和衣装 ID 换成自己的，用该角色 `pack.json` 的 `stage_outfits_dir` 确定输出位置。给新衣装选未使用过的 ID，避免覆盖同名模型。

```powershell
$py = '.\.venv\Scripts\python.exe'
$characterId = 'my_character'
$outfitId = 'first_outfit'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$dataDir = (& $py -B -X utf8 -m tools.character_lab profile | ConvertFrom-Json).user_data
if ($LASTEXITCODE -or -not $dataDir) { throw '无法确认当前资料位置' }
$packDir = Join-Path $dataDir "characters\$characterId"
$pack = Get-Content -LiteralPath (Join-Path $packDir 'pack.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$wardrobe = Join-Path $packDir $pack.stage_outfits_dir
$outfitDir = Join-Path $wardrobe $outfitId
if (Test-Path -LiteralPath $outfitDir) { throw "衣装目录已存在，请为新衣装选择其他 ID。" }
```

## VRM 直接导入

VRM 0.x 和 VRM 1.0 均可直接交给播放器。空衣橱也可以按下面的方法添加第一件。将 `$vrm` 指向实际文件，再运行复制与写入清单的命令。

```powershell
$vrm = Get-Item -LiteralPath '.\model.vrm'
New-Item -ItemType Directory -Path $outfitDir -Force | Out-Null
Copy-Item -LiteralPath $vrm.FullName -Destination (Join-Path $outfitDir 'model.vrm')
@{
    id = $outfitId
    name = '我的衣装'
    series = 'custom'
    format = 'vrm'
    asset_file = 'model.vrm'
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $outfitDir 'outfit.json') -Encoding UTF8
```

已有可选造型时，也可以在「设置 → 形象 → 3D 舞台（内置 Unity 6）→ 3D 直播衣橱与上传」选择或拖入 `.vrm`（上限 120 MiB）。网页校验模型后自动穿戴，并把模型与清单存入当前资料目录的 `stage/outfits/<角色ID>/<自动生成的衣装ID>/`。这种导入适合个人衣橱。

## PMX 转换

1. 使用 Windows x64、可运行的 `ffprobe.exe` 和与 `stage/unity_player/ProjectSettings/ProjectVersion.txt` 匹配的 Unity Editor。关闭正在占用同一 Unity 工程的编辑器。首次在默认制作目录安装 Blender 与 MMD 工具；已安装时用 `--verify` 离线复验。若 `ffprobe.exe` 不在搜索路径中，给任一命令加 `--ffprobe` 和它的实际路径。

   ```powershell
   & $py -B tools/stage/setup_blender.py
   & $py -B tools/stage/setup_blender.py --verify
   ```

2. 让 PMX 与它引用的纹理保持原目录关系。`--source` 接受目录或 ZIP，`--pmx` 填其中的模型名或相对路径。示例中的 `model-source` 和 `model.pmx` 要换成手头的素材。若工具没有找到编辑器，给转换命令加 `--unity` 和 `Unity.exe` 的实际路径。

   ```powershell
   & $py -B tools/stage/convert_pmx_outfit.py --source '.\model-source' --pmx 'model.pmx' --outfit-id $outfitId --name '我的衣装' --out-dir $outfitDir
   ```

   退出码为 0 后，核对同一衣装目录内有 `model.yousapack` 和 `outfit.json`。转换报告中的 `bundle_bytes` 应大于 0。

## 预览、调校与穿戴

先关掉占用播放器的舞台预览，确认本机已退出 `YousaStage.exe`。在当前角色和衣橱下执行一次预览；使用其他位置的播放器可以加 `--exe` 指定完整路径。

```powershell
$running = Get-Process -Name YousaStage -ErrorAction SilentlyContinue
if ($running) { throw '请先核对已运行的舞台，保留不属于本次测试的进程' }
$preview = Join-Path $dataDir ('outfit-preview-' + [guid]::NewGuid().ToString('N') + '.png')
& $py -B tools/stage/lookdev_hot_tune.py oneshot --outfits-root $wardrobe --outfit $outfitId --out $preview
```

查看截图中的脸、衣装和光照；回执的 `outfit_id` 应正确，`fg_px` 应大于 0。要反复微调时，执行 `start --outfit <衣装ID>`，再用 `inspect --summary`、`tune --patch-file <调校JSON> --out <预览PNG>`，最后执行 `stop`。这些子命令都位于同一个 `lookdev_hot_tune.py`。调校文件可以从 `{"tuning":{"brightness":1.02}}` 开始。把选定的 `tuning` 值写回自己这件衣装的 `outfit.json`，或在网页「当前服装外观调优」里保存到个人设置。

刷新网页。在「设置 → 形象」启用「3D 舞台（内置 Unity 6）」，在衣橱的「全部」中点选衣装，核对画面与预览一致。希望它成为该包的初始造型时，在 `pack.json` 的 `default_stage_outfit_id` 填写衣装 ID。

在角色工坊制作草稿时，将上面的 `$packDir` 设为草稿角色目录，登记每个实际交付的资产。按[画面验收矩阵](../recreate-character/references/visuals.md)分别检查肩肘腕、脸部材质、口型、遮挡、穿模和切换后的状态。
