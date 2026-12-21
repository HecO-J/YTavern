# 声音路线　先做听得清、说得准的基线

文字自然、声音相似、表达适合场景是三项判断。先看无声回复是否合适，再用同一句话比较声音。只有录音播放许可时，不默认允许拿来克隆、训练或公开合成结果。本人自录或有明确相应用途的委托配音最容易建立可信基线。

## 1　选择成本合适的方案

| 可用条件 | 先做什么 | 先别做什么 |
| --- | --- | --- |
| 没有语音授权、设备或底模 | 用 `--engine none` 完成文字、记忆和立绘 | 不借其他角色的声音占位 |
| 有一两段干净的推理参考音 | 用 CosyVoice 3 零样本试听，比较参考 A 与 B | 不复制同一短句凑训练数量 |
| 有完整授权、多场单人原声，并且基线还不稳定 | 留出整场未见材料后做 LoRA 对照 | 不用训练集重听效果宣称泛化 |
| 已有可信的另一套配对权重 | 在独立资料中按对应引擎核对参考音、版本和输出 | 不把不同引擎的权重改扩展名混用 |

CosyVoice 3 的本地适配基于[上游项目](https://github.com/QwenAudio/CosyVoice)，实际版本以[本仓运行时清单](../../../../tools/voice/runtime.json)为准。标准档资源包与独立语音 Python、上游源码、底模是分开准备的，按[安装指南](../../setup-tavern/SKILL.md)体检。已有 [GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS) 环境时可另走该引擎。普通自建包用 `voice_gsv/` 下的文件名配 `gsv_gpt_weight` 与 `gsv_sovits_weight`，可信文件另行放入本地包，工坊不自动复制权重。

## 2　分场与核听

按[选材](sources.md)及[工作区](workshop.md)准备变量与输入。原声中挑一条 4–8 秒、自然、接近日常聊天、收尾完整、前后没有其他人声音的参考。再选更轻松或更克制的一条。每条参考有独立编号、源文件、起止秒数、逐字稿和用途。数据不足也能先做参考试听。

- 戴耳机从切点前后回听 0.5–1 秒，留下自然起音与收尾。避免音节被切、削波、长停顿、混响、双人重叠、键盘点击、读弹幕变声、唱歌和贴脸喘声。保留自然停顿和必要的语气词。
- 优先原始干声。伴奏分离过的片段单独标注，比较齿音、句尾和底噪，发现金属感就丢弃或回源。不要给整批素材反复降噪、变速、变调、压限。升采样不能还原已经丢失的高频。
- 转写以听到的内容为准，保留实际读出的数字、单位、英文和口误。错字与漏字要人工核对。音频说“今天周四”，稿里不能写“今天是周四”。难以写准的片段宁可不用。语音识别一致只说明两份文本相近。
- 不同录音设备、环境和年份分桶试听。先找目标时期的稳定说话声，检查是否某一天的噪声、某个节目里的主持腔占了多数。先用 20 条小样确认流程，再扩大人工审听。

## 3　切片

以下仅是记录格式，时码、文本和来源要替换成手头真实数据。放在 `$work\inputs` 里的录音先转为单声道 PCM WAV，至少 16 kHz。`start`、`end` 是相对该文件开头的秒数。原音不改写。下列三条分属三个原始场次。

```jsonl
{"id":"day_a","origin":"studio_a","locator":"录音 A 原件","basis":"本人同意本机训练","split":"build","uses":["voice_train"]}
{"id":"day_b","origin":"studio_b","locator":"录音 B 原件","basis":"本人同意本机参考合成","split":"reference","uses":["voice_ref"]}
{"id":"day_c","origin":"studio_c","locator":"录音 C 原件","basis":"本人同意本机对照","split":"holdout","uses":["test"]}
```

将上表中适用的行放入 `sources.jsonl`。**有时间轴就走核听页，没有时间轴可以手记。** 两条路线的结果都只留在私人工作区。

### 用字幕逐条核听

假设 `inputs` 下有 `take-b.srt` 和同场的 `take-b.wav`，已按上表登记为推理参考。字幕使用标准 SRT 或 WebVTT，时间如 `00:01:15,320 --> 00:01:20,200`。没有先后次序的台词本不适合作时间轴。

```powershell
$pending = Join-Path $work 'take-b.pending.jsonl'
& $py -B -X utf8 -m tools.character_lab ingest --work $work --source day_b --file take-b.srt --audio take-b.wav --out $pending
if ($LASTEXITCODE) { throw '核对来源用途、时间码、单声道 PCM 和输出文件名' }
Start-Process -FilePath (Resolve-Path '.\tools\character_lab\review.html').Path
```

1. 在本机用 Chrome 或 Edge 打开[语料核听页](../../../../tools/character_lab/review.html)，选择刚生成的片段表和**同一份** WAV。页面离线校验 SHA256。认错场次、改动音频、时间整体错位时先回源。
2. 录音太大时按 10–20 分钟切份，单份不超过 96 MiB。若 WAV 从原片的 12 分 30 秒开始、字幕仍按原片计时，在 `ingest` 加 `--audio-start 750`。重新从零计时的字幕不要再偏移。`outside` 统计被跳过的整条或跨边界字幕。切在句中时重新选静音间隙，不重复收两份。每份核对首、中、末三处，逐渐漂移要重新对齐。
3. 先连同前后各一秒听，修正起止秒数。确认单人干声或选「人声分离」，删字幕标签、说话人标签和未读的舞台说明。用「播放选段」从头听完，听不清、错人、重叠就弃用。调过切点要重听。短句确需合并时只保留一行，改终点、完整逐字稿并弃用被覆盖的行。
4. 点「导出核听进度」，确认浏览器实际保存了文件。页面不自动保存。把最新一份放回 `$work`，例如命名 `take-b.reviewed.jsonl`。下次选这份表和原 WAV 继续。进度表含逐字稿，妥善处理下载目录中的副本。

```powershell
$ds = Join-Path $private ($id + '-listen-01')
& $py -B -X utf8 -m tools.character_lab voice --work $work --out $ds --ref-only --clips take-b.reviewed.jsonl
if ($LASTEXITCODE) { throw '核对通过的条目数、原音哈希和切点' }
```

三组都核听完后，改用新输出目录，去掉 `--ref-only`，末尾写 `--clips take-a.reviewed.jsonl take-b.reviewed.jsonl take-c.reviewed.jsonl`。路径相对 `$work`。列出 `--clips` 后只读取列出的表，混用手记需把 `clips.jsonl` 也列入。每份只给最新版。核听页检查本表，工坊合并时再查跨表重叠和跨组泄漏。

### 手记起止点

下面写入 `clips.jsonl`。审核前写 `pending`，确认是谁在说、分组正确、音质和文字都合格再改 `accept`。`reject` 和 `pending` 都会跳过。

```jsonl
{"id":"line01","source":"day_a","file":"take-a.wav","start":12.2,"end":16.6,"text":"刚坐下来，就听见门外有人喊我。","review":"accept","audio_kind":"raw_dry"}
{"id":"warm","source":"day_b","file":"take-b.wav","start":4.1,"end":9.4,"text":"我刚泡了杯茶，等它凉一点就能喝了。","review":"accept"}
{"id":"exam01","source":"day_c","file":"take-c.wav","start":7.8,"end":12.9,"text":"今天出门记得带上那把蓝伞。","review":"accept"}
```

`audio_kind` 为 `raw_dry` 或 `separated`。可选 `snr_db`、`acc_db`、`global_sv`、`funasr`、`whisper` 只填实际测量或识别的数据。缺失就省略。选择下列一种模式，在新目录中运行。

```powershell
$ds = Join-Path $private ($id + '-voice-01')
& $py -B -X utf8 -m tools.character_lab voice --work $work --out $ds --ref-only
if ($LASTEXITCODE) { throw '请核对参考组、逐字稿和音频格式' }
```

具备三组材料时，换一个新的 `$ds` 并去掉 `--ref-only`。训练片段为 2.5–10.5 秒，工坊对参考与测试片段接受 1–30 秒。处理后为 24 kHz 单声道 PCM16。切片会检查越界、同文件重叠、静音、满幅、相同原件跨组、相同输出音频和跨组重复句子。人工还需查近重复、背景相同的拼接片和分离版泄漏。

| 输出 | 用法 |
| --- | --- |
| `refs/`、`references.json` | 参考音与文本。查看实际文件名，保留作推理条件 |
| `train/`、`metadata.csv` | 仅完整模式。CSV 只含制作组。直接交给预处理，避免表格软件重新保存 |
| `holdout/`、`holdout.json` | 仅完整模式。保留原声和同题文本，禁止用来拟合或调选参考音 |
| `guards.json` | 仅完整模式。绑定本轮 CSV、音频和隔离清单，训练前随 `--guards` 传入。修改数据后重新生成 |

## 4　让角色在酒馆里开口

按示例目录把确认的 `refs/day_b__warm.wav` 复制到 `$role/emotions/warm.wav`，在 `assets.jsonl` 加一行。

```jsonl
{"id":"warm_wav","source":"day_b","path":"emotions/warm.wav"}
```

更新 `emotions/emotion_presets.json`，文本与这一条 WAV 严格一致，`pack.json.default_emotion` 与 `anchor_id` 必须指向存在的预设。默认先用一条，先确认声音稳定再添加各情绪和 `alt_refs`。避免把一段夸张表演当所有对话的锚点。

```json
{
  "version": 2,
  "anchor_id": "default_warm",
  "presets": [
    {"id":"default_warm","label":"日常","ref_wav_rel":"emotions/warm.wav",
     "ref_text":"我刚泡了杯茶，等它凉一点就能喝了。","anchor_alpha":0.0,"default_speed":1.0,
     "description":"平常聊天，放松而清楚。"}
  ]
}
```

执行 `check`，确认 `media.references`，再按[工坊操作册](workshop.md)安装。选择角色，在「设置 → 语音」选 CosyVoice 3，等健康接口 `tts_ready` 为真。用新写的 `audition_sample_text` 试听，再用聊天测短句、长句、数字、专名、语气转换、打断和下一次发声。切到另一角色再切回来，确认配方和缓存跟着切换。

只有一条参考音、没有留出录音时，用页面试听保存真实反馈。若有两条参考音，按[对照生成与盲听](../../cosyvoice3-lora-training/SKILL.md)的自拟题流程比较。先把“题目本身读错、参考音问题、合成问题、播放问题”分开，再决定是否值得训练。
