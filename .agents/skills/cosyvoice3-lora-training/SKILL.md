---
name: cosyvoice3-lora-training
description: 在 YTavern 中为获准使用的说话人制作 CosyVoice 3 参考音和 LLM、Flow 两支 LoRA。适用于语料切片、8 GB 显存的两阶段清洗和训练、零样本对照、匿名盲听、部署、撤回与音质排障。
---

# 训练与验收 CosyVoice 3 音色

有一条干净参考音就可以尝试零样本合成。先按[语音准备](../recreate-character/references/voice.md)比较效果。已经满意时保留这个基准。需要改善音色漂移或风格稳定性，有明确训练依据和足够材料时，才进入训练。没有训练条件也可以直接跳到第 5 节做参考音对照。

## 1　锁定环境、数据与预算

- 从含 `start.bat` 的根目录运行。核心 Python 用 `.venv`。GPU 训练、声学特征和合成用独立语音 Python。禁止向核心环境混装 CUDA 依赖。底模、源码、Matcha 和解释器版本以[运行时锁定清单](../../../tools/voice/runtime.json)为准。没有准备好时按[安装指南](../setup-tavern/SKILL.md)装 CosyVoice 3。只装角色权重仍缺推理环境。
- 使用本机可信原件与自行生成的特征，避免下载不明来源的 `.pt`。受限加载也无法证明来源安全，参阅 [PyTorch 加载文档](https://docs.pytorch.org/docs/stable/generated/torch.load.html)。私有工作目录中会有可识别声音、原文、绝对路径和日志，禁止打入通用框架。
- 有 8 GB 显存时先把自己启动的酒馆切到纯文字，结束本次的预览和合成任务。观察 `nvidia-smi`，留出其他应用占用空间。保留用户的其他进程。两支模型串行训练。设备不支持 CUDA 或 BF16、资源不足或授权不足时继续做转写、分组、文字和参考音验收。
- 可先规划 30–90 分钟多场干净口语和 180 条以上切片。这个数是备料起点，实际以清洗后各子集、独立场次和听感为准。先封存 1–2 场最终盲测，另选参考录音，制作集内部再分训练与验证。不要把 `val` 当从未看过的最终测试。

```powershell
$py = '.\.venv\Scripts\python.exe'
$runtime = if ($env:YTAVERN_COSYVOICE_RUNTIME) { $env:YTAVERN_COSYVOICE_RUNTIME } else { '.\.runtime\voice' }
$voice = Join-Path $runtime 'python\python.exe'
$id = 'yunzhou_01'
$private = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'YTavern-Workshop'
$ds = Join-Path $private ($id + '-voice-01')
$run = Join-Path $private ($id + '-run-01')
if (Test-Path -LiteralPath $run) { throw '为新一轮实验换一个目录' }
& $voice -B -X utf8 -c "import torch; print(torch.__version__, torch.version.cuda, torch.cuda.is_available(), torch.cuda.is_available() and torch.cuda.is_bf16_supported())"
nvidia-smi
```

把 `$id`、`$ds` 改为实际值。自定义运行时需核对本机配置与 `$runtime` 一致。建立一张实验表，记录底模版本、参考音哈希、分组、清洗条件、拒绝数、随机种子、训练参数、验证曲线、峰值显存、盲听结论和待查反例。

## 2　先预检，再提特征

工坊完整模式的 `metadata.csv` 只装制作组。`guards.json` 包含 CSV 与音频的 SHA256、隔离场次和参考文本。对照表和录音只读。更正逐字稿后回到切片台账，另开目录重新生成。`--curate-only` 不加载底模或提特征，仍会检查数量门槛。

```powershell
$inputArgs = @('--csv', "$ds\metadata.csv", '--audio-root', $ds, '--speaker-id', $id, '--guards', "$ds\guards.json")
& $voice -B -X utf8 -u tools/voice/build_lora_dataset.py @inputArgs --curate-only
if ($LASTEXITCODE) { throw '先看拒收原因和各组条数，补齐后再重试' }
```

已有手工 CSV 时，最少填 `path,text`，路径相对 `--audio-root`。可加 `date`（场次 ID）、`part`、`file`、`source`、`dur_s`、`snr_db`、`acc_db`、`global_sv`、`funasr`、`whisper`、`final_text`。切勿编造缺失的质量分。没有工坊清单时，替换上面的 `$inputArgs`，显式传入真实隔离参数，再执行预检。参数用英文逗号分隔，逐字稿中有英文逗号时优先使用清单。

```powershell
$inputArgs = @('--csv', "$ds\metadata.csv", '--audio-root', $ds, '--speaker-id', $id,
    '--held-out', 'session31,session32', '--reserved-ref-files', 'warm.wav,calm.wav',
    '--reserved-ref-texts', '第一条实际保留的逐字稿,第二条实际保留的逐字稿')
```

- 第一阶段默认 2.5–10.5 秒，至少 4 字，排除长串笑声。提供指标时，SNR 至少 20 dB、说话人相似分数至少 0.82、双转写相似度至少 0.75。未提供的指标不自动证明通过人工质检。默认至少 80 条 LLM 可用、60 条 Flow 可用。按场次与清洁度分桶，固定种子划分，默认验证比例 0.07，小桶会有调整。
- 查看 `by_date_split` 和两支的训练、验证数，避免只有一个环境进入验证。若每个片段都用独立的场次 ID，可能没有验证样本。修复分组依据，不能把真正留出的整场移回来救数量。
- 确认抽听与分组后执行下列命令。不要在两阶段之间移动或重写 WAV。第二阶段重新读取原音并从相邻 `dataset_manifest.json` 继承隔离项。

```powershell
& $voice -B -X utf8 -u tools/voice/build_lora_dataset.py @inputArgs --runtime-dir $runtime --out-dir "$run\dataset_v1"
if ($LASTEXITCODE) { throw '特征提取失败' }
& $voice -B -X utf8 -u tools/voice/build_lora_dataset_v2.py --src-pt "$run\dataset_v1\dataset_feats.pt" --out-dir "$run\dataset_v2"
if ($LASTEXITCODE) { throw '二次清洗失败' }
$report = Get-Content -LiteralPath "$run\dataset_v2\dataset_manifest_v2.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$report.llm_v2_clean
$report.flow_v2_clean
if (($report.llm_v2_clean.val -lt 1) -or ($report.flow_v2_clean.val -lt 1)) { throw '验证集为空' }
```

## 3　二次清洗看什么

| 检查项 | LLM 子集 | Flow 子集 |
| --- | --- | --- |
| 主要关注 | 文本对齐、节奏、句尾完整 | 声音细节、说话人稳定、背景残留 |
| 训练最低数 | 60 条 | 60 条 |
| 能量底噪 p10 | ≤ −47 dB | ≤ −48 dB |
| 8 kHz 以上指标 | ≤ 1.0% | ≤ 0.9% |
| SNR 存在时 | ≥ 22 dB | ≥ 23 dB |
| 分离音伴奏指标存在时 | ≤ −21 dB | ≤ −22 dB |
| 其他 | 每秒 2.3–4.7 字、句尾完整、排除噪声性插句 | 说话人分数存在时 ≥ 0.84、排除噪声性插句 |

这些是当前[清洗脚本](../../../tools/voice/build_lora_dataset_v2.py)对这条语料管线的规则，不宜直接推广到其他语言和模型。抽听临界样本，特别是尾字、笑气、齿音和背景音乐。若一整场被拒，先查时间偏移、声道、增益、ASR 标点和场次是否适合。不要直接改阈值或把验证样本复制进训练集。

## 4　串行训练两支 LoRA

下面是 8 GB 设备的起始方案，使用冻结的 BF16 主干和 FP32 LoRA。LLM 学语言到语音令牌的映射，Flow 影响声学细节。单支失败就先排查。训练命令不是为用户默认启动的长任务，开始前核对目标与可用计算资源。

```powershell
$trainArgs = @('--dataset-pt', "$run\dataset_v2\dataset_feats_v2.pt", '--speaker-id', $id,
    '--runtime-dir', $runtime, '--lr', '8e-5', '--min-lr', '1e-5', '--grad-accum', '8',
    '--r', '16', '--alpha', '32', '--raw-dry-repeat', '2', '--seed', '42')
& $voice -B -X utf8 -u tools/voice/train_cosyvoice3_lora.py @trainArgs --component llm --out-dir "$run\llm" --epochs 6 --dropout 0.10 --subset-key llm_v2_clean --clean-prompt-p10 -55.0
if ($LASTEXITCODE) { throw 'LLM 训练失败' }
& $voice -B -X utf8 -u tools/voice/train_cosyvoice3_lora.py @trainArgs --component flow --out-dir "$run\flow" --epochs 8 --dropout 0.05 --subset-key flow_v2_clean
if ($LASTEXITCODE) { throw 'Flow 训练失败' }
foreach ($part in @('llm','flow')) {
    $log = Get-Content -LiteralPath "$run\$part\${part}_train_log.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    $log | Select-Object best_epoch, improved_over_epoch0, peak_allocated_mb, total_train_sec
    $log.epoch0_baseline
}
```

**读训练日志。** 用第一次优化前的 epoch 0 作为冻结底模参照。LLM 对比同样提示配对下的 `val_loss_paired`，Flow 对比固定采样的 `val_loss`。两者的值彼此不能横比。看 `improved_over_epoch0`、峰值显存和后期过拟合。`best.pt` 只代表已训练轮中的最佳。没赢过基线时保留零样本，先查数据。损失改善仍须盲听。

**改训练代码时。** 主干冻结后的梯度检查点依赖训练态输入钩子，不能对评估态也开启。LLM 配对约 60%，配对语音令牌总长不超过 380。干声过采样仅用于训练。不要更改验证配对、重复验证项或让评估带着 Dropout。推理的 `set_lora_scales` 会管理合并权重与恢复，不要手动在已合并层上叠第二次增量。

## 5　同题合成与匿名盲听

先准备开发题，最终留出题等候选冻结后再用。建议覆盖近耳轻声、短促感叹、连续两句、数字时间、多音字、英文专名、自然停顿和轻松收尾。题目不复用参考音或训练句。记录同文本、同种子、同参考音、同速度下的差别。用另一些种子复测，避免只挑某次幸运样本。

**无 LoRA。** `$ds\references.json` 里有两条参考音时，在 `$private\prompts.jsonl` 放自拟题，替换命令中的 `warm calm` 为真实的两条片段 ID。若只有一条参考音、有完整留出组，则只传一个 ID 并去掉 `--prompts`，会自动加入同题原声。

```jsonl
{"id":"light","text":"哦，原来你把钥匙挂在那儿了。"}
{"id":"time","text":"下午四点零五分那班船，我们还赶得上吗？"}
{"id":"close","text":"今天就听到这儿吧。剩下那半首，明天再放。"}
```

```powershell
$raw = Join-Path $run 'reference-comparison'
$compare = @('--dataset', $ds, '--ref', 'warm', 'calm', '--prompts', "$private\prompts.jsonl",
    '--runtime-dir', $runtime, '--seed', '42', '--out', $raw)
& $voice -B -X utf8 -u tools/voice/compare_character.py @compare --plan
if ($LASTEXITCODE) { throw '参考音 ID、题目或路径不正确' }
& $voice -B -X utf8 -u tools/voice/compare_character.py @compare
if ($LASTEXITCODE) { throw '合成失败' }
```

**有配对 LoRA。** 把同一轮选出的两份权重放进全新的实验目录。下面命令默认使用留出组的文本和原声。开发时加 `--prompts` 和独立的开发题文件，保留最后的留出组。此工具对每条参考音分别渲染零样本、两支均为 1.0、LLM 0.75 搭配 Flow 1.0 三种方案。所有音频的原始版本都留在 `$raw`。

```powershell
$pair = Join-Path $run 'pair'
New-Item -ItemType Directory -Path $pair -ErrorAction Stop | Out-Null
Copy-Item -LiteralPath "$run\llm\llm_lora_best.pt" -Destination $pair -ErrorAction Stop
Copy-Item -LiteralPath "$run\flow\flow_lora_best.pt" -Destination $pair -ErrorAction Stop
$raw = Join-Path $run 'paired-comparison'
$compare = @('--dataset', $ds, '--ref', 'warm', '--lora-dir', $pair, '--runtime-dir', $runtime,
    '--seed', '42', '--out', $raw)
& $voice -B -X utf8 -u tools/voice/compare_character.py @compare --plan
if ($LASTEXITCODE) { throw '材料检查失败' }
& $voice -B -X utf8 -u tools/voice/compare_character.py @compare
if ($LASTEXITCODE) { throw '合成失败，检查显存和模型版本' }
```

**做盲听页。** 也可以把自行生成的 WAV 按 `题号/方案名.wav` 排列，每题同一套 2–8 个文件名，单声道，每题可放纯文本 `text.txt`。工坊把每段转为 24 kHz PCM16，对齐至 −23 LUFS 后回读复测，允许偏差 0.5 LU。无法安全对齐时换取样。每道题独立打乱，同时打乱题序。

```powershell
$round = Join-Path $run ('blind-' + [guid]::NewGuid().ToString('N'))
& $py -B -X utf8 -m tools.character_lab blind --input $raw --out $round
if ($LASTEXITCODE) { throw '先检查文件名、声道、时长、静音和峰值' }
```

只给有试听权限的评审看 `$round\listen\index.html` 和同目录的 WAV。页面离线运行，保存评分会下载 JSON。不要提前展示 `key.json`、`render.json` 或原文件名。换评审就重新打开页面。保留每题异常和时间点。把下载文件移入本轮私有目录，再解盲。

```powershell
$votes = @(Get-ChildItem -LiteralPath $round -Filter 'ratings-*.json' -File | ForEach-Object FullName)
if (-not $votes.Count) { throw '尚未收集到本轮评分文件' }
& $py -B -X utf8 -m tools.character_lab score --key "$round\key.json" --ratings @votes
```

`preferred` 统计首选数，`ties` 为平手，`faults` 统计异常次数。`identity`、`natural`、`delivery` 分别是音色、自然度和表达平均分。回到原表看分歧和具体错音。原声是上限参照，不能当另一个可部署方案。小样本不能支撑“准确率”或“还原度”结论。严重读错名、常见漏字、断尾等回归优先修复。各方案不分胜负时沿用更简单稳定的基线。

## 6　部署与撤回

把过关的两份文件和下面的 `manifest.json` 置于全新本地目录，例如已安装自建包下的 `voice_lora_v2/`。尺度以本次获胜值为准。先复制到新目录并核对哈希，再备份 `pack.json` 并将 `cosyvoice3_lora_dir` 改成该相对路径。工坊的 `build`、`install` 不分发权重，改版时要另行核对。

```json
{"llm_file":"llm_lora_best.pt","flow_file":"flow_lora_best.pt","llm_scale":0.75,"flow_scale":1.0,"target_lufs":-20.0}
```

在网页先切走再切回目标角色，重载引擎。查看健康接口和角色列表，对照同题试听，再测自然对话、长句、连续打断、跨情绪和切换角色。清单的默认尺度、指令模式和实际播放阶段可能不同。盲听用的 −23 LUFS 与部署响度目标分开记录。保留上一版清单和目录。撤回时恢复原相对目录或原来的空配置，重载后做一次零样本复测，切勿误删整套语音环境。

| 听到的问题 | 一次只验证一个原因 |
| --- | --- |
| 太急、重音怪、像连珠炮 | 固定题目和参考音，对照 LLM 1.0 与 0.75。看看是否整批素材都是快速主持腔。查 `cps`、断句和文本标点，再单独比较流式与整句 |
| 滋声、底噪或虚假的气声 | 比较原始录音、分离音、未归一化输出和网页播放。听尾字。检查 p10、高频、伴奏泄漏。必要时优先保留更干净的原声 |
| 语气对但音色漂移 | 先换参考音，查说话人混入和不同麦克风。对照 Flow 的验证损失与同题盲听。复查当前角色和权重目录 |
| 数字、外语或专名读错 | 比较渲染前文本与发音稿。先纠正转写、实际前端读法和局部热词，不为单个读音重训全部 |
| 单句合成好、连播差 | 测分句、流式首块、取消后下一句、输出设备和网页缓存。对照原始 WAV。推理保持评估态，参考缓存按路径、修改时间和逐字稿区分 |
| 显存不足或中途崩溃 | 记下失败阶段、显存占用、最长样本与当前进程。只关自己启动的作业。减少超长片，保持训练串行。梯度累积增加不能降低单条样本的峰值 |

失败后保留原日志，不要在旧目录覆盖试验。记录本轮对比改变了什么、哪种改动无效、还需要补什么样的授权原音。把已验证的结果补到[角色验收记录](../recreate-character/references/evaluation.md)。
